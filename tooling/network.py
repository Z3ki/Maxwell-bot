"""Shared HTTP session, public URL checks and bounded downloads."""

import asyncio
import contextlib
import ipaddress
import os
import re
import socket
import time
from typing import Any, cast
from urllib.parse import urljoin, urlparse

import aiohttp

from tooling.files import _IMAGE_FETCH_UA


_SHARED_SESSION: aiohttp.ClientSession | None = None
_SESSION_LOCK = asyncio.Lock()


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for ordinary global unicast.

    ``is_global`` is true for multicast, deprecated site-local, and the NAT64
    prefix ``64:ff9b::/96``, which can embed loopback and private IPv4.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_multicast or ip.is_reserved or getattr(ip, "is_site_local", False):
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip in _NAT64:
        return False
    return bool(ip.is_global)


def _is_safe_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    return _ip_is_public(ip)


class _SafeResolver:
    """Resolver that blocks private/internal addresses at request time."""

    def __init__(self):
        self._resolver = aiohttp.resolver.DefaultResolver()

    async def resolve(
        self, host, port=0, family: socket.AddressFamily = socket.AF_UNSPEC
    ):
        results = await self._resolver.resolve(host, port, family)
        for item in results:
            if not _is_safe_ip(item["host"]):
                raise OSError(f"blocked unsafe resolved address for {host}")
        return results

    async def close(self):
        await self._resolver.close()


async def _get_shared_session() -> aiohttp.ClientSession:
    global _SHARED_SESSION
    async with _SESSION_LOCK:
        if _SHARED_SESSION is None or _SHARED_SESSION.closed:
            connector = aiohttp.TCPConnector(
                resolver=cast(Any, _SafeResolver()),
                limit=0,
                limit_per_host=0,
                force_close=True,
            )
            _SHARED_SESSION = aiohttp.ClientSession(connector=connector)
        return _SHARED_SESSION


async def _recreate_shared_session():
    global _SHARED_SESSION
    async with _SESSION_LOCK:
        if _SHARED_SESSION is not None and not _SHARED_SESSION.closed:
            with contextlib.suppress(Exception):
                await _SHARED_SESSION.close()
        connector = aiohttp.TCPConnector(
            resolver=cast(Any, _SafeResolver()),
            limit=0,
            limit_per_host=0,
            force_close=True,
        )
        _SHARED_SESSION = aiohttp.ClientSession(connector=connector)
        return _SHARED_SESSION


async def close_shared_session():
    global _SHARED_SESSION
    async with _SESSION_LOCK:
        if _SHARED_SESSION is not None and not _SHARED_SESSION.closed:
            with contextlib.suppress(Exception):
                await _SHARED_SESSION.close()
        _SHARED_SESSION = None


async def _read_response_limited(
    response: aiohttp.ClientResponse, max_bytes: int | None
) -> bytes:
    content_length = response.headers.get("Content-Length")
    if content_length and max_bytes is not None:
        try:
            if int(content_length) > max_bytes:
                raise ValueError(f"response too large (max {max_bytes} bytes)")
        except ValueError as exc:
            if "response too large" in str(exc):
                raise
    chunks = []
    total = 0
    async for chunk in response.content.iter_chunked(64 * 1024):
        total += len(chunk)
        if max_bytes is not None and total > max_bytes:
            raise ValueError(f"response too large (max {max_bytes} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)


def _is_safe_url(url: str) -> bool:
    """Block SSRF: no private/loopback/link-local/localhost IPs."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = parsed.hostname
        if not hostname:
            return False
        host = hostname.lower().rstrip(".")
        if host in {"localhost", "localhost.localdomain"} or host.endswith(
            (".localhost", ".local", ".internal", ".lan")
        ):
            return False
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            return True
        return _is_safe_ip(hostname)
    except Exception:
        return False


_YOUTUBE_HOST_RE = re.compile(
    r"(^|\.)((?:music\.)?youtube\.com|youtu\.be|youtube-nocookie\.com)$",
    re.I,
)


def _is_youtube_url(url: str) -> bool:
    """True for youtube.com / youtu.be hosts. Used to skip ToS-breaking fetches."""
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return False
    return bool(host and _YOUTUBE_HOST_RE.search(host))


_FETCH_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_FETCH_REDIRECTS = 5
_FETCH_HEADERS = {
    "User-Agent": _IMAGE_FETCH_UA,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "application/json,text/plain;q=0.8,*/*;q=0.5"
    ),
}
_JINA_READER_PREFIX = "https://r.jina.ai/"


def _is_too_large_error(exc: BaseException) -> bool:
    return "response too large" in str(exc).lower()


def _jina_reader_url(url: str) -> str:
    raw = str(url or "").strip()
    if raw.startswith(_JINA_READER_PREFIX):
        return raw
    return _JINA_READER_PREFIX + raw


async def _fetch_via_jina_reader(
    url: str,
    *,
    max_bytes: int | None,
    timeout: float = 30.0,
) -> tuple[str, str, bytes]:
    """Retry a public URL through Jina Reader (extracted markdown).

    SSRF is enforced on the *original* URL, not on whatever Jina fetches
    server-side. Optional ``JINA_API_KEY`` is sent as Bearer; anonymous
    otherwise.
    """
    if not _is_safe_url(url):
        raise ValueError("Cannot fetch from private/internal URLs")
    extra = {
        "Accept": "text/markdown, text/plain;q=0.9, */*;q=0.5",
    }
    api_key = (os.getenv("JINA_API_KEY") or "").strip()
    if api_key:
        extra["Authorization"] = f"Bearer {api_key}"
    _final, content_type, raw = await _fetch_public_url(
        _jina_reader_url(url),
        max_bytes=max_bytes,
        timeout=timeout,
        extra_headers=extra,
    )
    return url, content_type or "text/markdown", raw


async def _fetch_public_url(
    url: str,
    *,
    max_bytes: int | None,
    timeout: float = 30.0,
    extra_headers: dict | None = None,
) -> tuple[str, str, bytes]:
    """GET a public URL, following a few SSRF-checked redirects.

    Each hop is re-checked with `_is_safe_url`. The shared session's
    `_SafeResolver` also refuses DNS that lands on private/link-local IPs.
    Returns `(final_url, content_type, body)`. Raises ValueError with a
    user-facing message on refusal, HTTP errors, or timeout.
    """
    current = url
    deadline = time.monotonic() + timeout
    headers = dict(_FETCH_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    try:
        session = await _get_shared_session()
        for _hop in range(_MAX_FETCH_REDIRECTS + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError(f"timed out fetching {url}")
            if not _is_safe_url(current):
                raise ValueError("Cannot fetch from private/internal URLs")
            async with session.get(
                current,
                timeout=aiohttp.ClientTimeout(total=remaining),
                allow_redirects=False,
                headers=dict(headers),
            ) as resp:
                if resp.status in _FETCH_REDIRECT_STATUSES:
                    loc = resp.headers.get("Location")
                    if not loc:
                        raise ValueError(f"HTTP {resp.status}")
                    redirected = urljoin(current, loc)
                    old_origin = urlparse(current)
                    new_origin = urlparse(redirected)
                    if (old_origin.scheme, old_origin.hostname, old_origin.port) != (
                        new_origin.scheme, new_origin.hostname, new_origin.port
                    ):
                        for header in list(headers):
                            if header.lower() in {"authorization", "cookie", "proxy-authorization"}:
                                headers.pop(header, None)
                    current = redirected
                    continue
                if resp.status != 200:
                    raise ValueError(f"HTTP {resp.status}")
                content_type = resp.headers.get("Content-Type", "") or ""
                raw = await _read_response_limited(resp, max_bytes)
                return current, content_type, raw
        raise ValueError("too many redirects")
    except ValueError:
        raise
    except asyncio.TimeoutError as e:
        raise ValueError(f"timed out fetching {url}") from e
    except Exception as e:
        msg = str(e)
        if "blocked unsafe" in msg.lower():
            raise ValueError("Cannot fetch from private/internal URLs") from e
        raise ValueError(msg) from e

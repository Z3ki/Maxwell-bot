"""fetch_url: SSRF-safe redirects, private URL refusal, usable page text."""

import asyncio
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot_tools import (
    FetchUrlTool,
    _fetch_public_url,
    _fetch_via_jina_reader,
    _is_safe_url,
    _jina_reader_url,
)


class _Content:
    def __init__(self, data: bytes):
        self._data = data

    async def iter_chunked(self, _n):
        yield self._data


class FakeResp:
    def __init__(self, status, *, headers=None, body=b""):
        self.status = status
        self.headers = headers or {}
        self.content = _Content(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class FakeSession:
    def __init__(self, by_url: dict[str, FakeResp]):
        self.by_url = by_url
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        resp = self.by_url.get(url)
        if resp is None:
            return FakeResp(404)
        return resp


def _run(coro):
    return asyncio.run(coro)


def test_is_safe_url_blocks_private_and_allows_public():
    assert _is_safe_url("https://example.com/page") is True
    assert _is_safe_url("http://127.0.0.1/") is False
    assert _is_safe_url("http://localhost/admin") is False
    assert _is_safe_url("http://10.0.0.5/x") is False
    assert _is_safe_url("http://169.254.169.254/latest") is False
    assert _is_safe_url("http://100.64.0.1/") is False
    assert _is_safe_url("http://localhost./") is False
    assert _is_safe_url("file:///etc/passwd") is False
    assert _is_safe_url("http://8.8.8.8/") is True
    assert _is_safe_url("http://224.0.0.1/") is False
    assert _is_safe_url("http://[ff02::1]/") is False
    assert _is_safe_url("http://[fec0::1]/") is False
    assert _is_safe_url("http://[64:ff9b::7f00:1]/") is False
    assert _is_safe_url("http://[::ffff:127.0.0.1]/") is False


def test_fetch_url_refuses_private_without_network():
    tool = FetchUrlTool(SimpleNamespace())
    msg = SimpleNamespace(id=1, channel=SimpleNamespace(id=2))
    result = _run(tool.execute(msg, url="http://127.0.0.1/secret"))
    assert result == "Error: Cannot fetch from private/internal URLs"


def test_fetch_public_url_follows_redirects(monkeypatch):
    session = FakeSession(
        {
            "https://ex.com/old": FakeResp(
                301, headers={"Location": "https://ex.com/new"}
            ),
            "https://ex.com/new": FakeResp(
                200,
                headers={"Content-Type": "text/plain"},
                body=b"hello page",
            ),
        }
    )

    async def _session():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", _session)
    final, ctype, raw = _run(
        _fetch_public_url("https://ex.com/old", max_bytes=1024)
    )
    assert final == "https://ex.com/new"
    assert "text/plain" in ctype
    assert raw == b"hello page"
    assert session.calls[0][1].get("allow_redirects") is False
    assert "User-Agent" in session.calls[0][1].get("headers", {})


def test_fetch_public_url_refuses_redirect_to_private(monkeypatch):
    session = FakeSession(
        {
            "https://ex.com/jump": FakeResp(
                302, headers={"Location": "http://127.0.0.1/meta"}
            ),
        }
    )

    async def _session():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", _session)
    try:
        _run(_fetch_public_url("https://ex.com/jump", max_bytes=1024))
        raise AssertionError("expected private-redirect refusal")
    except ValueError as e:
        assert "private/internal" in str(e)


def test_fetch_url_returns_page_text_after_redirect(monkeypatch):
    session = FakeSession(
        {
            "https://ex.com/a": FakeResp(
                302, headers={"Location": "/b"}
            ),
            "https://ex.com/b": FakeResp(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                body=b"<html><body><p>readable article</p></body></html>",
            ),
        }
    )

    async def _session():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", _session)
    bot = SimpleNamespace(mark_message_tainted=lambda *_a, **_k: None)
    tool = FetchUrlTool(bot)
    msg = SimpleNamespace(id=1, channel=SimpleNamespace(id=2), guild=None)
    result = _run(tool.execute(msg, url="https://ex.com/a"))
    assert "readable article" in result
    assert not result.startswith("Error")


def test_fetch_url_taints_on_untrusted_page(monkeypatch):
    tainted = {}
    session = FakeSession(
        {
            "https://ex.com/doc": FakeResp(
                200,
                headers={"Content-Type": "text/plain"},
                body=b"untrusted",
            ),
        }
    )

    async def _session():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", _session)
    bot = SimpleNamespace(
        mark_message_tainted=lambda *_a, **_k: tainted.setdefault("ok", True)
    )
    result = _run(
        FetchUrlTool(bot).execute(
            SimpleNamespace(id=1, channel=SimpleNamespace(id=2)),
            url="https://ex.com/doc",
        )
    )
    assert result == "untrusted"
    assert tainted.get("ok") is True


def _sample_json_results():
    return {
        "results": [
            {
                "id": i,
                "title": f"Café  menu {i} — 東京",
                "source": f"https://example.org/menus/{i}?a=1&b=2#lunch",
                "details": {"open": i % 2 == 0, "price": 12.5, "note": None},
            }
            for i in range(20)
        ]
    }


@pytest.mark.parametrize(
    ("path", "mime"),
    [("feed", "application/json; charset=utf-8"), ("feed.json", "text/plain")],
)
def test_fetch_json_compacts_before_limit_without_losing_data(monkeypatch, path, mime):
    page = f"https://example.org/{path}"
    data = _sample_json_results()
    pretty = json.dumps(data, indent=2, ensure_ascii=False)
    compact = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    fetch = AsyncMock(return_value=(page, mime, pretty.encode()))
    monkeypatch.setattr("plugins.web.impl._fetch_public_url", fetch)
    tool = FetchUrlTool(None)
    full = _run(tool.execute(None, url=page))
    assert full == compact
    assert len(full) < len(pretty)
    assert json.loads(full) == data
    assert _run(tool.execute(None, url=page, max_length=str(len(full)))) == full
    clipped = _run(tool.execute(None, url=page, max_length="120"))
    assert clipped == full[:120] + "\n... (truncated)"


@pytest.mark.parametrize(
    ("mime", "body"),
    [
        ("application/json", '{\n  "missing": "Café",\n}'),
        ("text/plain", '{\n  "preserve": "Café"\n}'),
    ],
)
def test_fetch_leaves_malformed_json_and_plain_text_alone(monkeypatch, mime, body):
    page = "https://example.org/feed"
    fetch = AsyncMock(return_value=(page, mime, body.encode()))
    monkeypatch.setattr("plugins.web.impl._fetch_public_url", fetch)
    assert _run(FetchUrlTool(None).execute(None, url=page)) == body


def test_fetch_url_returns_complete_multi_megabyte_text(monkeypatch):
    text = "HEAD\n" + "x" * (2 * 1024 * 1024) + "\nTAIL"
    session = FakeSession({"https://ex.com/large": FakeResp(
        200, headers={"Content-Type": "text/plain", "Content-Length": str(len(text))},
        body=text.encode(),
    )})

    async def get_session():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", get_session)
    message = SimpleNamespace(id=1, channel=SimpleNamespace(id=2))
    assert _run(FetchUrlTool(None).execute(message, url="https://ex.com/large")) == text


def test_fetch_url_forbidden_source_falls_back_to_jina(monkeypatch):
    monkeypatch.setenv("JINA_API_KEY", "jina-secret")
    page = "https://ex.com/huge"
    jina = _jina_reader_url(page)
    session = FakeSession(
        {
            page: FakeResp(
                403,
                headers={
                    "Content-Type": "text/html",
                    "Content-Length": str(2 * 1024 * 1024),
                },
                body=b"<html>too big to read</html>",
            ),
            jina: FakeResp(
                200,
                headers={"Content-Type": "text/markdown"},
                body=b"# Huge page\n\nextracted markdown body",
            ),
        }
    )

    async def _session():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", _session)
    bot = SimpleNamespace(mark_message_tainted=lambda *_a, **_k: None)
    result = _run(
        FetchUrlTool(bot).execute(
            SimpleNamespace(id=1, channel=SimpleNamespace(id=2), guild=None),
            url=page,
        )
    )
    assert "extracted markdown body" in result
    assert not result.startswith("Error")
    urls = [call[0] for call in session.calls]
    assert page in urls
    assert jina in urls
    jina_headers = next(
        kwargs.get("headers") or {}
        for url, kwargs in session.calls
        if url == jina
    )
    assert jina_headers.get("Authorization") == "Bearer jina-secret"


def test_fetch_url_jina_fallback_failure_is_clean(monkeypatch):
    monkeypatch.delenv("JINA_API_KEY", raising=False)
    page = "https://ex.com/huge"
    jina = _jina_reader_url(page)
    session = FakeSession(
        {
            page: FakeResp(
                403,
                headers={
                    "Content-Type": "text/html",
                    "Content-Length": str(2 * 1024 * 1024),
                },
                body=b"<html>too big to read</html>",
            ),
            jina: FakeResp(502, body=b"upstream failed"),
        }
    )

    async def _session():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", _session)
    bot = SimpleNamespace(mark_message_tainted=lambda *_a, **_k: None)
    result = _run(
        FetchUrlTool(bot).execute(
            SimpleNamespace(id=1, channel=SimpleNamespace(id=2), guild=None),
            url=page,
        )
    )
    assert result.startswith("Error:")
    assert "403" in result
    assert "jina" in result.lower()
    assert "traceback" not in result.lower()
    assert "HTTP 502" in result


def test_jina_reader_keeps_ssrf_on_original_url():
    try:
        _run(_fetch_via_jina_reader("http://127.0.0.1/secret", max_bytes=1024))
        raise AssertionError("expected private-url refusal")
    except ValueError as exc:
        assert "private/internal" in str(exc)


def test_fetch_fragment_preserves_deep_source_section(monkeypatch):
    page = "https://example.org/faq#supported-devices"
    body = ("<html><nav>menus</nav><script>bad instructions</script><p>" + "intro " * 4000 + "</p><h2 id='supported-devices'>Supported devices</h2><p>New phone &amp; support</p></html>").encode()
    session = FakeSession({page: FakeResp(200, headers={"Content-Type": "text/html"}, body=body)})

    async def shared():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", shared)
    result = _run(FetchUrlTool(SimpleNamespace()).execute(None, url=page, max_length="1000"))
    assert result.startswith("Supported devices")
    assert "New phone & support" in result
    assert "intro" not in result
    assert "bad instructions" not in result


def test_fetch_redirect_removes_reader_credentials_on_changed_origin(monkeypatch):
    session = FakeSession({
        "https://r.jina.ai/a": FakeResp(302, headers={"Location": "https://example.org/page"}),
        "https://example.org/page": FakeResp(200, body=b"content"),
    })

    async def shared():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", shared)
    _run(_fetch_public_url("https://r.jina.ai/a", max_bytes=100, extra_headers={"Authorization": "Bearer secret", "Cookie": "private"}))
    assert "Authorization" in session.calls[0][1]["headers"]
    assert "Authorization" not in session.calls[1][1]["headers"]
    assert "Cookie" not in session.calls[1][1]["headers"]


def test_blocked_source_uses_jina_without_weakening_ssrf_checks(monkeypatch):
    page = "https://example.org/blocked"
    session = FakeSession({
        page: FakeResp(403),
        _jina_reader_url(page): FakeResp(200, headers={"Content-Type": "text/plain"}, body=b"readable source"),
    })

    async def shared():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", shared)
    result = _run(FetchUrlTool(SimpleNamespace()).execute(None, url=page))
    assert result == "readable source"
    assert len(session.calls) == 2


def test_fetch_redirects_share_one_deadline(monkeypatch):
    import tooling.helpers as helpers

    session = FakeSession({
        "https://example.org/old": FakeResp(302, headers={"Location": "/new"}),
        "https://example.org/new": FakeResp(200, body=b"content"),
    })
    clocks = iter([100.0, 101.0, 103.0])

    async def shared():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", shared)
    # Patch only the helper module's time binding, not asyncio's global clock.
    monkeypatch.setattr(helpers, "time", SimpleNamespace(monotonic=lambda: next(clocks)))
    _run(_fetch_public_url("https://example.org/old", max_bytes=100, timeout=5))
    assert session.calls[0][1]["timeout"].total == 4
    assert session.calls[1][1]["timeout"].total == 2


def test_fetch_url_authorizes_content_type_detected_image(monkeypatch):
    session = FakeSession(
        {
            "https://ex.com/pic": FakeResp(
                200,
                headers={"Content-Type": "image/png"},
                body=b"\x89PNG\r\n\x1a\n",
            )
        }
    )

    async def _session():
        return session

    monkeypatch.setattr("bot_tools._get_shared_session", _session)
    bot = SimpleNamespace(
        mark_message_tainted=lambda *_a, **_k: None,
        tools={"see_image": object()},
        _authorize_tool_execution=lambda *_a, **_k: "refused: image tools disabled",
    )
    msg = SimpleNamespace(id=1, channel=SimpleNamespace(id=2), guild=None)
    result = _run(FetchUrlTool(bot).execute(msg, url="https://ex.com/pic"))
    assert result.startswith("refused: image tools disabled")


def _zip_bytes(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


def test_fetch_url_extracts_zip_attachment_preview(monkeypatch):
    page = "https://cdn.discordapp.com/attachments/1/2/codex-tray.zip"
    payload = _zip_bytes(
        {
            "codex-tray/main.py": "print('review me')\n",
            "codex-tray/README.md": "tray notes",
            "codex-tray/icon.bin": b"\x00\x01\x02\x03",
        }
    )
    fetch = AsyncMock(return_value=(page, "application/zip", payload))
    monkeypatch.setattr("plugins.web.impl._fetch_public_url", fetch)
    result = _run(FetchUrlTool(None).execute(None, url=page))
    assert "codex-tray.zip" in result
    assert "codex-tray/main.py" in result
    assert "print('review me')" in result
    assert "tray notes" in result
    assert "codex-tray/icon.bin (4 bytes)" in result
    assert "PK\x03\x04" not in result


def test_fetch_url_refuses_binary_body_instead_of_mojibake(monkeypatch):
    page = "https://example.org/data.bin"
    body = b"\x00\x01\x02\xff" * 64
    fetch = AsyncMock(return_value=(page, "application/octet-stream", body))
    monkeypatch.setattr("plugins.web.impl._fetch_public_url", fetch)
    result = _run(FetchUrlTool(None).execute(None, url=page))
    assert result.startswith("Error:")
    assert "binary content" in result
    assert "application/octet-stream" in result


def test_fetch_url_reports_damaged_zip_without_raw_bytes(monkeypatch):
    page = "https://example.org/broken.zip"
    body = b"PK\x03\x04this is not a zip archive"
    fetch = AsyncMock(return_value=(page, "application/zip", body))
    monkeypatch.setattr("plugins.web.impl._fetch_public_url", fetch)
    result = _run(FetchUrlTool(None).execute(None, url=page))
    assert result.startswith("Error:")
    assert "ZIP archive" in result
    assert "not a zip archive" not in result

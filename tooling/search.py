"""Prepare search queries and format results for the web plugin."""

import re
from typing import Any


_WEB_REPLY_CTX_RE = re.compile(r"\[Latest message replies to[^\]]*\]", re.IGNORECASE)


_WEB_SNIPPET_CHARS = 400

# ddgs `auto` currently fans out through Brave/Google, which 429/captcha in
# this environment. Prefer engines that still return hits, then fall through.
_WEB_SEARCH_BACKENDS = (
    "duckduckgo",
    "bing",
    "startpage",
    "mojeek",
    "yahoo",
    "wikipedia",
)


def _sanitize_web_query(query: str | None) -> str:
    """Drop Discord reply-context glue so searches stay on the user's words."""
    q = str(query or "")
    q = _WEB_REPLY_CTX_RE.sub(" ", q)
    q = re.split(r"\n?\[Latest message replies to", q, maxsplit=1, flags=re.IGNORECASE)[
        0
    ]
    q = re.sub(r"\[RESPOND TO THIS\]\s*", "", q, flags=re.IGNORECASE)
    return " ".join(q.split()).strip()[:160]


def _normalize_web_hit(raw: Any) -> dict[str, str]:
    """ddgs engines mix `href`/`url` and `body`/`excerpt`; one shape for us."""
    r = raw if isinstance(raw, dict) else {}
    href = str(r.get("href") or r.get("url") or r.get("link") or "").strip()
    body = str(
        r.get("body") or r.get("excerpt") or r.get("content") or r.get("snippet") or ""
    ).strip()
    title = str(r.get("title") or "No title").strip() or "No title"
    return {"title": title, "href": href, "body": body}


def _format_web_hits(hits: list[dict[str, str]]) -> str:
    lines = []
    for i, r in enumerate(hits, 1):
        title = r.get("title") or "No title"
        href = r.get("href") or ""
        body = (r.get("body") or "")[:_WEB_SNIPPET_CHARS]
        published = r.get("published_at")
        stamp = f"\n   Published (provider supplied): {published}" if published else ""
        lines.append(f"{i}. {title}\n   {href}\n   {body}{stamp}".rstrip())
    return "\n\n".join(lines)


def _web_search_backends(engine: str | None) -> list[str]:
    """Resolve ddgs backends. Explicit engine is tried first, then fallbacks."""
    requested = str(engine or "").strip()
    if not requested or requested.lower() in {"auto", "default"}:
        return list(_WEB_SEARCH_BACKENDS)
    if not re.fullmatch(r"[a-z0-9_.,-]+", requested, flags=re.I):
        return list(_WEB_SEARCH_BACKENDS)
    backends = list(dict.fromkeys(b.strip().lower() for b in requested.split(",") if b.strip()))[:2]
    for fallback in _WEB_SEARCH_BACKENDS:
        if fallback not in backends:
            backends.append(fallback)
    return backends or list(_WEB_SEARCH_BACKENDS)


async def _web_search_collect(
    ddgs_cls: Any, query: str, limit: int, backends: list[str]
) -> tuple[list[dict[str, str]], list[str]]:
    """Compatibility entry point; runtime tools reuse their SearchService."""
    from config import Config
    from maxwell.web.search import SearchService

    service = SearchService(
        searxng_url=Config.SEARXNG_URL,
        searxng_timeout=Config.SEARXNG_TIMEOUT,
        tavily_key=Config.TAVILY_API_KEY,
        scraper_fallback=Config.WEB_SEARCH_SCRAPER_FALLBACK,
        budget=Config.WEB_SEARCH_TIMEOUT,
        concurrency=Config.WEB_SEARCH_CONCURRENCY,
        max_pending=Config.WEB_SEARCH_MAX_PENDING,
        cache_size=Config.WEB_SEARCH_CACHE_SIZE,
    )
    try:
        result = await service.search(query, limit, backends, ddgs_cls)
        return list(result.hits), list(result.errors)
    finally:
        await service.close()

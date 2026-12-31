"""Generated site files, edit guards, ownership and browser checks."""

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any

import aiofiles
from discord import Message

from maxwell.control_defaults import parse_bool
from maxwell.sites import (
    browser as site_test, routes as site_routes, server as site_server,
)
from tooling.permissions import _caller_is_admin
from tools import Tool
from utils import FileLock, _atomic_json_write_sync

logger = logging.getLogger(__name__)


def _find_html_tag_end(text: str, start: int) -> int | None:
    """Return the end of an HTML tag, respecting quoted attributes."""
    quote = ""
    for index in range(start + 1, len(text)):
        char = text[index]
        if quote:
            if char == quote:
                quote = ""
        elif char in {'"', "'"}:
            quote = char
        elif char == ">":
            return index
    return None


def _normalize_site_body_text_escapes(body: str) -> str:
    r"""Turn escaped whitespace into real whitespace in HTML text nodes.

    A native tool call has two layers of JSON escaping. Models sometimes leave
    the resulting ``\n`` characters in visible HTML text instead of emitting a
    real line break, so a page displays ``\n`` literally. Normalize only text
    outside tags, ``<script>``, and ``<style>`` blocks:

    - visible HTML/``<pre>`` text gets real newlines, tabs, and carriage returns;
    - JavaScript, CSS, JSON script blocks, and attributes stay byte-for-byte
      intact because ``\n`` is often intentional there.

    Base64 site bodies bypass this helper because base64 is the exact-bytes
    escape hatch documented by the tool.
    """
    if not isinstance(body, str) or not body:
        return body

    out: list[str] = []
    i = 0
    changed = False
    raw_tag = ""
    whitespace = {"n": "\n", "r": "\r", "t": "\t"}

    while i < len(body):
        if raw_tag:
            close = re.search(rf"</\s*{raw_tag}\s*>", body[i:], re.IGNORECASE)
            if close is None:
                out.append(body[i:])
                break
            close_end = i + close.end()
            out.append(body[i:close_end])
            i = close_end
            raw_tag = ""
            continue

        # A literal ``<`` is common in code samples inside <pre>. Only treat
        # it as markup when the next character can begin a real HTML tag;
        # otherwise it remains ordinary text and escaped whitespace is still
        # normalized after it.
        if body[i] == "<" and (
            i + 1 < len(body)
            and body[i + 1].isalpha()
            or i + 1 < len(body)
            and body[i + 1] in {"/", "!", "?"}
        ):
            tag_end = _find_html_tag_end(body, i)
            if tag_end is None:
                # Malformed/truncated markup: don't reinterpret the rest of
                # the body as text and potentially change code in it.
                out.append(body[i:])
                break
            tag = body[i : tag_end + 1]
            out.append(tag)
            raw_open = re.match(r"<\s*(script|style)\b", tag, re.IGNORECASE)
            if raw_open and not tag.rstrip().endswith("/>"):
                raw_tag = raw_open.group(1)
            i = tag_end + 1
            continue

        if body[i] == "\\":
            slash_start = i
            while i < len(body) and body[i] == "\\":
                i += 1
            slash_count = i - slash_start
            if i < len(body) and body[i] in whitespace and slash_count % 2:
                # Preserve paired backslashes and decode only the final,
                # unpaired escape: ``\\n`` remains literal ``\n`` while
                # ``\n`` becomes an actual newline.
                out.append("\\" * (slash_count - 1))
                out.append(whitespace[body[i]])
                i += 1
                changed = True
            else:
                out.append("\\" * slash_count)
            continue

        out.append(body[i])
        i += 1

    return "".join(out) if changed else body


# ── site file plumbing ────────────────────────────────────────────────────
# A site is a directory, not a single index.html. These helpers are what let
# create_site/edit_site write a stylesheet, a second page, a JSON fixture, or
# a service worker without any of it being special-cased in the tool bodies.

SITE_MAX_FILES = 60
SITE_MAX_TOTAL_BYTES = 12_000_000
# History used to replace huge create_site/edit_site payloads with this
# marker. If that string is ever sent back as the page, refuse to write it.
_ELIDED_SITE_PAYLOAD_RE = re.compile(
    r"^\[large \w+ omitted, \d+ chars\]$",
    re.IGNORECASE,
)
# Extensions a static host will serve as-is. Anything executable server-side
# (.php, .cgi) is pointless here and only invites confusion about what runs.
SITE_BLOCKED_SUFFIXES = {
    ".php",
    ".php5",
    ".phtml",
    ".cgi",
    ".pl",
    ".jsp",
    ".asp",
    ".aspx",
}


# Return complete site files; duplicate-read guards still prevent loops.
SITE_IDLE_READ_LIMIT = 6
SITE_TEST_REPEAT_LIMIT = 2
SITE_READ_LOOP_MARKER = "__SITE_READ_LOOP__"
SITE_FILE_READ_ACTIONS = frozenset({"read", "cat", "get"})
SITE_MUTATING_ACTIONS = frozenset(
    {
        "rename", "title", "retitle", "backend", "store", "data",
        "extend", "renew", "keep",
        "write",
        "put",
        "set",
        "update",
        "patch_file",
        "code",
        "replace",
        "patch",
        "sub",
        "patches",
        "delete",
        "rm",
        "remove",
        "unlink",
        "deploy",
        "create",
        "snapshot",
        "start",
        "restart",
        "reload",
    }
)

# discord.py Message uses __slots__, so setattr(_site_idle_reads) raises
# AttributeError and every site tool blows up. Keep counters here, keyed by
# id(message) for the life of one tool loop.
_SITE_TURN_STATE: dict[int, dict[str, Any]] = {}
_SITE_TURN_STATE_MAX = 128


def _site_turn_state(message: Any) -> dict[str, Any] | None:
    """Idle-read / site_test counters for one tool-loop turn."""
    if message is None:
        return None
    key = id(message)
    state = _SITE_TURN_STATE.get(key)
    # CPython recycles id() after GC. Stale counters from a dead message
    # must not attach to a new object that happens to get the same id.
    if state is not None and state.get("_obj") is not message:
        _SITE_TURN_STATE.pop(key, None)
        state = None
    if state is None:
        while len(_SITE_TURN_STATE) >= _SITE_TURN_STATE_MAX:
            oldest = next(iter(_SITE_TURN_STATE), None)
            if oldest is None:
                break
            _SITE_TURN_STATE.pop(oldest, None)
        state = {
            "idle": 0,
            "test_counts": {},
            "read_cache": set(),
            "_obj": message,
        }
        _SITE_TURN_STATE[key] = state
    return state


def _site_start_line(raw: Any) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(1, min(n, 1_000_000))


def format_site_file_read(rel: str, text: str, *, start_line: int = 1) -> str:
    """Return the complete file, or its remaining lines at an explicit offset."""
    raw = text or ""
    start_line = _site_start_line(start_line)
    if start_line == 1:
        return f"{rel} ({len(raw)} chars):\n{raw}"
    lines = raw.splitlines(keepends=True)
    suffix = "".join(lines[start_line - 1:])
    return f"{rel} ({len(raw)} chars, from line {start_line}):\n{suffix}"


def site_read_loop_guard(
    message: Any, *, key: str, label: str, action: str
) -> str | None:
    """Refuse duplicate/idle site reads that hang the turn. None = proceed."""
    act = str(action or "").strip().lower()
    state = _site_turn_state(message)
    if act in SITE_MUTATING_ACTIONS:
        if state is not None:
            state["idle"] = 0
            state["test_counts"] = {}
            state["read_cache"] = set()
        return None
    if act not in SITE_FILE_READ_ACTIONS or state is None:
        return None
    idle = int(state.get("idle", 0) or 0) + 1
    state["idle"] = idle
    cache = state.setdefault("read_cache", set())
    if idle >= SITE_IDLE_READ_LIMIT:
        cache.add(key)
        return (
            "STOP. You have re-read site files repeatedly this turn without "
            "changing anything. The source is already in this turn. Call "
            "action=write or action=replace with a real change, then "
            f"send_message with the URL. {SITE_READ_LOOP_MARKER}"
        )
    if key in cache:
        return (
            f"Already returned {label} this turn — it is in an earlier tool "
            "result. Use action=replace or action=write to change it, or "
            "start_line= to window a different slice. Re-reading the same "
            "file will not print it again."
        )
    cache.add(key)
    return None


def site_test_repeat_guard(message: Any, fingerprint: str) -> str | None:
    """Refuse a third site_test of the same URL with no edit in between."""
    state = _site_turn_state(message)
    if state is None:
        return None
    state["idle"] = 0
    counts = state.setdefault("test_counts", {})
    n = int(counts.get(fingerprint, 0) or 0) + 1
    counts[fingerprint] = n
    if n > SITE_TEST_REPEAT_LIMIT:
        return (
            f"Already ran site_test on this URL this turn ({n - 1} times). "
            "Fix with edit_site or site_server (write/replace), then test "
            f"once, or send_message with the URL. {SITE_READ_LOOP_MARKER}"
        )
    return None


def _elided_site_payload_error(text: Any) -> str:
    """Error if ``text`` is a context-elision marker, not real site source."""
    if not isinstance(text, str):
        return ""
    stripped = text.strip()
    if len(stripped) > 240:
        return ""
    if _ELIDED_SITE_PAYLOAD_RE.match(stripped) or stripped in {
        "[large body elided]",
        "[large HTML/asset body elided to protect context budget; site creation succeeded from the original full body]",
    }:
        return (
            "Error: that text is a truncated-history placeholder, not the page. "
            "The real files are already on disk — use edit_site action=replace "
            "with a short find/replace, or send the actual HTML again."
        )
    return ""


def _safe_site_relpath(raw: Any) -> str | None:
    """Normalize a model-supplied path into a safe relative path inside a site.

    Returns None for anything that escapes, hides, or would not be served.
    """
    text = str(raw or "").strip().replace("\\", "/").lstrip("/")
    if not text or len(text) > 200:
        return None
    parts = []
    for part in text.split("/"):
        part = part.strip()
        if not part or part == ".":
            continue
        if part == ".." or part.startswith("."):
            return None
        if not re.fullmatch(r"[A-Za-z0-9._ -]{1,80}", part):
            return None
        parts.append(part)
    if not parts or len(parts) > 6:
        return None
    rel = "/".join(parts)
    if Path(rel).suffix.lower() in SITE_BLOCKED_SUFFIXES:
        return None
    return rel


def _site_child_path(site_dir: str, rel: str) -> Path | None:
    """Resolve rel under site_dir, refusing anything that lands outside it."""
    base = Path(site_dir).resolve()
    try:
        target = (base / rel).resolve()
    except (OSError, ValueError):
        return None
    if target != base and base not in target.parents:
        return None
    return target


def _decode_site_file(content: Any, encoding: str | None) -> tuple[bytes | None, str]:
    """(bytes, '') or (None, error). base64 keeps exact bytes for binaries."""
    mode = str(encoding or "text").strip().lower()
    if mode in {"base64", "b64"}:
        try:
            return base64.b64decode(str(content), validate=True), ""
        except Exception as e:
            return None, f"bad base64: {e}"
    if mode not in {"text", "utf8", "utf-8", ""}:
        return None, "encoding must be text or base64"
    if content is None:
        return None, "missing content"
    if not isinstance(content, str):
        content = json.dumps(content, indent=2, ensure_ascii=False)
    return content.encode("utf-8"), ""


def _parse_site_files(files: Any) -> tuple[list[dict], str]:
    """Accept the three shapes a model actually emits.

    ``{"style.css": "..."}``, ``[{"path": ..., "content": ...}]``, or either of
    those as a JSON string. Returns (entries, error).
    """
    if not files:
        return [], ""
    raw = files
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            return [], f"files must be JSON: {e}"
    entries: list[dict] = []
    if isinstance(raw, dict):
        # {"path": "content"} — but tolerate a single {"path":..,"content":..}
        if "path" in raw and ("content" in raw or "encoding" in raw):
            raw = [raw]
        else:
            raw = [{"path": k, "content": v} for k, v in raw.items()]
    if not isinstance(raw, list):
        return [], "files must be an object or a list"
    for item in raw:
        if not isinstance(item, dict):
            return [], "each file needs {path, content}"
        rel = _safe_site_relpath(item.get("path") or item.get("name"))
        if not rel:
            return [], f"unsafe or unsupported file path: {item.get('path')!r}"
        blob, err = _decode_site_file(item.get("content"), item.get("encoding"))
        if err:
            return [], f"{rel}: {err}"
        entries.append({"path": rel, "bytes": blob})
    if len(entries) > SITE_MAX_FILES:
        return [], f"too many files ({len(entries)}, max {SITE_MAX_FILES})"
    return entries, ""


def _parse_site_patches(patches: Any) -> tuple[list[dict], str]:
    """Several exact edits applied together. ``[{path, find, replace, all}]``.

    Returns (items, error). An error means nothing was written. ``find`` has
    to be a non-empty string so a blank match cannot wipe a file.
    """
    if patches is None:
        return [], ""
    raw = patches
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            return [], f"patches must be JSON: {exc}"
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return [], "patches must be a list of {path, find, replace}"
    if len(raw) > 40:
        return [], "too many patches (max 40)"
    items: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            return [], "each patch needs {path, find, replace}"
        rel = _safe_site_relpath(item.get("path") or item.get("name") or "index.html")
        if not rel:
            return [], f"unsafe or unsupported patch path: {item.get('path')!r}"
        find = item.get("find")
        if not isinstance(find, str) or find == "":
            return [], f"{rel}: patch find must be a non-empty string"
        if len(find) > 20_000:
            return [], f"{rel}: patch find is too long"
        repl = item.get("replace", "")
        if repl is None:
            repl = ""
        if not isinstance(repl, str):
            return [], f"{rel}: patch replace must be a string"
        if len(repl) > 200_000:
            return [], f"{rel}: patch replace is too long"
        blocked = _elided_site_payload_error(repl)
        if blocked:
            return [], blocked
        items.append(
            {
                "path": rel,
                "find": find,
                "replace": repl,
                "all": parse_bool(item.get("all", item.get("replace_all")), False),
            }
        )
    return items, ""


# Text that means the page was never finished. These are matched against the
# HTML the model just wrote, because a 200 response and a screenshot of an
# unmounted page both look fine — the shortfall is only visible in the source.
_PLACEHOLDER_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"lorem\s+ipsum", "lorem ipsum filler text"),
    (r"\bTODO\b", "a TODO left in the page"),
    (r"\bFIXME\b", "a FIXME left in the page"),
    (r"coming\s+soon", "a 'coming soon' placeholder"),
    (r"\[insert[^\]]*\]", "an '[insert …]' placeholder"),
    (r"your\s+(?:text|content|title)\s+here", "a 'your text here' placeholder"),
    (r"\bplaceholder\s+(?:text|content|image)\b", "placeholder content"),
    (r"//\s*(?:implement|fill\s+in|add)\s+(?:this|later|me)", "an unimplemented stub"),
    (r"#\s*(?:implement|fill\s+in)\s+(?:this|later|me)", "an unimplemented stub"),
    (r"\bnot\s+implemented\b", "a 'not implemented' branch"),
    (r"\bTBD\b", "a TBD left in the page"),
)
# A nav or button that goes nowhere. Counted rather than named, because one
# href="#" is a legitimate JS hook and a dozen is an unwired navigation bar.
_DEAD_LINK_RE = re.compile(r"""<a\b[^>]*href\s*=\s*["']#["'][^>]*>""", re.IGNORECASE)
_DEAD_LINK_LIMIT = 4


def _site_placeholder_warnings(body: str | None, extra_files: list[dict]) -> list[str]:
    """Unfinished-content shortfalls in what was just written.

    Reported back through the tool result rather than blocking the write: a
    refusal would lose the whole page, and a page with one TODO in a comment is
    still worth publishing and then fixing.
    """
    sources: list[tuple[str, str]] = []
    if body:
        sources.append(("index.html", str(body)))
    for entry in extra_files or []:
        blob = entry.get("bytes") or b""
        if not blob or len(blob) > 2_000_000:
            continue
        with contextlib.suppress(UnicodeDecodeError):
            sources.append((str(entry.get("path") or "file"), blob.decode("utf-8")))

    found: list[str] = []
    for label, text in sources:
        for pattern, description in _PLACEHOLDER_PATTERNS:
            if re.search(pattern, text, re.IGNORECASE):
                item = f"{label}: {description}"
                if item not in found:
                    found.append(item)
        dead = len(_DEAD_LINK_RE.findall(text))
        if dead >= _DEAD_LINK_LIMIT:
            found.append(f"{label}: {dead} links point at href='#' and go nowhere")
    return found[:12]


_FETCH_ABS_API_RE = re.compile(
    r"""(?:fetch|axios\.\w+|EventSource)\s*\(\s*['"`]\s*/api/"""
)
_WS_HARDCODED_RE = re.compile(
    r"""new\s+WebSocket\s*\(\s*['"`](?:wss?://|/api/)"""
)
_BOT_API_SLUG_RE = re.compile(r"""['"`]/bot/([A-Za-z0-9._ \-]{1,80})/api/""")


def _site_api_path_warnings(slug: str, body: str | None, extra_files: list[dict]) -> list[str]:
    """Frontend calls that can never reach this site's backend.

    The page is served under /bot/<slug>/, so fetch('/api/...') resolves
    to the domain root. Use the same-origin site mount, which also works on
    nested pages. A hardcoded /bot/<other>/api/... is the
    same bug with a different slug. Reported, not blocking: same rationale
    as _site_placeholder_warnings.
    """
    sources: list[tuple[str, str]] = []
    if body:
        sources.append(("index.html", str(body)))
    for entry in extra_files or []:
        blob = entry.get("bytes") or b""
        if not blob or len(blob) > 2_000_000:
            continue
        with contextlib.suppress(UnicodeDecodeError):
            sources.append((str(entry.get("path") or "file"), blob.decode("utf-8")))

    found: list[str] = []
    for label, text in sources:
        if not label.lower().endswith((".html", ".htm", ".js")):
            continue
        if _FETCH_ABS_API_RE.search(text):
            found.append(
                f"{label}: fetch('/api/...') uses the domain root — "
                f"set apiBase = new URL('{site_routes.server_path(slug)}/', location.origin) "
                "and resolve relative endpoint names with new URL('notes', apiBase)"
            )
        if _WS_HARDCODED_RE.search(text):
            found.append(
                f"{label}: hardcoded WebSocket URL — build it from "
                f"location.origin.replace('http', 'ws') + '/bot/{slug}/api/ws'"
            )
        found.extend(
            f"{label}: calls /bot/{match.group(1)}/api/... but this site "
            f"is {slug} — use {site_routes.server_path(slug)}/ and relative endpoint names"
            for match in _BOT_API_SLUG_RE.finditer(text)
            if match.group(1) != slug
        )
        for match in re.finditer(r"['\"`](/bot/[^'\"`\s]+)", text):
            path = match.group(1)
            if path.count('/bot/') > 1:
                found.append(
                    f"{label}: duplicated site prefix in {path!r}; "
                    f"start at {site_routes.server_path(slug)}/ exactly once"
                )
    return found


async def _write_site_file(site_dir: str, rel: str, blob: bytes) -> str:
    """Atomic write of one file inside a site. Returns '' or an error."""
    target = _site_child_path(site_dir, rel)
    if target is None:
        return f"{rel}: path escapes the site directory"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(target) + ".tmp"
    try:
        async with aiofiles.open(tmp, "wb") as f:
            await f.write(blob)
            await f.flush()
        os.replace(tmp, target)
    except Exception as e:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return f"{rel}: write failed: {e}"
    return ""


def _site_tree(site_dir: str, limit: int = 60) -> list[tuple[str, int]]:
    """(relative path, bytes) for everything in a site, sorted, index first."""
    base = Path(site_dir)
    out: list[tuple[str, int]] = []
    if not base.is_dir():
        return out
    for path in sorted(base.rglob("*")):
        if not path.is_file() or path.name.endswith(".tmp"):
            continue
        try:
            rel = str(path.relative_to(base))
            out.append((rel, path.stat().st_size))
        except (ValueError, OSError):
            continue
        if len(out) >= limit:
            break
    out.sort(key=lambda item: (item[0] != "index.html", item[0]))
    return out


def _site_ttl_seconds(control: dict) -> float:
    """0 means sites never expire. Default 24h, admin-tunable, not baked in."""
    try:
        hours = float(control.get("site_ttl_hours", 24) or 0)
    except (TypeError, ValueError):
        hours = 24.0
    return max(0.0, hours) * 3600.0


def site_expiry_label(entry: dict, control: dict) -> str:
    """'6h 12m left' / 'permanent' — shared by list_sites and edit_site."""
    if entry.get("permanent"):
        return "permanent"
    ttl = _site_ttl_seconds(control)
    per_site = entry.get("ttl_hours")
    if per_site is not None:
        try:
            ttl = max(0.0, float(per_site)) * 3600.0
        except (TypeError, ValueError):
            pass
    if ttl <= 0:
        return "permanent"
    remaining = ttl - (
        datetime.now(timezone.utc).timestamp() - float(entry.get("created_at", 0) or 0)
    )
    if remaining <= 0:
        return "expiring now"
    return f"{int(remaining // 3600)}h {int((remaining % 3600) // 60)}m left"


def _site_graph_note(bot, slug: str, *, refresh: bool = True) -> str:
    """One-line route graph for tool results. Never raises into the tool."""
    try:
        from maxwell.sites.knowledge_graph import graph_from_bot, refresh_site

        if refresh:
            note = refresh_site(bot, slug)
        else:
            graph = graph_from_bot(bot)
            note = graph.summarize_site(slug) if graph is not None else ""
        return f"\nGraph: {note}" if note else ""
    except Exception as e:
        logger.debug("site graph skipped: %s", e)
        return ""


# Optional hardening for operators whose static host does NOT set a CSP for
# generated pages. Off by default: a meta tag injected into the model's own
# document can only ever subtract from what the page was written to do, and
# the hosting layer is where this belongs. Flip `site_inject_csp` on in the
# dashboard if your deployment serves /bot without its own policy.
SITE_CSP_META = (
    '<meta http-equiv="Content-Security-Policy" '
    'content="default-src https: data: blob:; '
    "img-src https: data: blob:; "
    "style-src 'unsafe-inline' https:; "
    "script-src 'unsafe-inline' 'unsafe-eval' https:; "
    "font-src https: data:; "
    "connect-src https:; "
    'media-src https: data: blob:;">'
)


def _inject_site_csp(body: str) -> str:
    """Put SITE_CSP_META in the document head, unless the page set its own."""
    if re.search(
        r"http-equiv\s*=\s*[\"']?Content-Security-Policy", body, re.IGNORECASE
    ):
        return body
    if re.search(r"<head[^>]*>", body, re.IGNORECASE):
        return re.sub(
            r"(<head[^>]*>)",
            r"\1\n" + SITE_CSP_META,
            body,
            count=1,
            flags=re.IGNORECASE,
        )
    if re.search(r"<html[^>]*>", body, re.IGNORECASE):
        return re.sub(
            r"(<html[^>]*>)",
            r"\1\n<head>" + SITE_CSP_META + "</head>",
            body,
            count=1,
            flags=re.IGNORECASE,
        )
    return "<head>" + SITE_CSP_META + "</head>\n" + body


def _locked_site_action(execute):
    """Re-resolve authorization under the same slug lock as create/delete."""
    @wraps(execute)
    async def locked(self, message, name=None, *args, **kwargs):
        slug, _entry, _site_dir, error = self._resolve(message, name)
        if error:
            return error
        try:
            async with site_server.site_mutation(self.bot.config.DATA_DIR, slug):
                return await execute(self, message, name, *args, **kwargs)
        except site_server.SiteServerError as exc:
            return f"Error: {exc}"

    return locked


class _SiteOwnedTool(Tool):
    """Shared lookup for tools that act on an already-published site."""

    def __init__(self, bot):
        super().__init__(bot)
        self.base_dir = getattr(bot.config, "MAXWELL_SITE_DIR", "public/bot")
        public = str(getattr(bot.config, "MAXWELL_PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
        self.base_url = public + "/bot" if public else ""

    def _control(self) -> dict:
        return (
            getattr(self.bot, "control", {}) or getattr(self.bot, "_control", {}) or {}
        )

    def _resolve(self, message: Message, name: str | None):
        """(slug, entry, site_dir, None) or (None, None, None, error string)."""
        if not self.base_url:
            return None, None, None, "Error: public hosting requires MAXWELL_PUBLIC_BASE_URL."
        slug = re.sub(r"[^a-z0-9-]", "-", str(name or "").lower().strip())[:30].strip(
            "-"
        )
        if not slug:
            return None, None, None, "Error: name is required (the site slug)."
        if hasattr(self.bot, "_load_sites"):
            self.bot._load_sites(quiet=True)
        entry = (self.bot._sites or {}).get(slug)
        if not isinstance(entry, dict):
            return (
                None,
                None,
                None,
                (
                    f"Error: no site named '{slug}'. Call list_sites to see the slugs you own."
                ),
            )
        return slug, entry, os.path.join(self.base_dir, slug), None

    def _save_entry(self, slug: str, entry: dict) -> None:
        path = Path(self.bot.config.DATA_DIR) / "sites.json"
        with FileLock(path, timeout=15.0):
            sites = {}
            try:
                if path.exists():
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or any(not isinstance(value, dict) for value in data.values()):
                        raise ValueError("malformed site metadata")
                    sites = data
            except (json.JSONDecodeError, OSError, UnicodeError, ValueError) as exc:
                raise RuntimeError("refusing to overwrite unreadable site metadata") from exc
            if entry is None:
                sites.pop(slug, None)
            else:
                sites[slug] = entry
            _atomic_json_write_sync(path, sites)
            self.bot._sites = sites
            with contextlib.suppress(OSError):
                self.bot._sites_mtime = path.stat().st_mtime


class SiteTestTool(_SiteOwnedTool):
    """Load a published site in a real browser and report what broke."""

    tool_name = "site_test"

    def get_description(self):
        return (
            "Load one of your published sites in a browser and report what broke: "
            "console errors, uncaught exceptions, failed requests, broken assets, "
            "HTTP status, and whether the page actually rendered. "
            "Call after edit_site action=check. fetch_url only sees HTML. "
            "Params: name (slug), path (optional subpage or this site's URL), "
            "wait (seconds, default 2), screenshot (default true). "
            "Fix with edit_site or site_server, then test once more. "
            "Do not re-test the same URL without changing a file."
        )

    @_locked_site_action
    async def execute(
        self,
        message: Message,
        name: str | None = None,
        path: str | None = None,
        url: str | None = None,
        wait: Any = None,
        screenshot: Any = None,
        **kwargs,
    ) -> str:
        slug, entry, site_dir, err = self._resolve(message, name)
        if err:
            return err
        try:
            target = site_test.page_url(self.base_url, slug, path or url)
        except ValueError as e:
            return f"Error: {e}. path must be a page on this site."
        blocked = site_test_repeat_guard(message, f"{slug}:{target}")
        if blocked:
            return blocked
        try:
            wait_s = (
                float(wait) if wait is not None and str(wait).strip() != "" else 2.0
            )
        except (TypeError, ValueError):
            wait_s = 2.0
        wait_s = max(0.2, min(wait_s, 15.0))
        want_shot = parse_bool(screenshot, True)

        html = ""
        local = site_test.html_path_for_url(site_dir, slug, target)
        if local.is_file():
            with contextlib.suppress(OSError, UnicodeDecodeError):
                html = local.read_text(encoding="utf-8")

        asset_errors = [
            f"missing on disk: {rel}"
            for rel in site_test.missing_local_assets(html, site_dir, slug=slug)
        ]

        status, body, http_err = await site_test.http_get(target)
        if body and not html:
            with contextlib.suppress(UnicodeDecodeError):
                html = body.decode("utf-8")
        if html:
            linked = site_test.extract_assets(html, target)
            for item in await site_test.check_assets(linked):
                if item not in asset_errors:
                    asset_errors.append(item)

        backend_bits: list[str] = []
        if entry.get("server"):
            api_url = f"{self.base_url}/{slug}/api/"
            api_status, _, api_err = await site_test.http_get(api_url)
            if api_err:
                backend_bits.append(f"Python API {api_url} unreachable: {api_err}")
            else:
                backend_bits.append(f"Python API {api_url} HTTP {api_status}")
            # Visitors can probe public pages, but runtime output can contain
            # credentials and private application data just like backend source.
            owner = str(entry.get("user_id") or "")
            requester = str(getattr(getattr(message, "author", None), "id", "") or "")
            if (owner and owner == requester) or _caller_is_admin(self.bot, message):
                try:
                    log_text = await site_server.logs(
                        self.bot.config.DATA_DIR, slug, lines=20
                    )
                    clipped = (log_text or "").strip()
                    if clipped:
                        backend_bits.append("Recent logs:\n" + clipped)
                except Exception as e:
                    backend_bits.append(f"logs: {e}")
        if entry.get("backend"):
            public = getattr(self.bot.config, "MAXWELL_PUBLIC_BASE_URL", "").rstrip("/")
            kv_url = f"{public}/api/site/{slug}/kv"
            kv_status, _, kv_err = await site_test.http_get(kv_url)
            if kv_err:
                backend_bits.append(f"KV store {kv_url} unreachable: {kv_err}")
            else:
                backend_bits.append(f"KV store {kv_url} HTTP {kv_status}")

        browser = await site_test.probe_browser(
            target, wait=wait_s, screenshot=want_shot
        )

        probe: dict[str, Any] = {
            "url": target,
            "http_status": (
                browser["http_status"]
                if browser.get("http_status") is not None
                else status
            ),
            "http_error": http_err,
            "title": browser.get("title") or "",
            "console_errors": list(browser.get("console_errors") or []),
            "console_warnings": list(browser.get("console_warnings") or []),
            "page_errors": list(browser.get("page_errors") or []),
            "failed_requests": list(browser.get("failed_requests") or []),
            "asset_errors": asset_errors,
            "backend": "\n".join(backend_bits),
            "screenshot_png": browser.get("screenshot_png"),
            # What actually rendered. format_report uses these to catch a page
            # that returns 200 with a clean console and is still just a
            # "Loading…" shell — the failure mode behind "the site is listed
            # but it doesn't work".
            "has_canvas_or_media": browser.get("has_canvas_or_media"),
        }
        if browser.get("visible_text") is not None:
            probe["visible_text"] = browser["visible_text"]
        if browser.get("rendered_nodes") is not None:
            probe["rendered_nodes"] = browser["rendered_nodes"]
        if browser.get("browser"):
            probe["browser"] = browser["browser"]
        if browser.get("browser_error"):
            probe["browser_error"] = browser["browser_error"]
        if not probe["title"] and html:
            title_match = re.search(
                r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL
            )
            if title_match:
                probe["title"] = re.sub(r"\s+", " ", title_match.group(1)).strip()[:120]
        report = site_test.format_report(probe)
        # Record whether this site currently renders, so list_sites can say so
        # without loading a browser for every entry.
        with contextlib.suppress(Exception):
            await self._record_health(slug, entry, probe)
        return report

    async def _record_health(self, slug: str, entry: dict, probe: dict) -> None:
        """Persist the last site_test verdict on the site entry."""
        stub = site_test.describe_stub(probe)
        broken = bool(
            stub
            or probe.get("page_errors")
            or probe.get("asset_errors")
            or probe.get("http_error")
        )
        updated = dict(entry or {})
        health = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "ok": not broken,
        }
        if stub:
            health["stub"] = stub[:200]
        if updated.get("health") == health:
            return
        updated["health"] = health
        await asyncio.to_thread(self._save_entry, slug, updated)

"""Reply target selection and typing for tool responses."""

import asyncio
import contextlib
import logging
import re
from typing import Any

from maxwell.control_defaults import parse_bool

logger = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def _tool_reply_typing(bot, message, content: str = ""):
    """Use the bot's send-time typing helper when present; otherwise no-op."""
    helper = getattr(bot, "_reply_typing", None) if bot is not None else None
    if callable(helper):
        async with helper(getattr(message, "channel", None), content, message=message):
            yield
        return
    yield


_REPLY_HINT_NONE = {"no", "none", "false", "off", "0"}
_REPLY_HINT_THIS = {"this", "here", "current", "latest", "last", "them"}
_REPLY_HINT_PREV = {"previous", "earlier", "before", "prev"}
_REPLY_BOOL_WORDS = {"true", "false", "yes", "no", "on", "off", "0", "1"}


def normalize_reply_hint(value) -> str:
    return " ".join(str(value or "").strip().lower().split())


def score_reply_candidate(hint: str, *, author: str = "", content: str = "") -> int:
    """How well a recent line matches a short quote or name. No ids."""
    hint_n = normalize_reply_hint(hint)
    if not hint_n:
        return 0
    author_n = normalize_reply_hint(author)
    content_n = normalize_reply_hint(content)
    content_n = re.sub(r"^\[at [^\]]+\]\s*", "", content_n)
    if "(" in author_n:
        author_n = author_n.split("(", 1)[0].strip()
    score = 0
    if len(hint_n) <= 3:
        if content_n == hint_n:
            return 100
        if re.search(rf"\b{re.escape(hint_n)}\b", content_n):
            score = 80
        if author_n == hint_n:
            score = max(score, 75)
        return score
    if content_n == hint_n:
        score = 100
    elif content_n.startswith(hint_n):
        score = 85
    elif hint_n in content_n:
        score = 60 + min(20, int(20 * len(hint_n) / max(len(content_n), 1)))
    if author_n == hint_n or author_n.startswith(hint_n + " "):
        score = max(score, 75)
    elif hint_n in author_n:
        score = max(score, 55)
    return score


def _message_author_label(message) -> str:
    author = getattr(message, "author", None)
    if author is None:
        return ""
    return str(
        getattr(author, "display_name", None)
        or getattr(author, "name", None)
        or getattr(author, "id", "")
        or ""
    )


_CHANNEL_HISTORY_TIMEOUT = 2.5
_FETCH_MESSAGE_TIMEOUT = 2.0


async def _iter_recent_channel_messages(message, bot=None, limit: int = 20):
    """Live Discord history only.

    Do not fetch_message() every RAG/memory row. That path 429s Discord and
    stalled send_message for ~50s in busy rooms.
    """
    del bot  # memory fallback is a single fetch in resolve_send_reply_target
    channel = getattr(message, "channel", None)
    history = getattr(channel, "history", None)
    if not callable(history):
        return
    collected: list[Any] = []

    async def _collect():
        async for msg in history(limit=limit):
            collected.append(msg)
            if len(collected) >= limit:
                break

    try:
        await asyncio.wait_for(_collect(), timeout=_CHANNEL_HISTORY_TIMEOUT)
    except TimeoutError:
        # Partial history is still useful, but a silent timeout looked exactly
        # like an empty channel to every caller.
        logger.warning(
            "channel history timed out after %ss with %d message(s)",
            _CHANNEL_HISTORY_TIMEOUT,
            len(collected),
        )
    except Exception as e:
        logger.warning(
            "channel history read failed after %d msg(s): %s", len(collected), e
        )
    for msg in collected:
        yield msg


async def _fetch_channel_message(channel, message_id):
    fetch = getattr(channel, "fetch_message", None)
    if not callable(fetch) or not message_id:
        return None
    try:
        return await asyncio.wait_for(
            fetch(int(message_id)), timeout=_FETCH_MESSAGE_TIMEOUT
        )
    except Exception:
        return None


async def _memory_reply_candidate(message, hint_n: str, bot=None):
    """Score channel memory in-process, then fetch at most one Discord message."""
    if not hint_n or bot is None:
        return None
    mem = getattr(bot, "memory", None)
    getter = getattr(mem, "get_channel_memory", None) if mem is not None else None
    channel = getattr(message, "channel", None)
    cid = str(getattr(channel, "id", "") or "")
    if not callable(getter) or not cid:
        return None
    try:
        rows = await getter(cid)
    except Exception:
        return None
    trigger_id = str(getattr(message, "id", "") or "")
    best_row = None
    best_score = 0
    for row in reversed(list(rows or [])):
        if not isinstance(row, dict):
            continue
        mid = str(row.get("message_id") or "")
        if not mid or mid == trigger_id:
            continue
        score = score_reply_candidate(
            hint_n,
            author=str(row.get("author") or ""),
            content=str(row.get("content") or ""),
        )
        if score > best_score:
            best_score = score
            best_row = row
    if best_row is None or best_score < 55:
        return None
    return await _fetch_channel_message(channel, best_row.get("message_id"))


async def resolve_send_reply_target(message, reply=True, reply_to=None, bot=None):
    """Pick which Discord message to reply to from a quote or name."""
    hint = reply_to
    use_reply = reply
    if hint is None and isinstance(reply, str):
        raw = str(reply).strip()
        if raw and normalize_reply_hint(raw) not in _REPLY_BOOL_WORDS:
            hint = raw
            use_reply = True
    hint_n = normalize_reply_hint(hint)
    reply_on = parse_bool(use_reply, True)
    if hint_n in _REPLY_HINT_NONE:
        return None
    if not reply_on and not hint_n:
        return None
    if not hint_n or hint_n in _REPLY_HINT_THIS:
        return message

    recent: list[Any] = [
        msg async for msg in _iter_recent_channel_messages(message, bot=bot)
    ]
    if not recent:
        recent = [message]

    if hint_n in _REPLY_HINT_PREV:
        trigger_id = getattr(message, "id", None)
        for msg in recent:
            if getattr(msg, "id", None) != trigger_id:
                return msg
        return message

    best = None
    best_score = 0
    for msg in recent:
        score = score_reply_candidate(
            hint_n,
            author=_message_author_label(msg),
            content=str(getattr(msg, "content", "") or ""),
        )
        if score > best_score:
            best_score = score
            best = msg
    if best is not None and best_score >= 55:
        return best
    remembered = await _memory_reply_candidate(message, hint_n, bot=bot)
    if remembered is not None:
        return remembered
    return message

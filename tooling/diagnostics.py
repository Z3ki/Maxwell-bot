"""Owner notifications, diagnostics and dashboard traces."""

import contextlib
import os
import re
import time
import traceback
from datetime import datetime, timezone

import discord
from discord import Message

from maxwell.identity import identity_values
from tools import Tool


# Owner IDs come from env var only — no hardcoded defaults to leak in open-source.
# Load dotenv first so bare `python bot.py` sees MAXWELL_OWNER_IDS from .env
# (config.py also loads dotenv; this avoids import-order freezing empty OWNER_IDS).
try:
    from dotenv.main import load_dotenv as _load_dotenv_early
    from pathlib import Path as _PathEarly

    _load_dotenv_early(
        _PathEarly(
            os.getenv(
                # This module lives in tooling/, but the .env it documents is at
                # the repo root (config.py / doctor.py / api.storage all resolve
                # APP_ROOT/.env). `parent` pointed at tooling/.env, so the
                # documented early preload never loaded anything.
                "MAXWELL_ENV_FILE",
                _PathEarly(__file__).resolve().parents[1] / ".env",
            )
        ),
        override=False,
    )
except Exception:  # noqa: S110 - logging is not configured this early
    # Import-time .env preload before logging is configured, so there is
    # nowhere to report to. config.py loads .env again with override=True and
    # doctor.py reports a genuinely missing/unreadable .env.
    pass

OWNER_IDS = {
    item.strip()
    for item in os.environ.get("MAXWELL_OWNER_IDS", "").split(",")
    if item.strip()
}


def refresh_owner_ids() -> set[str]:
    """Re-read MAXWELL_OWNER_IDS from the environment (e.g. after dotenv)."""
    global OWNER_IDS
    OWNER_IDS = {
        item.strip()
        for item in os.environ.get("MAXWELL_OWNER_IDS", "").split(",")
        if item.strip()
    }
    return OWNER_IDS


class ReasoningLogTool(Tool):
    """Capture inspectable reasoning/decision metadata for dashboards."""

    def get_description(self):
        return (
            "Record a short reasoning trace before send_message/no_response. "
            "thoughts: one plain-English sentence only, no XML or JSON. "
            "intent: short label. decision: short label. "
            "confidence: optional low/medium/high. "
            "All values must be plain text. This does not reply to users."
        )

    _NESTED_TAG_RE = re.compile(
        r"</?(?:thoughts|intent|decision|confidence|assumptions|evidence|alternatives|risks|tool_plan|response_plan|data)\b[^>]*>",
        re.IGNORECASE,
    )

    @staticmethod
    def _sanitize_payload(raw: dict) -> dict:
        payload = {"thoughts": str(raw.get("thoughts", "")).strip()}
        payload.update({k: v for k, v in raw.items() if k != "thoughts"})
        thoughts = payload.get("thoughts", "")
        if "<" in thoughts and ">" in thoughts:
            extracted = {}
            for tag in ("intent", "decision", "confidence"):
                m = re.search(
                    rf"<{tag}>(.*?)</{tag}>", thoughts, re.IGNORECASE | re.DOTALL
                )
                if m:
                    extracted[tag] = m.group(1).strip()
            thoughts = ReasoningLogTool._NESTED_TAG_RE.sub("", thoughts).strip()
            if not thoughts:
                thoughts = " (no plain-text thoughts provided)"
            payload["thoughts"] = thoughts
            for k, v in extracted.items():
                payload.setdefault(k, v)
        for key in ("thoughts", "intent", "decision"):
            val = payload.get(key)
            if isinstance(val, str) and len(val) > 500:
                payload[key] = val[:497] + "..."
        payload.setdefault("intent", payload.get("decision", "reply"))
        payload.setdefault("confidence", str(payload.get("confidence") or ""))
        return payload

    async def execute(self, message: Message, **kwargs) -> str:
        try:
            payload = self._sanitize_payload(dict(kwargs or {}))
            await self.bot._record_llm_trace(message, payload)
            return "__REASONING_RECORDED__"
        except Exception as e:
            return f"Error recording reasoning: {e}"


def collect_debug_stats(bot, channel_id: str | None = None) -> str:
    """TTFT / TPS diagnostics from recent provider calls."""
    from providers import format_timing_debug

    provider = getattr(bot, "ai_provider", None)
    history = list(getattr(provider, "_timing_history", None) or [])
    if not history:
        last = getattr(provider, "_last_timing", None)
        if isinstance(last, dict) and last:
            history = [last]
    extra: list[str] = []
    queue = getattr(bot, "_reply_queue", None)
    if queue is not None and channel_id and hasattr(queue, "depth"):
        with contextlib.suppress(Exception):
            extra.append(f"queue depth {queue.depth(str(channel_id))}")
    active = getattr(bot, "_active_requests", None)
    if isinstance(active, dict):
        extra.append(f"in-flight turns {sum(1 for t in active.values() if t and not t.done())}")
    return format_timing_debug(history, extra=extra or None)


_OWNER_NOTIFY_MIN_INTERVAL = 45.0
_OWNER_NOTIFY_FINGERPRINT_TTL = 600.0
_OWNER_NOTIFY_HOUR_CAP = 12


def _report_context_lines(message) -> list[str]:
    if message is None:
        return []
    lines: list[str] = []
    author = getattr(message, "author", None)
    if author is not None:
        who = (
            getattr(author, "display_name", None)
            or getattr(author, "name", None)
            or "?"
        )
        lines.append(f"who: {who} ({getattr(author, 'id', '?')})")
    channel = getattr(message, "channel", None)
    guild = getattr(message, "guild", None)
    if channel is not None:
        ch_name = getattr(channel, "name", None)
        if not ch_name:
            ch_name = "DM" if guild is None else str(getattr(channel, "id", "?"))
        bit = f"where: #{ch_name} ({getattr(channel, 'id', '?')})"
        if guild is not None:
            bit += (
                f" in {getattr(guild, 'name', 'server')} "
                f"({getattr(guild, 'id', '?')})"
            )
        lines.append(bit)
    mid = getattr(message, "id", None)
    if mid is not None:
        lines.append(f"message_id: {mid}")
    content = str(getattr(message, "content", "") or "").replace("\n", " ").strip()
    if content:
        lines.append(f"request_chars: {len(content)}")
    return lines


def _redact_report_text(text: str) -> str:
    try:
        from maxwell.diagnostics_safety import redact_diagnostics

        return redact_diagnostics(str(text or ""))
    except Exception:
        return str(text or "")


async def notify_owner(
    bot,
    *,
    kind: str = "report",
    title: str,
    details: str = "",
    message=None,
    exc: BaseException | None = None,
) -> str:
    """DM the configured owner (CREATOR_ID / first owner) with a report."""
    if getattr(bot, "_owner_notify_sending", False):
        return "Error: already sending an owner report"
    kind = str(kind or "report").strip().lower() or "report"
    if kind not in {"report", "error", "info", "privacy"}:
        kind = "report"
    title = _redact_report_text(str(title or "").strip())[:240]
    if not title:
        return "Error: what/title is required"
    values = identity_values(getattr(bot, "config", None))
    uid = str(values.get("creator_id") or "").strip()
    owner_name = str(values.get("creator_name") or "owner").strip() or "owner"
    if not uid.isdigit():
        return "Error: no owner Discord id configured (CREATOR_ID / MAXWELL_OWNER_IDS)"
    self_id = getattr(getattr(bot, "user", None), "id", None)
    if self_id is not None and str(self_id) == uid:
        return "Error: owner id is this bot"
    now = time.monotonic()
    times: list[float] = getattr(bot, "_owner_notify_times", None) or []
    stamps: dict[str, float] = getattr(bot, "_owner_notify_fingerprints", None) or {}
    bot._owner_notify_times = times
    bot._owner_notify_fingerprints = stamps
    times[:] = [t for t in times if now - t < 3600]
    expired = [k for k, t in stamps.items() if now - t > _OWNER_NOTIFY_FINGERPRINT_TTL]
    for key in expired:
        stamps.pop(key, None)
    fingerprint = "|".join(
        (
            kind,
            title[:80],
            type(exc).__name__ if exc is not None else "",
        )
    )
    last_same = stamps.get(fingerprint)
    if last_same is not None and now - last_same < _OWNER_NOTIFY_FINGERPRINT_TTL:
        return "Owner already got this report recently; not sending a duplicate."
    if times and now - times[-1] < _OWNER_NOTIFY_MIN_INTERVAL:
        return "Owner report rate-limited; try again in a minute."
    if len(times) >= _OWNER_NOTIFY_HOUR_CAP:
        return "Owner report hourly cap reached; not sending."
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        f"**Maxwell {kind}**",
        title,
        f"when: {when}",
    ]
    lines.extend(_report_context_lines(message))
    extra = _redact_report_text(str(details or "").strip())
    if extra:
        lines.append("details:")
        lines.append(extra[:1500])
    if exc is not None:
        lines.append(f"error: {type(exc).__name__}")
        tb = "".join(traceback.format_list(traceback.extract_tb(exc.__traceback__)))
        tb = _redact_report_text(tb).strip()
        if tb:
            if len(tb) > 1200:
                tb = "…" + tb[-1200:]
            lines.append("```")
            lines.append(tb)
            lines.append("```")
    body = "\n".join(lines).strip()
    bot._owner_notify_sending = True
    try:
        getter = getattr(bot, "get_user", None)
        user = getter(int(uid)) if callable(getter) else None
        if user is None:
            fetch = getattr(bot, "fetch_user", None)
            if not callable(fetch):
                return f"Error: cannot resolve owner {uid}"
            user = await fetch(int(uid))
        if user is None:
            return f"Error: owner {uid} not found"
        dm = getattr(user, "dm_channel", None)
        if dm is None:
            create_dm = getattr(user, "create_dm", None)
            if not callable(create_dm):
                return "Error: cannot open owner DM"
            dm = await create_dm()
        sender = getattr(dm, "send", None)
        if not callable(sender):
            return "Error: owner DM cannot send"
        from plugins.discord_messages.impl import SendMessageTool

        chunks = SendMessageTool._chunks(body)
        for chunk in chunks:
            await sender(chunk)
        times.append(now)
        stamps[fingerprint] = now
        return f"Reported to {owner_name} ({uid})."
    except discord.Forbidden:
        return (
            f"Error: cannot DM owner {uid} — they have DMs closed or blocked this bot"
        )
    except Exception as send_exc:
        return f"Error sending owner DM: {send_exc}"
    finally:
        bot._owner_notify_sending = False

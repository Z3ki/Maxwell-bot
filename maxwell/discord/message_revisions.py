"""Bounded before/after notes for Discord edits and deletions.

The current wording stays the transcript body. Earlier wording is a short
snippet on that same channel row: at most two snippets, each capped, and at
most 99 counted edits. Embed-only link unfurls are not edits. Notes are never
copied to another channel or server.

In-memory notes cover the live turn and restart gaps. SQLite ``revision_text``
and ``prior_texts`` are the durable copy and follow normal history retention.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

MAX_PRIOR_SNIPPETS = 2
MAX_SNIPPET_CHARS = 160
MAX_EDIT_COUNT = 99
MAX_TRACKED_REVISIONS = 500
REVISION_TTL_SECONDS = 6 * 60 * 60


def normalize_message_text(value: Any) -> str:
    """Collapse whitespace so a rewrap is not a new edit."""
    return " ".join(str(value or "").split())


def snippet(value: Any, limit: int = MAX_SNIPPET_CHARS) -> str:
    """One line, quotes neutralized, hard-capped so repeats cannot grow."""
    text = normalize_message_text(value).replace('"', "'")
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _payload_signature(message: Any) -> dict[str, Any]:
    """Text, attachments, and stickers. Embeds are omitted on purpose.

    Discord adds link-preview embeds without the author changing the message.
    Those updates must not look like an edit.
    """
    text = normalize_message_text(getattr(message, "content", "") or "")
    attachments = tuple(
        (
            str(getattr(item, "id", "") or ""),
            str(getattr(item, "filename", "") or ""),
            str(getattr(item, "size", "") or ""),
        )
        for item in list(getattr(message, "attachments", None) or [])[:8]
    )
    stickers = tuple(
        (
            str(getattr(item, "id", "") or ""),
            str(getattr(item, "name", "") or ""),
        )
        for item in list(getattr(message, "stickers", None) or [])[:6]
    )
    return {"text": text, "attachments": attachments, "stickers": stickers}


def classify_edit(
    before: Any, after: Any, *, content_in_payload: bool | None
) -> dict[str, Any] | None:
    """What changed besides embeds.

    ``content_in_payload`` is True only when a raw update included ``content``.
    A first look at a message, or an embed-only partial with no cached before,
    is not an edit. ``None`` means nothing should be annotated.
    """
    if after is None:
        return None
    after_sig = _payload_signature(after)
    if before is None:
        if content_in_payload is not True:
            return None
        return {"kind": "uncached", "after": after_sig}
    before_sig = _payload_signature(before)
    text_changed = before_sig["text"] != after_sig["text"]
    attachments_changed = before_sig["attachments"] != after_sig["attachments"]
    stickers_changed = before_sig["stickers"] != after_sig["stickers"]
    if not (text_changed or attachments_changed or stickers_changed):
        return None
    return {
        "kind": "cached",
        "text_changed": text_changed,
        "attachments_changed": attachments_changed,
        "stickers_changed": stickers_changed,
        "prior_text": before_sig["text"],
        "after": after_sig,
    }


def _coerce_count(value: Any) -> int:
    try:
        count = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(MAX_EDIT_COUNT, count))


def _prior_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    priors: list[str] = []
    for item in value:
        text = snippet(item)
        if text and text not in priors:
            priors.append(text)
        if len(priors) >= MAX_PRIOR_SNIPPETS:
            break
    return priors


def note_from_metadata(metadata: dict | None) -> dict[str, Any] | None:
    """Rebuild a note from one transcript row. Empty when the row has none."""
    if not isinstance(metadata, dict) or not metadata:
        return None
    keys = (
        "revision_text",
        "prior_texts",
        "edit_count",
        "deleted",
        "payload_note",
        "prior_unavailable",
    )
    if not any(key in metadata for key in keys):
        return None
    return {
        "prior_texts": _prior_list(metadata.get("prior_texts")),
        "edit_count": _coerce_count(metadata.get("edit_count")),
        "prior_unavailable": bool(metadata.get("prior_unavailable")),
        "payload_note": str(metadata.get("payload_note") or ""),
        "deleted": bool(metadata.get("deleted")),
        "deleted_at": str(metadata.get("deleted_at") or ""),
        "edited_at": str(metadata.get("edited_at") or ""),
        "has_current_text": "revision_text" in metadata,
        "current_text": str(metadata.get("revision_text") or ""),
    }


def apply_revision(
    existing: dict | None,
    delta: dict | None,
    after_text: str,
    *,
    now: str = "",
) -> dict[str, Any]:
    """Fold one observation into the bounded note.

    The first and the latest distinct earlier wordings are kept. Middle edits
    are counted and dropped. ``current_text`` is the wording to compare on the
    next uncached update; it is not shown as a quote.
    """
    existing = existing or {}
    previous_text = str(existing.get("current_text") or "")
    had_current = bool(existing.get("has_current_text"))
    note: dict[str, Any] = {
        "edit_count": _coerce_count(existing.get("edit_count")),
        "prior_texts": _prior_list(existing.get("prior_texts")),
        "prior_unavailable": bool(existing.get("prior_unavailable")),
        "payload_note": str(existing.get("payload_note") or ""),
        "deleted": bool(existing.get("deleted")),
        "deleted_at": str(existing.get("deleted_at") or ""),
        "edited_at": str(existing.get("edited_at") or ""),
        "current_text": snippet(after_text),
        "has_current_text": had_current,
    }
    if delta is None:
        note["has_current_text"] = True
        return note
    stamp = now or datetime.now(timezone.utc).isoformat()
    if delta.get("kind") == "uncached":
        after_norm = normalize_message_text(after_text)
        if had_current and normalize_message_text(previous_text) == after_norm:
            note["has_current_text"] = True
            return note
        if had_current:
            delta = {
                "kind": "cached",
                "text_changed": True,
                "attachments_changed": False,
                "stickers_changed": False,
                "prior_text": previous_text,
            }
        else:
            note["edit_count"] = min(MAX_EDIT_COUNT, note["edit_count"] + 1)
            note["prior_unavailable"] = not note["prior_texts"]
            note["edited_at"] = stamp
            note["has_current_text"] = True
            return note
    if delta.get("text_changed"):
        prior = snippet(delta.get("prior_text") or "") or "(empty)"
        priors = list(note["prior_texts"])
        if not priors:
            priors = [prior]
        elif priors[-1] != prior:
            if len(priors) == 1:
                priors.append(prior)
            else:
                priors[-1] = prior
            if len(priors) >= 2 and priors[0] == priors[-1]:
                priors = [priors[0]]
        note["prior_texts"] = priors[:MAX_PRIOR_SNIPPETS]
        note["prior_unavailable"] = False
        note["payload_note"] = ""
        note["edit_count"] = min(MAX_EDIT_COUNT, note["edit_count"] + 1)
        note["edited_at"] = stamp
    elif delta.get("attachments_changed") or delta.get("stickers_changed"):
        bits = [
            label
            for label, changed in (
                ("attachments", delta.get("attachments_changed")),
                ("stickers", delta.get("stickers_changed")),
            )
            if changed
        ]
        note["payload_note"] = " and ".join(bits) + " changed"
        note["edit_count"] = min(MAX_EDIT_COUNT, note["edit_count"] + 1)
        note["edited_at"] = stamp
    note["current_text"] = snippet(after_text)
    note["has_current_text"] = True
    return note


def mark_deleted_note(existing: dict | None, *, now: str = "") -> dict[str, Any]:
    """Flag a note deleted without copying any new message body."""
    note = dict(existing or {})
    note["deleted"] = True
    note["deleted_at"] = now or datetime.now(timezone.utc).isoformat()
    return note


def note_from_mapping(record: dict | None) -> dict[str, Any]:
    """Annotation fields only. ``current_text`` is not a quote."""
    if not isinstance(record, dict):
        return {}
    priors = _prior_list(record.get("prior_texts"))
    count = _coerce_count(record.get("edit_count"))
    payload = str(record.get("payload_note") or "").strip()
    deleted = bool(record.get("deleted"))
    unavailable = bool(record.get("prior_unavailable"))
    if not (priors or count or payload or deleted or unavailable):
        return {}
    return {
        "prior_texts": priors,
        "edit_count": count,
        "payload_note": payload,
        "deleted": deleted,
        "prior_unavailable": unavailable,
    }


def combine_revision(record: dict | None, overlay: dict | None) -> dict[str, Any]:
    """Prefer the newer edit trail. A delete on either side still shows."""
    base = note_from_mapping(record)
    extra = note_from_mapping(overlay)
    if not extra:
        return base
    if not base:
        return extra
    extra_count = extra.get("edit_count", 0)
    base_count = base.get("edit_count", 0)
    extra_has_trail = bool(
        extra.get("prior_texts")
        or extra.get("prior_unavailable")
        or extra.get("payload_note")
        or extra_count
    )
    chosen = dict(extra if extra_count >= base_count and extra_has_trail else base)
    chosen["deleted"] = bool(base.get("deleted") or extra.get("deleted"))
    return chosen


def format_revision_annotation(note: dict | None) -> str:
    """Compact suffix such as ``[edited ×3: "hi" → "hello"] [deleted]``."""
    data = note_from_mapping(note)
    if not data:
        return ""
    parts: list[str] = []
    priors = data["prior_texts"]
    count = data["edit_count"]
    if priors or count or data["prior_unavailable"] or data["payload_note"]:
        label = "edited" if count <= 1 else f"edited ×{count}"
        if priors:
            if len(priors) == 1:
                body = f'was "{priors[0]}"'
            else:
                body = f'"{priors[0]}" → "{priors[-1]}"'
            parts.append(f"[{label}: {body}]")
        elif data["payload_note"] and not data["prior_unavailable"]:
            parts.append(f"[{label}: {data['payload_note']}]")
        else:
            parts.append("[edited]")
    if data["deleted"]:
        parts.append("[deleted]")
    return " ".join(parts)


def append_revision_annotation(text: str, note: dict | None, *, limit: int) -> str:
    """Append the annotation, keeping it inside ``limit`` when the body is long."""
    suffix = format_revision_annotation(note)
    body = str(text or "")
    if limit < 0:
        limit = 0
    if not suffix:
        return body[:limit]
    gap = 1 if body else 0
    room = max(0, limit - len(suffix) - gap)
    body = body[:room].rstrip()
    if not body:
        return suffix[:limit]
    combined = f"{body} {suffix}"
    if len(combined) <= limit:
        return combined
    return combined[:limit]


def _revision_buckets(bot: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    store = getattr(bot, "_message_revisions", None)
    order = getattr(bot, "_message_revision_order", None)
    if not isinstance(store, dict):
        bot._message_revisions = {}
        store = bot._message_revisions
    if not isinstance(order, list):
        bot._message_revision_order = []
        order = bot._message_revision_order
    return store, order


def _evict_revisions(
    store: dict[str, dict[str, Any]], order: list[str], now: float
) -> None:
    kept: list[str] = []
    for mid in order:
        entry = store.get(mid)
        if not entry or now - float(entry.get("at") or 0) > REVISION_TTL_SECONDS:
            store.pop(mid, None)
            continue
        kept.append(mid)
    while len(kept) > MAX_TRACKED_REVISIONS:
        store.pop(kept.pop(0), None)
    order[:] = kept


def remember_revision(
    bot: Any,
    *,
    channel_id: str,
    guild_id: str,
    message_id: str,
    note: dict[str, Any],
) -> None:
    """Keep one note for this channel's message. A different channel cannot read it."""
    mid = str(message_id or "")
    cid = str(channel_id or "")
    if not mid or not cid or not isinstance(note, dict):
        return
    store, order = _revision_buckets(bot)
    now = time.monotonic()
    if mid in order:
        order.remove(mid)
    store[mid] = {
        "channel_id": cid,
        "guild_id": str(guild_id or ""),
        "note": dict(note),
        "at": now,
    }
    order.append(mid)
    _evict_revisions(store, order, now)


def forget_revision(bot: Any, channel_id: str, message_id: str) -> None:
    """Drop one channel's note. A different channel's entry is left alone."""
    mid = str(message_id or "")
    store = getattr(bot, "_message_revisions", None)
    if not mid or not isinstance(store, dict) or mid not in store:
        return
    entry = store.get(mid) or {}
    if str(entry.get("channel_id") or "") != str(channel_id or ""):
        return
    store.pop(mid, None)
    order = getattr(bot, "_message_revision_order", None)
    if isinstance(order, list):
        while mid in order:
            order.remove(mid)


def revision_overlay_for(
    bot: Any, channel_id: str, message_id: str, guild_id: str = ""
) -> dict[str, Any] | None:
    """The live note for this channel only, or None when it is missing or stale."""
    mid = str(message_id or "")
    cid = str(channel_id or "")
    store = getattr(bot, "_message_revisions", None)
    if not mid or not cid or not isinstance(store, dict):
        return None
    entry = store.get(mid)
    if not isinstance(entry, dict):
        return None
    if str(entry.get("channel_id") or "") != cid:
        return None
    stored_guild = str(entry.get("guild_id") or "")
    asked_guild = str(guild_id or "")
    if stored_guild and asked_guild and stored_guild != asked_guild:
        return None
    now = time.monotonic()
    if now - float(entry.get("at") or 0) > REVISION_TTL_SECONDS:
        store.pop(mid, None)
        order = getattr(bot, "_message_revision_order", None)
        if isinstance(order, list):
            while mid in order:
                order.remove(mid)
        return None
    note = entry.get("note")
    return dict(note) if isinstance(note, dict) else None

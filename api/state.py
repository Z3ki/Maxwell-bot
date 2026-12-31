"""State sanitizers and domain load/save helpers for the Maxwell API server.

Reads/writes the JSON state files in data/ (bot control, memory/context,
autonomy, context cleanup, commands). No route handlers, no auth logic.
Imports only from api.storage, api.config, and repo-root control_defaults — no
circular imports.
"""

import hashlib
import json
import time

from api.config import (
    MAX_LTM_CHARS,
    MAX_LTM_LINES,
)
from api.storage import (
    _commands_path,
    _context_path,
    _control_path,
    _inbox_path,
    _load,
    _load_for_write,
    _memory_text_path,
    _safe_list,
    _safe_object,
    atomic_json_write,
)

try:
    from maxwell.control_defaults import (  # noqa: E402
        DEAD_CONTROL_KEYS,
        DEFAULT_CONTROL,
        GUILD_CAPABILITIES,
        KNOWN_TOOLS,
        sanitize_control as _sanitize_control,
    )
except ImportError:
    DEAD_CONTROL_KEYS = set()
    DEFAULT_CONTROL = {}
    GUILD_CAPABILITIES = {}
    KNOWN_TOOLS = set()

    def _sanitize_control(control):
        return dict(control or {})


def _load_control():
    control = dict(DEFAULT_CONTROL)
    loaded = _safe_object(_load(_control_path()))
    control.update(loaded)
    return _sanitize_control(control)


def _normalize_memory_line(content: str) -> str:
    return " ".join(str(content).split())[:MAX_LTM_CHARS]


def _memory_lines():
    path = _memory_text_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    return [_normalize_memory_line(line) for line in lines if line.strip()][
        :MAX_LTM_LINES
    ]


def _memory_json():
    return [{"id": i + 1, "content": line} for i, line in enumerate(_memory_lines())]


def _normalize_context_content(content: str) -> str:
    return " ".join(str(content or "").split())[:1200]


def _context_entry_id(raw: dict) -> str:
    existing = str(raw.get("id") or "").strip()
    if existing:
        return existing[:32]
    stable = json.dumps(
        {
            "scope": raw.get("scope") or "global",
            "content": _normalize_context_content(raw.get("content", "")),
            "created_at": raw.get("created_at") or "",
            "source_user_id": raw.get("source_user_id") or "",
            "source_channel_id": raw.get("source_channel_id") or "",
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha1(
        stable.encode("utf-8"), usedforsecurity=False
    ).hexdigest()[:8]


def _sanitize_context_entries(data):
    if not isinstance(data, list):
        return []
    now = time.time()
    out = []
    for raw in data:
        if not isinstance(raw, dict):
            continue
        content = _normalize_context_content(raw.get("content", ""))
        if not content:
            continue
        expires_at = str(raw.get("expires_at") or "")
        if expires_at:
            try:
                from datetime import datetime as _dt
                from datetime import timezone as _tz

                _exp_dt = _dt.fromisoformat(expires_at[:19].replace("Z", "+00:00"))
                if _exp_dt.tzinfo is None:
                    _exp_dt = _exp_dt.replace(tzinfo=_tz.utc)
                if _exp_dt.timestamp() <= now:
                    continue
            except Exception:  # noqa: S110 - deliberate, see comment
                # Unparseable expires_at: keep the entry rather than dropping
                # a fact over a bad timestamp. No module logger here by
                # design — api.state stays import-light.
                pass
        try:
            importance = int(raw.get("importance", 5))
        except (TypeError, ValueError):
            importance = 5
        visibility = str(raw.get("visibility") or "shared")[:32]
        if visibility not in {"private", "shared", "admin_only", "public_hint"}:
            visibility = "shared"
        tags = raw.get("tags", [])
        if isinstance(tags, str):
            tags = [tags]
        if not isinstance(tags, list):
            tags = []
        out.append(
            {
                "id": _context_entry_id(raw),
                "scope": str(raw.get("scope") or "global")[:80],
                "visibility": visibility,
                "importance": max(1, min(importance, 10)),
                "content": content,
                "source_user_id": str(raw.get("source_user_id") or "")[:64],
                "source_channel_id": str(raw.get("source_channel_id") or "")[:64],
                "source_guild_id": str(raw.get("source_guild_id") or "")[:64],
                "source_kind": str(raw.get("source_kind") or "unknown")[:32],
                "tags": [str(t).strip()[:32] for t in tags if str(t).strip()][:12],
                "created_at": str(raw.get("created_at") or "")[:64],
                "last_seen_at": str(
                    raw.get("last_seen_at") or raw.get("created_at") or ""
                )[:64],
                "expires_at": expires_at[:64],
            }
        )
    out.sort(
        key=lambda e: (e.get("last_seen_at", ""), e.get("created_at", "")), reverse=True
    )
    return out[:1000]


def _load_context_entries():
    return _sanitize_context_entries(_load(_context_path()))


def _load_context_entries_for_write():
    return _sanitize_context_entries(_load_for_write(_context_path(), list, []))


async def _save_context_entries(entries):
    await atomic_json_write(_context_path(), entries[:1000])








def _load_inbox():
    data = _safe_object(_load(_inbox_path()))
    items = data.get("items", [])
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _load_commands():
    return _safe_list(_load(_commands_path()))


def _load_commands_for_write():
    return _load_for_write(_commands_path(), list, [])

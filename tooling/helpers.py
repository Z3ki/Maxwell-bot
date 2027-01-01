"""Shared helpers for Maxwell tools.

Tool classes live in ``plugins/*/impl.py``. This module keeps the
helpers, private bases, and constants those classes share.

All tools return a result string for the LLM. They do NOT send errors
to the Discord channel — errors are returned as strings so the LLM can
generate a natural response. Only success outputs (images, DMs) are
sent directly to their target.
"""

import contextlib
import html
from functools import wraps
import ipaddress
import json
import logging
import os
import random
import re
import shlex
import shutil
import socket
import site_routes
import tempfile
import time
import traceback
import wave
import zipfile
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, ClassVar, cast
from urllib.parse import quote, unquote, urljoin, urlparse

import aiofiles
import aiohttp
import asyncio
import base64
import uuid
import discord
from discord import Activity, File, Message, Status
from tools import Tool
from control_defaults import parse_bool
from process_utils import communicate_process
from identity import identity_values, process_name
import site_backend
import site_server
import site_test
from utils import (  # single source of truth, fd-safe
    FileLock,
    _atomic_json_write_sync,
    actor_is_admin,
    docker_bind_path,
    is_direct_image_url,
    is_gif_page_url,
)

logger = logging.getLogger(__name__)

# Chess is optional: if python-chess is missing the chess_* tools will not be
# registered, but nothing else breaks. __CHESS_IMPORTED__ gates the tool classes.
try:  # noqa: E402
    import chess as _chess  # noqa: F401

    from chess_game import (
        ChessManager as _ChessManager,
        annotate_legal_moves as _chess_annotate_legal_moves,
        choose_bot_move as _chess_choose_bot_move,
        board_ascii as _chess_board_ascii,
        get_manager as _chess_get_manager,
        position_notes as _chess_position_notes,
        render_board_png as _chess_render_board_png,
    )

    __CHESS_IMPORTED__ = True
except ModuleNotFoundError as _chess_err:  # pragma: no cover - missing optional dep
    if _chess_err.name != "chess":
        raise  # An unrelated broken import is a programming error, not a missing chess dependency.
    __CHESS_IMPORTED__ = False
    _ChessManager = None
    _chess_annotate_legal_moves = None
    _chess_choose_bot_move = None
    _chess_board_ascii = None
    _chess_get_manager = None
    _chess_position_notes = None
    _chess_render_board_png = None
    _chess = None
    logger.warning("chess tools disabled: python-chess not importable (%s)", _chess_err)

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


def _clean_discord_name(value: str | None, *, max_len: int = 100) -> str:
    text = str(value or "").strip()
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text[:max_len].strip()


def _clean_channel_name(value: str | None) -> str:
    text = _clean_discord_name(value, max_len=100).lower()
    text = re.sub(r"\s+", "-", text).strip("-")
    return text[:100]


# Bash heredoc opener at an unquoted `<<`. Models almost always write the
# redirect on the same line as the delimiter (`cat << 'EOF' > file.py`); a
# here-string (`<<<`) is not a heredoc. Optional `<<-` (tab-stripped body)
# is accepted. Callers must only apply this at unquoted `<<` positions —
# a raw substring/regex search false-positives on `python3 -c "...<<Main"`.
_HEREDOC_OPENER_RE = re.compile(
    r"""
    <<(?!<)
    -?
    [ \t]*
    (?:
        '([A-Za-z_][A-Za-z0-9_-]*)'
      | "([A-Za-z_][A-Za-z0-9_-]*)"
      | \\?([A-Za-z_][A-Za-z0-9_-]*)
    )
    """,
    re.VERBOSE,
)


def _heredoc_token(match: re.Match) -> str:
    return match.group(1) or match.group(2) or match.group(3)


def _line_bounds(text: str, idx: int) -> tuple[int, int]:
    start = text.rfind("\n", 0, idx) + 1
    end = text.find("\n", idx)
    if end < 0:
        end = len(text)
    return start, end


def _heredoc_closer_span(
    command: str, body_start: int, delimiter: str
) -> tuple[bool, int | None, int]:
    """Return `(closed, closer_line_start, index_after_heredoc)`."""
    n = len(command)
    if body_start >= n:
        return False, None, n
    pos = body_start
    while pos <= n:
        nl = command.find("\n", pos)
        line_end = n if nl < 0 else nl
        if command[pos:line_end].strip() == delimiter:
            after = n if nl < 0 else nl + 1
            return True, pos, after
        if nl < 0:
            return False, None, n
        pos = nl + 1
    return False, None, n


def _scan_bash_heredocs(command: str) -> tuple[list[dict[str, Any]], bool]:
    """Find real bash heredocs, ignoring `<<` inside quotes or comments.

    Single quotes, double quotes, and `#` comments are not heredoc contexts.
    Here-strings (`<<<`) are skipped. Once an opener is accepted, its body is
    literal text (so `<<` inside the body does not open a nested heredoc).
    """
    text = str(command or "")
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    arith_depth = 0
    blocks: list[dict[str, Any]] = []
    saw_unparsed = False

    while i < n:
        c = text[i]

        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == '"':
                in_double = False
            i += 1
            continue

        # Unquoted command text (including inside backticks / $()).
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        # Arithmetic expansion `$(( ... ))`. A `<<` here is the left-shift
        # operator, never a heredoc opener; without this the shift was reported
        # as an unparseable heredoc and the whole command was rejected.
        if c == "$" and text.startswith("((", i + 1):
            arith_depth += 1
            i += 3
            continue
        if c == ")" and arith_depth > 0 and text.startswith("))", i):
            arith_depth -= 1
            i += 2
            continue
        if c == "'":
            in_single = True
            i += 1
            continue
        if c == '"':
            in_double = True
            i += 1
            continue
        if c == "#" and (i == 0 or text[i - 1] in " \t\n;&|(){}"):
            nl = text.find("\n", i)
            i = n if nl < 0 else nl
            continue
        if arith_depth > 0:
            i += 1
            continue
        if c == "<" and i + 1 < n and text[i + 1] == "<":
            if i + 2 < n and text[i + 2] == "<":
                i += 3
                continue
            match = _HEREDOC_OPENER_RE.match(text, i)
            line_start, line_end = _line_bounds(text, i)
            opener_text = text[line_start:line_end].strip()
            if not match:
                saw_unparsed = True
                i += 2
                continue
            delimiter = _heredoc_token(match)
            body_start = n if line_end >= n else line_end + 1
            closed, closer_start, after = _heredoc_closer_span(
                text, body_start, delimiter
            )
            blocks.append(
                {
                    "delimiter": delimiter,
                    "opener_text": opener_text,
                    "body_start": body_start,
                    "closer_start": closer_start,
                    "after": after,
                    "closed": closed,
                }
            )
            i = after
            continue
        i += 1

    return blocks, saw_unparsed


def _heredoc_delimiter(line: str) -> str | None:
    """Return the heredoc delimiter token if `line` opens a heredoc."""
    blocks, _ = _scan_bash_heredocs(line)
    if not blocks:
        return None
    return str(blocks[0]["delimiter"])


def _strip_heredoc_blocks(command: str) -> str:
    """Return `command` with heredoc bodies removed.

    A heredoc looks like `... << 'EOF'` (or `<< "EOF"` / `<<EOF` / `<<-EOF`)
    followed by lines of literal content ending with a line containing only
    the delimiter. Redirects and pipes after the delimiter on the opener line
    (`cat << 'EOF' > file`, `python3 - <<'PY' | tee out.py`) are part of the
    command, not the body. Stripping the body lets us validate the remaining
    (non-heredoc) parts as a single line.
    """
    text = str(command or "")
    blocks, _ = _scan_bash_heredocs(text)
    if not blocks:
        return text.rstrip("\n")
    out: list[str] = []
    prev = 0
    for block in blocks:
        body_start = int(block["body_start"])
        out.append(text[prev:body_start])
        if block["closed"]:
            closer_start = int(block["closer_start"])
            after = int(block["after"])
            out.append(text[closer_start:after])
            prev = after
        else:
            prev = len(text)
            break
    out.append(text[prev:])
    return "".join(out).rstrip("\n")


def _unterminated_heredoc_error(command: str) -> str | None:
    """Explain a newline violation caused by a malformed heredoc.

    Return a targeted hint when a heredoc was never closed so the caller
    is told exactly what to fix.
    """
    blocks, saw_unparsed_opener = _scan_bash_heredocs(command)
    for block in blocks:
        if not block["closed"]:
            opener = str(block["delimiter"])
            opener_text = str(block["opener_text"])
            return (
                f"heredoc opened with `{opener_text}` but never closed — add a final "
                f"line containing exactly `{opener}` (nothing else, no trailing text)"
            )
    if saw_unparsed_opener:
        return (
            "could not parse the heredoc opener — use `cat << 'EOF' > file` "
            "(quoted delimiter; `> file` on the same line is fine), then the "
            "file body, then a line containing only EOF"
        )
    return None


def _caller_is_admin(bot, message) -> bool:
    """Operator check for a live Discord message. Bots and webhooks never pass."""
    return actor_is_admin(bot, message)


def _is_private_chat(message) -> bool:
    """True for 1:1 DMs and group DMs. False when there is no message."""
    if message is None:
        return False
    channel = getattr(message, "channel", None)
    if isinstance(channel, (discord.DMChannel, discord.GroupChannel)):
        return True
    if getattr(message, "guild", None) is not None:
        return False
    if getattr(channel, "guild", None) is not None:
        return False
    return True


def _destination_is_current_chat(message, dest_id: int) -> bool:
    """True when dest_id is this channel, or the other person in this DM."""
    channel = getattr(message, "channel", None)
    origin = _parse_snowflake(getattr(channel, "id", None))
    if origin is not None and origin == dest_id:
        return True
    people = []
    recipient = getattr(channel, "recipient", None)
    if recipient is not None:
        people.append(recipient)
    people.extend(getattr(channel, "recipients", None) or [])
    for person in people:
        pid = _parse_snowflake(getattr(person, "id", None))
        if pid is not None and pid == dest_id:
            return True
    return False


def _is_path_allowed(path: str, allowed_base: str) -> bool:
    """Return True if `path` resolves to a regular file under `allowed_base`.

    Blocks path traversal, absolute escapes, and symlinks that point outside
    the allowed directory. Used to stop LLM-driven file reads.
    """
    if not path or not isinstance(path, str):
        return False
    try:
        base = Path(allowed_base).resolve()
        target = Path(path).resolve()
        if not target.is_file():
            return False
        # is_relative_to rejects .. escapes and symlinks outside base
        return target.is_relative_to(base)
    except (OSError, ValueError):
        return False


def _safe_attachment_filename(name: str | None, default: str = "attachment") -> str:
    """Return a safe Discord attachment filename.

    Strips path components, control characters, and leading dots, then limits
    length. Keeps the original extension when possible.
    """
    raw = str(name or default).strip()
    # Take only the final path segment and strip any query/fragment junk
    raw = Path(raw).name
    # Remove control chars and anything that isn't a safe filename character
    raw = re.sub(r"[^A-Za-z0-9._-]", "_", raw)
    # Collapse repeated separators
    raw = re.sub(r"[._-]{2,}", "_", raw)
    # Avoid hidden files and names that are only dots/separators
    raw = raw.lstrip(".")
    if not raw or raw in {"", ".", ".."}:
        raw = default
    # Limit total length; reserve space for any suffix the caller may add
    max_len = 80
    if len(raw) > max_len:
        stem, ext = os.path.splitext(raw)
        raw = stem[: max_len - len(ext)] + ext
    return raw


# _atomic_json_write_sync imported from utils.py (fd-safe, single source of truth)


async def _resolve_guild(bot, message: Message, guild_id: str | None = None):
    if guild_id:
        try:
            gid = int(str(guild_id).strip())
        except (TypeError, ValueError):
            return None, f"Error: invalid guild_id: {guild_id}"
        guild = bot.get_guild(gid)
        if not guild:
            return None, f"Error: I am not in server {guild_id} or it is not cached"
        return guild, ""
    if getattr(message, "guild", None):
        return message.guild, ""
    return None, "Error: guild_id is required when using this from DMs or group chats"


def _visible_to(channel, requester):
    if requester is None:
        return False
    permissions = getattr(channel, "permissions_for", None)
    try:
        return callable(permissions) and bool(permissions(requester).view_channel)
    except Exception:
        return False


async def _resolve_listing_guild(bot, message, guild_id=None):
    guild = getattr(message, "guild", None)
    if guild is None or (guild_id and str(guild_id) != str(guild.id)):
        return None, "Error: server listings are restricted to the current server."
    return guild, ""


def _guild_me(guild):
    return getattr(guild, "me", None) or getattr(guild, "self_member", None)


# Discord permission names that unlock server mod/admin tools. Basic send/view
# flags stay out so the model is not told it is a "mod" just for chatting.
_MOD_PERM_NAMES = (
    "administrator",
    "manage_guild",
    "manage_channels",
    "manage_roles",
    "manage_messages",
    "manage_nicknames",
    "manage_webhooks",
    "manage_expressions",
    "manage_emojis",
    "manage_emojis_and_stickers",
    "manage_events",
    "manage_threads",
    "kick_members",
    "ban_members",
    "moderate_members",
    "mute_members",
    "deafen_members",
    "move_members",
    "view_audit_log",
    "mention_everyone",
    "pin_messages",
    "create_instant_invite",
    "create_expressions",
)

_PERM_ALIASES = {
    "manage_emojis": "manage_expressions",
    "manage_emojis_and_stickers": "manage_expressions",
    "manage_expressions": "manage_expressions",
    "delete_messages": "manage_messages",
}

# Extra flags shown when listing a user's role permissions. Not used to
# unlock mod tools — chatting does not make someone a moderator.
_BASIC_PERM_NAMES = (
    "view_channel",
    "send_messages",
    "send_messages_in_threads",
    "create_public_threads",
    "create_private_threads",
    "read_message_history",
    "embed_links",
    "attach_files",
    "add_reactions",
    "use_external_emojis",
    "use_external_stickers",
    "connect",
    "speak",
    "use_voice_activation",
    "stream",
    "change_nickname",
    "use_application_commands",
    "send_polls",
    "send_voice_messages",
)

# Which tools a detected perm actually unlocks. administrator is handled as all.
_CAP_TOOLS: dict[str, tuple[str, ...]] = {
    "manage_channels": (
        "create_category",
        "create_channel",
        "edit_category",
        "edit_channel",
        "move_channel",
        "clone_channel",
        "sync_channel",
        "delete_channel",
        "lock_channel",
        "lockdown",
        "set_channel_permissions",
        "list_permissions",
    ),
    "kick_members": ("kick_member",),
    "ban_members": ("ban_member", "unban_member", "list_bans", "softban_member"),
    "moderate_members": ("timeout_member", "list_timeouts"),
    "manage_roles": (
        "manage_role",
        "lock_channel",
        "lockdown",
        "set_channel_permissions",
        "list_permissions",
    ),
    "manage_messages": ("purge_messages", "delete_message", "pin_message"),
    "pin_messages": ("pin_message",),
    "manage_nicknames": ("set_member_nickname",),
    "mute_members": ("voice_mod",),
    "deafen_members": ("voice_mod",),
    "move_members": ("voice_mod",),
    "manage_guild": ("edit_server",),
    "view_audit_log": ("audit_log",),
    "manage_expressions": ("manage_emoji",),
    "create_instant_invite": ("create_invite", "manage_invites"),
}

_ALL_MOD_TOOLS = tuple(
    dict.fromkeys(name for names in _CAP_TOOLS.values() for name in names)
)
# Guild/moderation tools plus anything that posts into another Discord room.
# Hidden and refused in DMs/group DMs so opening DMs does not hand strangers
# a remote mod console. Shell, sites, search, and current-chat send_message
# stay available. create_invite is kept: it can target another server the
# asker already has create_instant_invite in, and execute still checks that.
DM_BLOCKED_TOOLS = (
    frozenset(_ALL_MOD_TOOLS)
    | {
        "leave_server",
        "list_admin_servers",
        "list_servers",
        "list_channels",
        "list_roles",
        "list_members",
        "forward_message",
        "set_nickname",
        "create_thread",
        "thread_control",
    }
) - {"create_invite"}
_SNOWFLAKE_RE = re.compile(r"(\d{15,22})")
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd])?\s*$", re.I)


def _canon_perm(name: str) -> str:
    return _PERM_ALIASES.get(name, name)


def _perms_to_caps(perms) -> tuple[set[str], str]:
    # `not perms` is True for discord.Permissions.none() too, which is a valid
    # cached Permissions with every bit clear (a plain member, or a bot with no
    # elevated rights). Only None means "we could not read them".
    if perms is None:
        return set(), "permissions are not cached"
    caps: set[str] = set()
    if getattr(perms, "administrator", False):
        caps.add("administrator")
        caps.update(_canon_perm(n) for n in _MOD_PERM_NAMES if n != "administrator")
        return caps, ""
    for name in _MOD_PERM_NAMES:
        if getattr(perms, name, False):
            caps.add(_canon_perm(name))
    return caps, ""


def _admin_caps(guild, me=None, channel=None) -> tuple[set[str], str]:
    me = me or _guild_me(guild)
    if not me:
        return set(), "bot member is not cached"
    return _perms_to_caps(_member_channel_perms(me, channel))


def _resolve_requester_member(guild, message):
    author = getattr(message, "author", None) if message is not None else None
    if author is None:
        return None
    if guild is None:
        return author
    author_guild = getattr(author, "guild", None)
    if author_guild is not None and getattr(author_guild, "id", None) == getattr(
        guild, "id", None
    ):
        return author
    uid = getattr(author, "id", None)
    getter = getattr(guild, "get_member", None)
    if uid is not None and callable(getter):
        with contextlib.suppress(Exception):
            member = getter(int(uid) if str(uid).isdigit() else uid)
            if member is not None:
                return member
    # A User is not a guild Member. Reusing it here can apply permissions from
    # the wrong guild or let a synthetic object supply forged permission bits.
    return None


def _member_channel_perms(member, channel=None):
    if member is None:
        return None
    if channel is not None:
        permissions_for = getattr(channel, "permissions_for", None)
        if callable(permissions_for):
            try:
                perms = permissions_for(member)
            except Exception:
                return None
            return perms
        # A target channel is required for channel-level checks. Do not fall
        # back to guild-wide permissions when its overwrites cannot be read.
        return None
    return getattr(member, "guild_permissions", None)


def _member_caps(member, channel=None) -> tuple[set[str], str]:
    if member is None:
        return set(), "member is not cached"
    return _perms_to_caps(_member_channel_perms(member, channel))


def _has_cap(caps: set[str], cap: str) -> bool:
    return "administrator" in caps or cap in caps or _canon_perm(cap) in caps


def _has_guild_cap(guild, cap: str) -> bool:
    caps, _reason = _admin_caps(guild)
    return _has_cap(caps, cap)


def _tools_for_caps(caps: set[str]) -> list[str]:
    if "administrator" in caps:
        return list(_ALL_MOD_TOOLS)
    found: list[str] = []
    seen: set[str] = set()
    for cap, names in _CAP_TOOLS.items():
        if cap not in caps:
            continue
        for name in names:
            if name not in seen:
                seen.add(name)
                found.append(name)
    return found


def _mod_tools_allowed(guild, message) -> set[str]:
    """Mod tools both the bot and the person asking can actually use."""
    if guild is None:
        return set()
    channel = getattr(message, "channel", None)
    bot_caps, _ = _admin_caps(guild, channel=channel)
    user_caps, _ = _member_caps(_resolve_requester_member(guild, message), channel)
    return set(_tools_for_caps(bot_caps)) & set(_tools_for_caps(user_caps))


# Mod tools gated by _mod_tools_allowed. delete_message stays open for own
# messages and create_invite can target another server the asker manages;
# both still check permissions inside the tool.
_GATED_MOD_TOOLS = frozenset(_ALL_MOD_TOOLS) - {"delete_message", "create_invite"}

# Permissions that decide which server actions exist this turn, in prompt order.
_ACTION_PERM_NAMES = (
    "manage_channels",
    "manage_roles",
    "move_members",
    "mute_members",
    "deafen_members",
    "kick_members",
    "ban_members",
    "moderate_members",
    "manage_messages",
    "pin_messages",
    "manage_nicknames",
    "manage_guild",
    "view_audit_log",
    "manage_expressions",
    "create_instant_invite",
)


def _turn_action_caps(guild, message) -> tuple[set[str] | None, set[str] | None]:
    """Channel-effective caps for (asker, bot), the same view tool gating uses.

    None means that side could not be read. Only the current guild and the
    asker's Member in it are consulted, never another server.
    """
    channel = getattr(message, "channel", None) if message is not None else None
    me = _guild_me(guild)
    bot_caps = None
    if me is not None and _member_channel_perms(me, channel) is not None:
        bot_caps, _ = _admin_caps(guild, me, channel)
    member = _resolve_requester_member(guild, message)
    user_caps = None
    if member is not None and _member_channel_perms(member, channel) is not None:
        user_caps, _ = _member_caps(member, channel)
    return user_caps, bot_caps


def _voice_state_text(member) -> str:
    voice = getattr(member, "voice", None)
    vc = getattr(voice, "channel", None)
    if vc is None:
        return "not in voice"
    return f"in voice #{getattr(vc, 'name', 'voice')} ({getattr(vc, 'id', '?')})"


def _permission_context_line(guild, message) -> str:
    """Per-turn line: who can do which server action here, and why not.

    Uses channel-effective permissions for the asker and for the bot, matching
    _mod_tools_allowed. An action runs only when both sides hold the perm.
    """
    if guild is None or message is None:
        return ""
    user_caps, bot_caps = _turn_action_caps(guild, message)
    channel = getattr(message, "channel", None)
    where = f"#{getattr(channel, 'name', None) or 'this channel'}"
    head = f"Action permissions in {where} (asker AND me both need the perm): "
    if user_caps is None and bot_caps is None:
        body = "unknown (permissions not readable); actions stay checked when run"
    else:
        user_admin = user_caps is not None and "administrator" in user_caps
        bot_admin = bot_caps is not None and "administrator" in bot_caps
        available: list[str] = []
        asker_lacks: list[str] = []
        bot_lacks: list[str] = []
        both_lack: list[str] = []
        for cap in _ACTION_PERM_NAMES:
            user_ok = user_caps is not None and _has_cap(user_caps, cap)
            bot_ok = bot_caps is not None and _has_cap(bot_caps, cap)
            if user_ok and bot_ok:
                available.append(cap)
            elif bot_ok:
                asker_lacks.append(cap)
            elif user_ok:
                bot_lacks.append(cap)
            else:
                both_lack.append(cap)
        if user_admin and bot_admin:
            bits = ["available=all (both administrator)"]
        else:
            bits = [f"available={', '.join(available) or 'none'}"]
            if user_caps is None:
                bits.append("asker perms unreadable")
            elif asker_lacks:
                bits.append(f"asker lacks={', '.join(asker_lacks)}")
            if bot_caps is None:
                bits.append("my perms unreadable")
            elif bot_lacks:
                bits.append(f"I lack={', '.join(bot_lacks)}")
            if both_lack and user_caps is not None and bot_caps is not None:
                bits.append(f"both lack={', '.join(both_lack)}")
        body = " | ".join(bits)
        if not (user_admin and bot_admin):
            body += (
                ". Tools for unavailable actions are hidden. If asked for one, "
                "say whether the asker or I lack which permission; do not guess "
                "or promise it"
            )
    member = _resolve_requester_member(guild, message)
    voice = f" | Asker {_voice_state_text(member)}" if member is not None else ""
    return head + body + voice + "."


def _mod_tool_refusal(guild, message, tool: str, params=None) -> str:
    """Explain why a gated mod tool cannot run here, or "" if it may proceed.

    Mirrors _mod_tools_allowed (it never allows more). Calls aimed at another
    server via guild_id are left to the tool's own checks for that server.
    """
    if guild is None or tool not in _GATED_MOD_TOOLS:
        return ""
    target = (params or {}).get("guild_id") if isinstance(params, dict) else None
    if target not in (None, "") and str(target).strip() != str(getattr(guild, "id", "")):
        return ""
    if tool in _mod_tools_allowed(guild, message):
        return ""
    needed = tuple(cap for cap, names in _CAP_TOOLS.items() if tool in names)
    shown = " or ".join(needed) or "the required permission"
    user_caps, bot_caps = _turn_action_caps(guild, message)
    user_ok = user_caps is not None and any(_has_cap(user_caps, c) for c in needed)
    bot_ok = bot_caps is not None and any(_has_cap(bot_caps, c) for c in needed)
    channel = getattr(message, "channel", None)
    where = (
        f"#{getattr(channel, 'name', None) or 'this channel'} in "
        f"{getattr(guild, 'name', None) or 'this server'}"
    )
    member = _resolve_requester_member(guild, message)
    who = getattr(member, "display_name", None) or getattr(member, "name", None) or "you"
    if not user_ok and not bot_ok:
        return (
            f"Error: {tool} is unavailable: neither {who} nor I have {shown} "
            f"in {where}. Do not retry."
        )
    if not bot_ok:
        return (
            f"Error: {tool} is unavailable: I (the bot) lack {shown} in {where}. "
            "A server admin must grant my role that permission. Do not retry."
        )
    return (
        f"Error: {tool} is unavailable: {who} lacks {shown} in {where}. "
        "I only run this for people who hold that permission. Do not retry."
    )


def _needed_cap_label(cap: str, alt_caps: tuple[str, ...] = ()) -> str:
    needed = tuple(dict.fromkeys((cap,) + tuple(alt_caps)))
    return needed[0] if len(needed) == 1 else " or ".join(needed)


def _missing_cap(
    guild,
    cap: str,
    message=None,
    *,
    alt_caps: tuple[str, ...] = (),
    channel=None,
) -> str:
    """Refuse unless the bot AND the person asking have the Discord perm."""
    needed = tuple(dict.fromkeys((cap,) + tuple(alt_caps)))
    shown = _needed_cap_label(cap, alt_caps)
    name = getattr(guild, "name", "this server")
    bot_caps, _reason = _admin_caps(guild, channel=channel)
    if not any(_has_cap(bot_caps, c) for c in needed):
        return (
            f"Error: I do not have {shown}/admin in {name}. "
            "Run list_admin_servers to see roles, perms, and which tools I can use."
        )
    if message is None:
        return ""
    member = _resolve_requester_member(guild, message)
    user_caps, _ureason = _member_caps(member, channel)
    if any(_has_cap(user_caps, c) for c in needed):
        return ""
    who = (
        getattr(member, "display_name", None)
        or getattr(member, "name", None)
        or "you"
    )
    return (
        f"Error: {who} does not have {shown} in {name}. "
        "I only run that Discord tool if the person asking has the matching permission."
    )


def _mod_reason(message) -> str:
    name = process_name() or "Bot"
    return f"{name} admin tool requested by {getattr(message, 'author', '?')}"


def _parse_snowflake(value) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.isdigit():
        try:
            return int(text)
        except ValueError:
            return None
    match = _SNOWFLAKE_RE.search(text)
    if not match:
        return None
    return int(match.group(1))


def _parse_duration_seconds(value, default: int | None = None) -> int | None:
    text = str(value or "").strip().lower()
    if not text:
        return default
    if text in {"0", "off", "none", "clear", "remove", "stop", "undo"}:
        return 0
    match = _DURATION_RE.match(text)
    if not match:
        try:
            return max(0, int(float(text)))
        except (TypeError, ValueError):
            return None
    amount = float(match.group(1))
    unit = (match.group(2) or "s").lower()
    return int(amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit])


def _member_top_position(member) -> int:
    top = getattr(member, "top_role", None)
    if top is not None:
        return int(getattr(top, "position", 0) or 0)
    roles = list(getattr(member, "roles", None) or [])
    if not roles:
        return 0
    return max(int(getattr(role, "position", 0) or 0) for role in roles)


def _guild_owner_id(guild):
    return getattr(guild, "owner_id", None) or getattr(
        getattr(guild, "owner", None), "id", None
    )


def _is_guild_owner(guild, member) -> bool:
    owner_id = _guild_owner_id(guild)
    member_id = getattr(member, "id", None)
    return owner_id is not None and member_id is not None and owner_id == member_id


def _actor_outranks(actor, other) -> bool:
    """Discord hierarchy: a member can manage only roles and people below them."""
    return _member_top_position(actor) > _member_top_position(other)


def _named_roles(me, guild) -> list:
    roles = list(getattr(me, "roles", None) or [])
    roles.sort(key=lambda role: int(getattr(role, "position", 0) or 0), reverse=True)
    everyone_id = getattr(guild, "id", None)
    named = []
    for role in roles:
        is_default = False
        checker = getattr(role, "is_default", None)
        if callable(checker):
            with contextlib.suppress(Exception):
                is_default = bool(checker())
        if is_default or getattr(role, "id", None) == everyone_id:
            continue
        named.append(role)
    return named


def _role_label(role) -> str:
    name = getattr(role, "name", None) or "role"
    rid = getattr(role, "id", "?")
    pos = getattr(role, "position", "?")
    return f"{name} ({rid}, pos {pos})"


def _guild_access_line(guild) -> str:
    """One prompt line: roles, elevated perms, and which mod tools can run."""
    if guild is None:
        return ""
    name = str(getattr(guild, "name", None) or "this server").strip() or "this server"
    gid = getattr(guild, "id", "?")
    me = _guild_me(guild)
    caps, reason = _admin_caps(guild, me)
    roles = _named_roles(me, guild) if me else []
    role_txt = ", ".join(getattr(r, "name", "role") for r in roles[:8]) or "@everyone"
    if reason and not caps:
        return (
            f"Your Discord access in {name} ({gid}): could not read "
            f"member/permissions ({reason})."
        )
    if "administrator" in caps:
        return (
            f"Your Discord access in {name} ({gid}): roles={role_txt} | "
            "perms=administrator | tools=all guild mod tools (channels, roles, "
            "kick, ban, timeout, purge, voice, emoji, server, audit log)"
        )
    if not caps:
        return (
            f"Your Discord access in {name} ({gid}): roles={role_txt} | "
            "perms=none | no kick/ban/channel/role tools here — "
            "list_admin_servers shows servers where you do."
        )
    tools = _tools_for_caps(caps)
    return (
        f"Your Discord access in {name} ({gid}): roles={role_txt} | "
        f"perms={', '.join(sorted(caps))} | "
        f"tools={', '.join(tools) if tools else 'none'}"
    )


def _member_role_perm_bits(member, guild, *, limit: int = 16) -> str:
    roles = _named_roles(member, guild) if member else []
    if not roles:
        return "@everyone"
    bits = []
    for role in roles[:limit]:
        granted = _role_elevated_perms(role)
        extra = f" [{', '.join(granted)}]" if granted else ""
        bits.append(f"{getattr(role, 'name', 'role')}{extra}")
    if len(roles) > limit:
        bits.append(f"+{len(roles) - limit} more")
    return ", ".join(bits)


def _user_access_line(guild, member) -> str:
    """Per-turn line: the asker's roles, role perms, and which mod tools they can authorize."""
    if guild is None or member is None:
        return ""
    name = str(getattr(guild, "name", None) or "this server").strip() or "this server"
    gid = getattr(guild, "id", "?")
    uname = (
        getattr(member, "display_name", None)
        or getattr(member, "name", None)
        or "user"
    )
    uid = getattr(member, "id", "?")
    role_txt = _member_role_perm_bits(member, guild)
    caps, reason = _member_caps(member)
    if reason and not caps:
        perm_txt = f"none ({reason})"
        tool_txt = "none"
    elif "administrator" in caps:
        perm_txt = "administrator"
        tool_txt = "all guild mod tools"
    else:
        perm_txt = ", ".join(sorted(caps)) if caps else "none"
        tools = _tools_for_caps(caps)
        tool_txt = ", ".join(tools) if tools else "none"
    return (
        f"Asker {uname} ({uid}) Discord access in {name} ({gid}): "
        f"roles={role_txt} | perms={perm_txt} | "
        f"tools they can authorize={tool_txt}"
    )


def _guild_access_detail(guild) -> str:
    me = _guild_me(guild)
    caps, reason = _admin_caps(guild, me)
    name = getattr(guild, "name", "server")
    gid = getattr(guild, "id", "?")
    lines = [f"{name} (ID: {gid})"]
    if me is None:
        lines.append(f"  member: not cached ({reason or 'unknown'})")
        return "\n".join(lines)
    top = getattr(me, "top_role", None)
    lines.append(
        f"  top role: {_role_label(top) if top else 'none'} | "
        f"hierarchy pos {_member_top_position(me)}"
    )
    roles = _named_roles(me, guild)
    if roles:
        bits = []
        for role in roles[:12]:
            granted = _role_elevated_perms(role)
            extra = (
                f" grants {', '.join(granted)}"
                if granted
                else " (cosmetic / no extra mod perms)"
            )
            bits.append(f"{_role_label(role)}{extra}")
        lines.append("  roles: " + "; ".join(bits))
    else:
        lines.append("  roles: @everyone only")
    if reason and not caps:
        lines.append(f"  perms: none ({reason})")
    elif "administrator" in caps:
        lines.append("  perms: administrator (every guild mod tool)")
    else:
        lines.append("  perms: " + (", ".join(sorted(caps)) if caps else "none"))
    tools = _tools_for_caps(caps)
    lines.append("  tools: " + (", ".join(tools) if tools else "none"))
    channels = list(getattr(guild, "channels", []) or [])
    cats = [ch for ch in channels if isinstance(ch, discord.CategoryChannel)]
    text = [ch for ch in channels if isinstance(ch, discord.TextChannel)]
    voice = [ch for ch in channels if isinstance(ch, discord.VoiceChannel)]
    lines.append(
        f"  channels: categories {len(cats)} text {len(text)} voice {len(voice)}"
    )
    return "\n".join(lines)


def _moderation_block(guild, me, target, *, action: str, actor=None) -> str:
    if target is None or me is None:
        return "Error: member is unavailable"
    my_id = getattr(me, "id", None)
    their_id = getattr(target, "id", None)
    if (
        their_id is not None
        and their_id == my_id
        and action
        in {
            "kick",
            "ban",
            "timeout",
            "voice",
            "nick",
        }
    ):
        return f"Error: I cannot {action} myself"
    owner_id = _guild_owner_id(guild)
    if owner_id is not None and their_id == owner_id:
        return f"Error: I cannot {action} the server owner"
    if _member_top_position(target) >= _member_top_position(me):
        shown = getattr(target, "display_name", None) or their_id
        return (
            f"Error: {shown}'s top role is equal or higher than mine "
            f"(role hierarchy). I cannot {action} them."
        )
    # Discord enforces hierarchy for the bot account. The person who asked
    # must also outrank the target, or a lower role with the permission bit
    # can kick, ban, or time out people above them.
    if actor is None:
        return "Error: the person asking could not be verified in this server"
    if _is_guild_owner(guild, actor):
        return ""
    if not _actor_outranks(actor, target):
        shown = getattr(target, "display_name", None) or their_id
        who = getattr(actor, "display_name", None) or "you"
        return (
            f"Error: {shown}'s top role is equal or higher than {who}'s "
            f"(role hierarchy). I cannot {action} them."
        )
    return ""


def _actor_role_block(guild, actor, role) -> str:
    """Refuse role edits the asker could not perform themselves."""
    if role is None:
        return "Error: role is unavailable"
    if actor is None:
        return "Error: the person asking could not be verified in this server"
    if _is_guild_owner(guild, actor):
        return ""
    if int(getattr(role, "position", 0) or 0) >= _member_top_position(actor):
        return (
            f"Error: role {getattr(role, 'name', role)} is equal or higher than "
            "your top role (hierarchy)"
        )
    return ""


def _refuse_permissions_above_actor(guild, message, perms) -> str:
    """A manage_roles member cannot grant bits they do not hold."""
    if perms is None:
        return ""
    actor = _resolve_requester_member(guild, message)
    if _is_guild_owner(guild, actor):
        return ""
    actor_perms = getattr(actor, "guild_permissions", None)
    if getattr(actor_perms, "administrator", False):
        return ""
    if actor_perms is None:
        return "Error: your permissions could not be checked"
    denied = []
    try:
        pairs = list(perms)
    except TypeError:
        pairs = []
    for item in pairs:
        if not isinstance(item, tuple) or len(item) != 2:
            continue
        name, value = item
        if value and not getattr(actor_perms, name, False):
            denied.append(str(name))
    if denied:
        return (
            "Error: you cannot grant permissions you do not have: "
            + ", ".join(denied)
        )
    return ""


def _find_role(guild, spec):
    if guild is None:
        return None, "Error: no server"
    rid = _parse_snowflake(spec)
    roles = list(getattr(guild, "roles", []) or [])
    getter = getattr(guild, "get_role", None)
    if rid is not None:
        role = None
        if callable(getter):
            role = getter(rid)
        if role is None:
            role = next((r for r in roles if getattr(r, "id", None) == rid), None)
        if role is None:
            return None, f"Error: role {spec} not found"
        return role, ""
    wanted = str(spec or "").strip().lstrip("@").lower()
    if not wanted:
        return None, "Error: role_id or role_name is required"
    matches = [r for r in roles if str(getattr(r, "name", "")).lower() == wanted]
    if len(matches) == 1:
        return matches[0], ""
    if len(matches) > 1:
        return None, f"Error: multiple roles named '{spec}', use role_id"
    return None, f"Error: role '{spec}' not found"


async def _resolve_member(guild, spec):
    if guild is None:
        return None, "Error: no server"
    uid = _parse_snowflake(spec)
    getter = getattr(guild, "get_member", None)
    fetch = getattr(guild, "fetch_member", None)
    if uid is not None:
        member = getter(uid) if callable(getter) else None
        if member is None and callable(fetch):
            try:
                member = await fetch(uid)
            except discord.NotFound:
                return (
                    None,
                    f"Error: user {uid} is not in {getattr(guild, 'name', 'this server')}",
                )
            except discord.Forbidden:
                return (
                    None,
                    f"Error: cannot fetch members in {getattr(guild, 'name', 'this server')}",
                )
            except Exception as exc:
                return None, f"Error fetching member: {exc}"
        if member is None:
            return (
                None,
                f"Error: user {uid} is not in {getattr(guild, 'name', 'this server')}",
            )
        return member, ""
    wanted = str(spec or "").strip().lstrip("@").lower()
    if not wanted:
        return None, "Error: user_id is required"
    members = list(getattr(guild, "members", []) or [])
    matches = []
    for member in members:
        names = {
            str(getattr(member, "name", "") or "").lower(),
            str(getattr(member, "display_name", "") or "").lower(),
            str(getattr(member, "global_name", "") or "").lower(),
            str(getattr(member, "nick", "") or "").lower(),
        }
        names.discard("")
        if wanted in names:
            matches.append(member)
    if len(matches) == 1:
        return matches[0], ""
    if len(matches) > 1:
        return None, f"Error: multiple members match '{spec}', use user_id"
    return None, (
        f"Error: member '{spec}' not found in cache; use their numeric user id"
    )


def _permissions_from_names(raw) -> "discord.Permissions | None":
    text = str(raw or "").strip()
    if not text:
        return None
    perms = discord.Permissions.none()
    unknown = []
    for part in text.split(","):
        key = part.strip().lower().replace(" ", "_")
        if not key:
            continue
        key = _canon_perm(key)
        if not hasattr(perms, key):
            unknown.append(key)
            continue
        try:
            setattr(perms, key, True)
        except Exception:
            unknown.append(key)
    if unknown and not any(getattr(perms, n, False) for n, _v in perms):
        return None
    return perms


def _colour_from_text(raw):
    text = str(raw or "").strip().lstrip("#")
    if not text:
        return None
    try:
        return discord.Colour(int(text, 16))
    except (TypeError, ValueError):
        return None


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


def _find_category(guild, category_id: str | None = None, category_name: str | None = None):
    if category_id:
        raw = str(category_id).strip().lower()
        if raw in {"none", "null", "uncategorized", "0"}:
            return None, ""
        try:
            cid = int(str(category_id).strip())
        except (TypeError, ValueError):
            return None, f"Error: invalid category_id: {category_id}"
        category = discord.utils.get(getattr(guild, "categories", []) or [], id=cid)
        if not category:
            return None, f"Error: category {category_id} not found in {guild.name}"
        return category, ""
    if category_name:
        wanted = str(category_name).strip().lower()
        if wanted in {"none", "null", "uncategorized"}:
            return None, ""
        matches = [
            cat
            for cat in (getattr(guild, "categories", []) or [])
            if cat.name.lower() == wanted
        ]
        if not matches:
            return (
                None,
                f"Error: category named '{category_name}' not found in {guild.name}",
            )
        if len(matches) > 1:
            return (
                None,
                f"Error: multiple categories named '{category_name}', use category_id",
            )
        return matches[0], ""
    return None, ""


async def _lock_target(channel, locked: bool, reason: str) -> str:
    target = getattr(getattr(channel, "guild", None), "default_role", None)
    if target is None:
        return f"Error: @everyone role is unavailable for {_channel_label(channel)}"
    try:
        overwrite = channel.overwrites_for(target)
        if isinstance(channel, discord.VoiceChannel) or isinstance(
            channel, getattr(discord, "StageChannel", type(None))
        ):
            overwrite.connect = False if locked else None
        else:
            overwrite.send_messages = False if locked else None
            overwrite.send_messages_in_threads = False if locked else None
        await channel.set_permissions(target, overwrite=overwrite, reason=reason)
    except discord.Forbidden:
        return f"Error: Discord denied locking {_channel_label(channel)}"
    except Exception as e:
        return f"Error locking {_channel_label(channel)}: {e}"
    return ""


def _channel_label(channel) -> str:
    name = getattr(channel, "name", None) or str(getattr(channel, "id", "unknown"))
    return f"#{name} ({getattr(channel, 'id', '?')})"


def _channel_kind(channel) -> str:
    if channel is None:
        return "unknown"
    if isinstance(channel, discord.CategoryChannel):
        return "category"
    if isinstance(channel, discord.VoiceChannel):
        return "voice"
    stage = getattr(discord, "StageChannel", None)
    if stage is not None and isinstance(channel, stage):
        return "stage"
    forum = getattr(discord, "ForumChannel", None)
    if forum is not None and isinstance(channel, forum):
        return "forum"
    if isinstance(channel, discord.Thread):
        return "thread"
    type_val = getattr(channel, "type", None)
    type_name = str(getattr(type_val, "name", type_val) or "").lower().replace(" ", "_")
    mapping = {
        "text": "text",
        "0": "text",
        "voice": "voice",
        "2": "voice",
        "category": "category",
        "4": "category",
        "forum": "forum",
        "15": "forum",
        "stage_voice": "stage",
        "stage": "stage",
        "13": "stage",
        "news": "announcement",
        "5": "announcement",
        "public_thread": "thread",
        "private_thread": "thread",
        "news_thread": "thread",
    }
    if type_name in mapping:
        return mapping[type_name]
    hinted = str(getattr(channel, "kind", "") or "").strip().lower()
    if hinted:
        return hinted
    if getattr(channel, "bitrate", None) is not None:
        return "voice"
    if getattr(channel, "category_id", None) is None and getattr(
        channel, "channels", None
    ) is not None:
        return "category"
    return "text"


def _query_hit(query: str | None, *parts) -> bool:
    wanted = str(query or "").strip().lower()
    if not wanted:
        return True
    blob = " ".join(str(p or "") for p in parts).lower()
    return wanted in blob


def _dt_day(value) -> str:
    if value is None:
        return ""
    fmt = getattr(value, "strftime", None)
    if callable(fmt):
        with contextlib.suppress(Exception):
            return str(fmt("%Y-%m-%d"))
    return str(value)[:10]


def _role_color_hex(role) -> str:
    colour = getattr(role, "colour", None)
    if colour is None:
        colour = getattr(role, "color", None)
    val = getattr(colour, "value", colour)
    try:
        n = int(val)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    return f"#{n:06X}"


def _granted_perm_names(perms, *, elevated_only: bool = False) -> list[str]:
    if perms is None:
        return []
    if getattr(perms, "administrator", False):
        return ["administrator"]
    names: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        key = _canon_perm(str(name))
        if key in seen:
            return
        seen.add(key)
        names.append(key)

    try:
        items = list(perms)
    except Exception:
        items = None
    if items and isinstance(items[0], tuple) and len(items[0]) == 2:
        for raw_name, value in items:
            if not value:
                continue
            key = _canon_perm(str(raw_name))
            if elevated_only and key not in set(_MOD_PERM_NAMES) and key not in _PERM_ALIASES:
                continue
            _add(key)
        return names
    scan = _MOD_PERM_NAMES if elevated_only else _MOD_PERM_NAMES + _BASIC_PERM_NAMES
    for name in scan:
        if name == "administrator":
            continue
        if getattr(perms, name, False):
            _add(name)
    return names


def _role_elevated_perms(role) -> list[str]:
    return _granted_perm_names(getattr(role, "permissions", None), elevated_only=True)


def _role_all_perms(role) -> list[str]:
    return _granted_perm_names(getattr(role, "permissions", None), elevated_only=False)


def _format_member_roles_detail(member, guild=None) -> list[str]:
    """Every role on a member plus that role's permissions and effective caps."""
    guild = guild or getattr(member, "guild", None)
    roles = list(getattr(member, "roles", None) or [])
    roles.sort(key=lambda role: int(getattr(role, "position", 0) or 0), reverse=True)
    lines: list[str] = []
    if not roles:
        lines.append("Roles: none cached")
    else:
        bits = []
        for role in roles:
            granted = _role_all_perms(role)
            extra = (
                f" grants {', '.join(granted)}"
                if granted
                else " (no extra perms)"
            )
            bits.append(f"{_role_label(role)}{extra}")
        lines.append("Roles: " + "; ".join(bits))
    caps, reason = _member_caps(member)
    if reason and not caps:
        lines.append(f"Effective perms: none ({reason})")
    elif "administrator" in caps:
        lines.append("Effective perms: administrator")
    else:
        lines.append(
            "Effective perms: " + (", ".join(sorted(caps)) if caps else "none")
        )
    tools = _tools_for_caps(caps)
    lines.append(
        "Mod tools they can authorize: " + (", ".join(tools) if tools else "none")
    )
    return lines


def _format_role_line(role) -> str:
    bits = [_role_label(role)]
    color = _role_color_hex(role)
    if color:
        bits.append(color)
    members = getattr(role, "members", None)
    if members is not None:
        with contextlib.suppress(Exception):
            bits.append(f"{len(members)} members")
    flags = []
    if getattr(role, "hoist", False):
        flags.append("hoist")
    if getattr(role, "mentionable", False):
        flags.append("mentionable")
    if getattr(role, "managed", False):
        flags.append("managed")
    if flags:
        bits.append(" ".join(flags))
    granted = _role_elevated_perms(role)
    if granted:
        bits.append("grants " + ", ".join(granted))
    return " | ".join(bits)


def _format_channel_line(channel, *, include_topic: bool = True) -> str:
    kind = _channel_kind(channel)
    name = getattr(channel, "name", None) or str(getattr(channel, "id", "unknown"))
    prefix = "#" if kind not in {"voice", "stage", "category"} else ""
    if kind == "category":
        prefix = ""
    bits = [f"{prefix}{name} ({getattr(channel, 'id', '?')}) {kind}"]
    topic = str(getattr(channel, "topic", None) or "").replace("\n", " ").strip()
    if include_topic and topic:
        bits.append("topic=" + topic[:80] + ("…" if len(topic) > 80 else ""))
    if getattr(channel, "nsfw", False):
        bits.append("nsfw")
    slow = getattr(channel, "slowmode_delay", None)
    if isinstance(slow, int) and slow > 0:
        bits.append(f"slowmode={slow}s")
    if kind in {"voice", "stage"}:
        present = list(getattr(channel, "members", None) or [])
        limit = getattr(channel, "user_limit", 0) or 0
        bits.append(f"users={len(present)}" + (f"/{limit}" if limit else ""))
        if present:
            names = [
                getattr(member, "display_name", None)
                or getattr(member, "name", None)
                or str(getattr(member, "id", "?"))
                for member in present[:6]
            ]
            extra = f" +{len(present) - 6}" if len(present) > 6 else ""
            bits.append("in=" + ", ".join(names) + extra)
        bitrate = getattr(channel, "bitrate", None)
        if bitrate:
            bits.append(f"{int(bitrate) // 1000}kbps")
    return " | ".join(bits)


def _format_member_line(member, *, requester=None) -> str:
    uid = getattr(member, "id", "?")
    username = getattr(member, "name", None) or str(uid)
    display = getattr(member, "display_name", None) or username
    bits = [f"{display} ({uid}) @{username}"]
    nick = getattr(member, "nick", None)
    if nick and str(nick) != str(display):
        bits.append(f"nick={nick}")
    if getattr(member, "bot", False):
        bits.append("bot")
    if getattr(member, "pending", False):
        bits.append("pending")
    roles = [
        getattr(r, "name", "role")
        for r in (getattr(member, "roles", None) or [])
        if getattr(r, "name", "") not in {"", "@everyone"}
    ]
    if roles:
        shown = roles[:24]
        extra = f" +{len(roles) - 24}" if len(roles) > 24 else ""
        bits.append("roles=" + ", ".join(shown) + extra)
    caps, _reason = _member_caps(member)
    if "administrator" in caps:
        bits.append("perms=administrator")
    elif caps:
        shown_caps = sorted(caps)
        extra = ""
        if len(shown_caps) > 10:
            extra = f" +{len(shown_caps) - 10}"
            shown_caps = shown_caps[:10]
        bits.append("perms=" + ", ".join(shown_caps) + extra)
    status = getattr(member, "status", None)
    status_name = str(getattr(status, "name", status) or "").lower()
    if status_name and status_name not in {"none", "offline"}:
        bits.append(f"status={status_name}")
    elif status_name == "offline":
        bits.append("status=offline")
    joined = _dt_day(getattr(member, "joined_at", None))
    if joined:
        bits.append(f"joined={joined}")
    timeout = getattr(member, "timed_out_until", None) or getattr(
        member, "communication_disabled_until", None
    )
    if timeout:
        bits.append("timed_out_until=" + _dt_day(timeout))
    voice = getattr(getattr(member, "voice", None), "channel", None)
    if voice is not None and (requester is None or _visible_to(voice, requester)):
        bits.append("voice=" + _channel_label(voice))
    return " | ".join(bits)


def _guild_channels(guild) -> list:
    seen: dict[int, object] = {}
    buckets = [
        getattr(guild, "channels", None),
        getattr(guild, "categories", None),
        getattr(guild, "text_channels", None),
        getattr(guild, "voice_channels", None),
        getattr(guild, "stage_channels", None),
        getattr(guild, "forums", None),
        getattr(guild, "forum_channels", None),
        getattr(guild, "threads", None),
    ]
    for bucket in buckets:
        for channel in bucket or []:
            cid = getattr(channel, "id", None)
            if cid is None:
                continue
            seen[int(cid)] = channel
    return list(seen.values())


def _channel_category_id(channel):
    cid = getattr(channel, "category_id", None)
    if cid is not None:
        return cid
    parent = getattr(channel, "category", None)
    return getattr(parent, "id", None)


def _render_channel_map(
    guild,
    *,
    kind: str | None = None,
    query: str | None = None,
    category_id: str | None = None,
    limit: int = 80,
    include_topic: bool = True,
    requester=None,
) -> str:
    wanted_kind = str(kind or "all").strip().lower()
    if wanted_kind in {"", "all", "*"}:
        wanted_kind = "all"
    cat_filter = _parse_snowflake(category_id)
    channels = _guild_channels(guild)
    if requester is not None:
        channels = [ch for ch in channels if _visible_to(ch, requester)]
    categories = [ch for ch in channels if _channel_kind(ch) == "category"]
    categories.sort(key=lambda ch: int(getattr(ch, "position", 0) or 0))
    children: dict[object, list] = {}
    uncategorized: list = []
    for channel in channels:
        ch_kind = _channel_kind(channel)
        if ch_kind == "category":
            continue
        if wanted_kind != "all" and ch_kind != wanted_kind:
            continue
        if not _query_hit(
            query, getattr(channel, "name", ""), getattr(channel, "topic", "")
        ):
            continue
        parent = _channel_category_id(channel)
        if requester is not None and parent not in {getattr(cat, "id", None) for cat in categories}:
            parent = None
        if cat_filter is not None and parent != cat_filter:
            continue
        if parent is None:
            uncategorized.append(channel)
        else:
            children.setdefault(parent, []).append(channel)
    for group in children.values():
        group.sort(key=lambda ch: int(getattr(ch, "position", 0) or 0))
    uncategorized.sort(key=lambda ch: int(getattr(ch, "position", 0) or 0))

    lines: list[str] = []
    shown = 0
    total_match = sum(len(v) for v in children.values()) + len(uncategorized)
    if wanted_kind in {"all", "category"}:
        for cat in categories:
            if cat_filter is not None and getattr(cat, "id", None) != cat_filter:
                continue
            if not _query_hit(query, getattr(cat, "name", "")) and not children.get(
                getattr(cat, "id", None)
            ):
                continue
            if shown >= limit:
                break
            lines.append(_format_channel_line(cat, include_topic=False))
            shown += 1
            for child in children.get(getattr(cat, "id", None), []):
                if shown >= limit:
                    break
                lines.append("  " + _format_channel_line(child, include_topic=include_topic))
                shown += 1
    else:
        for cat in categories:
            kids = children.get(getattr(cat, "id", None), [])
            if not kids:
                continue
            lines.append(_format_channel_line(cat, include_topic=False))
            for child in kids:
                if shown >= limit:
                    break
                lines.append("  " + _format_channel_line(child, include_topic=include_topic))
                shown += 1
            if shown >= limit:
                break
    leftover = uncategorized
    if leftover and shown < limit and cat_filter is None:
        if wanted_kind in {"all", "category"} or leftover:
            lines.append("uncategorized")
        for child in leftover:
            if shown >= limit:
                break
            lines.append("  " + _format_channel_line(child, include_topic=include_topic))
            shown += 1
    if not lines:
        return f"No channels matched in {getattr(guild, 'name', 'this server')}."
    header = (
        f"Channels in {getattr(guild, 'name', 'server')} "
        f"({getattr(guild, 'id', '?')}): showing {shown}"
        + (f" of {total_match}" if total_match > shown else "")
    )
    if total_match > shown:
        header += ". Narrow with query= or kind=."
    return header + "\n" + "\n".join(lines)


def _render_role_list(guild, *, query: str | None = None, limit: int = 50) -> str:
    roles = sorted(
        getattr(guild, "roles", []) or [],
        key=lambda r: int(getattr(r, "position", 0) or 0),
        reverse=True,
    )
    matched = [
        role
        for role in roles
        if _query_hit(query, getattr(role, "name", ""), getattr(role, "id", ""))
    ]
    lines = [_format_role_line(role) for role in matched[:limit]]
    header = (
        f"Roles in {getattr(guild, 'name', 'server')} "
        f"({getattr(guild, 'id', '?')}): {len(matched)}/{len(roles)}"
    )
    if len(matched) > limit:
        header += f", showing {limit}. Narrow with query=."
    return header + "\n" + "\n".join(lines or ["none"])


def _member_status_name(member) -> str:
    status = getattr(member, "status", None)
    return str(getattr(status, "name", status) or "").lower()


def _render_member_list(
    guild,
    *,
    query: str | None = None,
    role_spec: str | None = None,
    status: str | None = None,
    limit: int = 40,
    requester=None,
) -> str:
    members = list(getattr(guild, "members", []) or [])
    approx = getattr(guild, "member_count", None) or len(members)
    role = None
    if role_spec:
        role, error = _find_role(guild, role_spec)
        if error:
            return error
    wanted_status = str(status or "").strip().lower()
    if wanted_status in {"", "all", "*"}:
        wanted_status = ""
    matched = []
    for member in members:
        if role is not None:
            their_roles = getattr(member, "roles", None) or []
            role_id = getattr(role, "id", None)
            if all(getattr(r, "id", None) != role_id for r in their_roles):
                continue
        if wanted_status:
            if _member_status_name(member) != wanted_status:
                continue
        if not _query_hit(
            query,
            getattr(member, "name", ""),
            getattr(member, "display_name", ""),
            getattr(member, "global_name", ""),
            getattr(member, "nick", ""),
            getattr(member, "id", ""),
        ):
            continue
        matched.append(member)

    def _sort_key(member):
        st = _member_status_name(member)
        rank = {"online": 0, "idle": 1, "dnd": 2, "offline": 3}.get(st, 4)
        name = (
            getattr(member, "display_name", None) or getattr(member, "name", "") or ""
        ).lower()
        return (rank, name)

    matched.sort(key=_sort_key)
    lines = [_format_member_line(m, requester=requester) for m in matched[:limit]]
    header = (
        f"Members in {getattr(guild, 'name', 'server')} "
        f"({getattr(guild, 'id', '?')}): showing {min(len(matched), limit)} of "
        f"{len(matched)} matched, cache {len(members)}/~{approx}"
    )
    if len(members) < int(approx or 0) * 0.6:
        header += " (cache is partial — search by id or query)"
    if len(matched) > limit:
        header += ". Narrow with query= or role=."
    return header + "\n" + "\n".join(lines or ["none"])


def _guild_server_line(guild) -> str:
    name = getattr(guild, "name", "server")
    gid = getattr(guild, "id", "?")
    members = list(getattr(guild, "members", []) or [])
    approx = getattr(guild, "member_count", None) or len(members)
    me = _guild_me(guild)
    nick = ""
    if me is not None:
        nick = getattr(me, "nick", None) or getattr(me, "display_name", "") or ""
    channels = _guild_channels(guild)
    n_text = sum(1 for ch in channels if _channel_kind(ch) == "text")
    n_voice = sum(1 for ch in channels if _channel_kind(ch) in {"voice", "stage"})
    n_cat = sum(1 for ch in channels if _channel_kind(ch) == "category")
    owner = getattr(guild, "owner_id", None) or getattr(
        getattr(guild, "owner", None), "id", None
    )
    bits = [f"{name} (ID: {gid})", f"members~{approx}"]
    if owner:
        bits.append(f"owner={owner}")
    if nick:
        bits.append(f"my_nick={nick}")
    bits.append(f"channels={n_text}t/{n_voice}v/{n_cat}c")
    return " | ".join(bits)


def _guild_room_context(
    guild,
    channel=None,
    recent_users=None,
    *,
    max_chars: int = 2200,
    requester=None,
) -> str:
    """Compact server map for the per-turn prompt. Empty outside a guild."""
    if guild is None:
        return ""
    parts: list[str] = []
    if channel is not None:
        cat = getattr(channel, "category", None)
        cat_bit = ""
        if cat is not None:
            cat_bit = (
                f" | category={getattr(cat, 'name', 'category')} "
                f"({getattr(cat, 'id', '?')})"
            )
        parts.append("This channel: " + _format_channel_line(channel) + cat_bit)
    channels = _guild_channels(guild)
    n_text = sum(1 for ch in channels if _channel_kind(ch) == "text")
    n_voice = sum(1 for ch in channels if _channel_kind(ch) in {"voice", "stage"})
    n_cat = sum(1 for ch in channels if _channel_kind(ch) == "category")
    n_forum = sum(1 for ch in channels if _channel_kind(ch) == "forum")
    parts.append(
        f"Server map {getattr(guild, 'name', 'server')} ({getattr(guild, 'id', '?')}): "
        f"{n_cat} categories, {n_text} text, {n_voice} voice"
        + (f", {n_forum} forum" if n_forum else "")
        + f", {len(getattr(guild, 'roles', []) or [])} roles, "
        f"~{getattr(guild, 'member_count', None) or len(getattr(guild, 'members', []) or [])} members. "
        "Use list_channels / list_roles / list_members for the full ids."
    )
    if channels:
        parts.append(
            _render_channel_map(
                guild, limit=24, include_topic=False, requester=requester
            )
        )
    roles = list(getattr(guild, "roles", []) or [])
    if roles:
        parts.append(_render_role_list(guild, limit=16))
    people: list[str] = []
    seen: set[str] = set()
    getter = getattr(guild, "get_member", None)
    for uid, name in list((recent_users or {}).items())[:12]:
        uid_s = str(uid)
        if uid_s in seen:
            continue
        seen.add(uid_s)
        member = None
        if callable(getter):
            with contextlib.suppress(Exception):
                member = getter(int(uid) if str(uid).isdigit() else uid)
        if member is not None:
            people.append(_format_member_line(member, requester=requester))
        else:
            people.append(f"{name} ({uid})")
    if _channel_kind(channel) in {"voice", "stage"}:
        for member in list(getattr(channel, "members", None) or [])[:8]:
            uid_s = str(getattr(member, "id", ""))
            if uid_s and uid_s not in seen:
                seen.add(uid_s)
                people.append(_format_member_line(member, requester=requester))
    if people:
        parts.append("People in this room:\n" + "\n".join(people[:12]))
    text = "\n".join(p for p in parts if p)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 24].rstrip() + "\n… truncated; use list_* tools"


async def _get_guild_channel(bot, channel_id, *, expected_guild_id=None):
    cid = _parse_snowflake(channel_id)
    if cid is None:
        return None, f"Error: invalid channel_id: {channel_id}"
    channel = bot.get_channel(cid)
    if channel is None:
        try:
            channel = await bot.fetch_channel(cid)
        except Exception as exc:
            return None, f"Error finding channel: {exc}"
    if not getattr(channel, "guild", None):
        return None, "Error: channel is not in a server"
    if expected_guild_id is not None and str(
        getattr(getattr(channel, "guild", None), "id", "") or ""
    ) != str(expected_guild_id):
        return None, "Error: channel is outside this server"
    return channel, ""


def _parse_overwrite_pairs(raw) -> dict:
    parsed: dict = {}
    for part in str(raw or "").split(","):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        name = key.strip().lower().replace(" ", "_")
        flag = value.strip().lower()
        if not name:
            continue
        if flag in {"true", "allow", "yes", "1", "on"}:
            parsed[name] = True
        elif flag in {"false", "deny", "no", "0", "off"}:
            parsed[name] = False
        elif flag in {"none", "inherit", "reset", "clear"}:
            parsed[name] = None
    return parsed


# ── Permanent public image persistence ──────────────────────────────
# Discord CDN attachment URLs carry an `ex=` signature that expires ~24h
# after upload. Any site that embeds one silently loses its image within a
# day. Generated images are therefore written under the public site
# dir (_images/) where the host serves them at a stable, never-expiring
# URL that curl/wget/<img>/websites can use directly.


def _public_image_target(bot) -> tuple[str, str]:
    """Return (local_dir, public_base_url) for permanently served images.

    Files land in <MAXWELL_SITE_DIR>/_images/ and are served at
    <MAXWELL_PUBLIC_BASE_URL>/bot/_images/<file> — the same origin that
    serves create_site pages, so nothing expires and no external CDN is
    involved.
    """
    cfg = getattr(bot, "config", None)
    site_dir = str(getattr(cfg, "MAXWELL_SITE_DIR", "public/bot") or "public/bot")
    pub = str(
        getattr(cfg, "MAXWELL_PUBLIC_BASE_URL", "") or ""
    ).strip().rstrip("/")
    return os.path.join(site_dir, "_images"), f"{pub}/bot/_images" if pub else ""


def _persist_public_image(
    bot, image_bytes: bytes, ext: str = ".png", prefix: str = "img"
) -> tuple[str | None, str | None]:
    """Best-effort write of image bytes to the public _images dir.

    Returns (local_path, public_url) or (None, None) on failure. Callers
    must keep working without a permanent link if the save fails.
    """
    try:
        img_dir, pub_base = _public_image_target(bot)
        os.makedirs(img_dir, exist_ok=True)
        name = f"{prefix}-{int(datetime.now(timezone.utc).timestamp())}-{random.randint(100000, 999999)}{ext}"
        path = os.path.join(img_dir, name)
        with open(path, "wb") as f:
            f.write(image_bytes)
        logger.info("Persisted public image (%s bytes)", len(image_bytes))
        return path, f"{pub_base}/{name}" if pub_base else None
    except Exception as e:
        logger.warning(f"Failed to persist public image: {e}")
        return None, None


def _public_files_target(bot) -> tuple[str, str]:
    """Return (local_dir, public_base_url) for hosted files.

    Files land in <MAXWELL_SITE_DIR>/_files/<slug>/ and are served at
    <MAXWELL_PUBLIC_BASE_URL>/bot/_files/<slug>/... — same origin as
    create_site pages, so Discord can embed/unfurl the URL.
    """
    cfg = getattr(bot, "config", None)
    site_dir = str(getattr(cfg, "MAXWELL_SITE_DIR", "public/bot") or "public/bot")
    pub = str(
        getattr(cfg, "MAXWELL_PUBLIC_BASE_URL", "") or ""
    ).strip().rstrip("/")
    return os.path.join(site_dir, "_files"), f"{pub}/bot/_files" if pub else ""


_HOST_MIME_EXT = {
    "text/html": ".html",
    "text/css": ".css",
    "text/javascript": ".js",
    "application/javascript": ".js",
    "application/json": ".json",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/ogg": ".ogg",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "font/woff2": ".woff2",
    "font/woff": ".woff",
}


def _blob_looks_like_html(blob: bytes, content_type: str = "", url: str = "") -> bool:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime.startswith("text/html") or mime == "application/xhtml+xml":
        return True
    path = unquote(urlparse(url or "").path or "").lower()
    if path.endswith((".html", ".htm", ".xhtml")):
        return True
    head = (blob or b"")[:256].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html"))


def _title_from_html(body: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", body or "", re.I | re.S)
    if not match:
        return ""
    return re.sub(r"\s+", " ", html.unescape(match.group(1))).strip()[:80]


def _filename_from_url(url: str, content_type: str = "", default: str = "file") -> str:
    path = unquote(urlparse(url or "").path or "")
    name = Path(path).name if path else ""
    name = _safe_attachment_filename(name, default=default)
    if name and "." in name and name not in {default, "file"}:
        return name
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    ext = _HOST_MIME_EXT.get(mime, "")
    if ext and not name.endswith(ext):
        stem = name if name not in {"", ".", "..", default, "file"} else default
        if "." in stem:
            stem = Path(stem).stem
        return _safe_attachment_filename(stem + ext, default=default + ext)
    return name or default


_MEDIA_ATTACHMENT_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".webm", ".weba", ".mp3",
}


def _sniff_media_extension(blob: bytes) -> str:
    """Extension Discord will render, from the file bytes rather than the URL."""
    data = bytes(blob or b"")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return ".mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    if data.startswith(b"ID3") or data[:2] == b"\xff\xfb":
        return ".mp3"
    return ""


_MESSAGE_METHODS = (
    "reply",
    "add_reaction",
    "remove_reaction",
    "clear_reactions",
    "delete",
    "edit",
    "pin",
    "unpin",
    "publish",
)


def preserve_message_delivery(snapshot, *donors):
    """Keep Discord delivery methods on a raw MESSAGE_UPDATE snapshot.

    Link unfurls (a YouTube preview in a DM is the usual case) arrive as a
    partial payload. The fallback object is a SimpleNamespace of the new
    embeds and has no reply(). Tools and the final answer still have to post
    into that chat, so copy reply/react/send off the live message when the
    snapshot does not already have them.
    """
    if snapshot is None:
        return snapshot
    for donor in donors:
        if donor is None or donor is snapshot:
            continue
        for name in _MESSAGE_METHODS:
            if callable(getattr(snapshot, name, None)):
                continue
            method = getattr(donor, name, None)
            if callable(method):
                setattr(snapshot, name, method)
        snap_channel = getattr(snapshot, "channel", None)
        donor_channel = getattr(donor, "channel", None)
        if not callable(getattr(snap_channel, "send", None)) and callable(
            getattr(donor_channel, "send", None)
        ):
            snapshot.channel = donor_channel
        if getattr(snapshot, "guild", None) is None and getattr(donor, "guild", None) is not None:
            snapshot.guild = donor.guild
    return snapshot


def _attachment_reference_gone(exc: BaseException) -> bool:
    """True when a reply failed because its parent message is gone."""
    if isinstance(exc, discord.NotFound):
        return True
    code = getattr(exc, "code", None)
    if code == 10008:
        return True
    if code == 50035 and "message_reference" in str(exc).lower():
        return True
    return False


async def deliver_attachment(message, file, *, label: str = "file"):
    """Post a file into the chat this tool call came from.

    Reply when the message can. A raw-update snapshot, an autonomous task
    message, and a deleted parent all fall back to channel.send(). A
    permission error stays an error so a denied reply is not posted again.
    """
    channel = getattr(message, "channel", None)

    async def _send_plain(*, reset: bool = False):
        send = getattr(channel, "send", None)
        if not callable(send):
            return None, "Error: cannot send files in this chat"
        try:
            if reset:
                # HTTP upload construction consumes fp even when Discord rejects
                # the reply. Reset to File's recorded start, not necessarily 0.
                file.reset()
            return await send(file=file), None
        except discord.Forbidden:
            return None, "Error: no permission to send files here"
        except discord.HTTPException as exc:
            return None, f"Error sending {label}: {exc}"
        except AttributeError:
            return None, "Error: cannot send files in this chat"
        except Exception as exc:
            return None, f"Error sending {label}: {exc}"

    reply = getattr(message, "reply", None)
    if not callable(reply):
        return await _send_plain()
    try:
        return await reply(file=file), None
    except discord.Forbidden:
        return None, "Error: no permission to send files here"
    except (discord.NotFound, discord.HTTPException) as exc:
        if _attachment_reference_gone(exc):
            return await _send_plain(reset=True)
        return None, f"Error sending {label}: {exc}"
    except AttributeError:
        return await _send_plain(reset=True)
    except Exception as exc:
        return None, f"Error sending {label}: {exc}"


def media_attachment_filename(
    url: str,
    content_type: str = "",
    blob: bytes = b"",
    default: str = "media",
) -> str:
    """Filename for a Discord upload.

    The path is the only name source. Query strings often contain other URLs
    (``data=https://z3ki.dev``), and treating that as the filename turned PNG
    bytes into ``z3ki.bin``, which Discord will not render.
    """
    path = unquote(urlparse(url or "").path or "")
    raw_name = Path(path).name if path else ""
    name = (
        _safe_attachment_filename(raw_name, default=default) if raw_name else default
    )
    current = os.path.splitext(name)[1].lower()
    if current in _MEDIA_ATTACHMENT_EXTS:
        return name
    stem = os.path.splitext(name)[0] if current else name
    if stem in {"", ".", ".."}:
        stem = default
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    chosen = (
        _sniff_media_extension(blob)
        or _HOST_MIME_EXT.get(mime, "")
        or ""
    )
    if chosen not in _MEDIA_ATTACHMENT_EXTS:
        chosen = ".bin"
    return _safe_attachment_filename(stem + chosen, default=default + chosen)


def _host_file_slug(raw: Any, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9-]", "-", str(raw or "").lower().strip())[:30].strip("-")
    if not slug or len(slug) < 2:
        slug = fallback
    if slug in {"images", "files"} or slug.startswith("-"):
        slug = (f"f-{slug.lstrip('-')}" if slug else fallback)[:30]
    return slug or fallback


# class ImageGeneratorTool(Tool):  — moved to a plugin


def _sniff_image_mime(raw: bytes) -> str:
    """Best-effort image MIME from magic bytes, defaulting to PNG."""
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"GIF8"):
        return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


# Some image hosts reject a default aiohttp User-Agent with a 403.
_IMAGE_FETCH_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36"
)


# class HDImageGeneratorTool(Tool):  — moved to a plugin


# class ReactTool(Tool):  — moved to a plugin


# class EditMessageTool(Tool):  — moved to a plugin


# class DeleteMessageTool(Tool):  — moved to a plugin


# class ChangePresenceTool(Tool):  — moved to a plugin


# class SetActivityTool(Tool):  — moved to a plugin


# class SleepTool(Tool):  — moved to a plugin


# class ClearSleepTool(Tool):  — moved to a plugin


# class WaitTool(Tool):  — moved to a plugin


# class CreatePollTool(Tool):  — moved to a plugin


# class CreateInviteTool(Tool):  — moved to a plugin


def _find_guild(guilds: list, target: str) -> tuple[Any, str]:
    """Find one guild by ID, exact name, then unique partial name.

    Returns (guild, "") on a hit and (None, error_text) otherwise.
    """
    target = (target or "").strip()
    if not guilds:
        return None, "Error: not in any servers"
    if not target:
        return None, "Error: no server given"
    if target.isdigit():
        guild = next((g for g in guilds if str(g.id) == target), None)
        if guild is not None:
            return guild, ""
    lowered = target.lower()
    guild = next((g for g in guilds if (g.name or "").lower() == lowered), None)
    if guild is not None:
        return guild, ""
    matches = [g for g in guilds if lowered in (g.name or "").lower()]
    if len(matches) == 1:
        return matches[0], ""
    if len(matches) > 1:
        return None, (
            f"Error: '{target}' matches {len(matches)} servers "
            + ", ".join(f"{g.name} ({g.id})" for g in matches[:8])
            + " — use the numeric ID to disambiguate."
        )
    return None, (
        f"Error: not in any server named/matching '{target}'. "
        "Use list_servers to see current servers."
    )


# class LeaveServerTool(Tool):  — moved to a plugin


# class LookupUserTool(Tool):  — moved to a plugin


# class SearchMessagesTool(Tool):  — moved to a plugin


# class SetNicknameTool(Tool):  — moved to a plugin


# class ForwardMessageTool(Tool):  — moved to a plugin


# class TypingTool(Tool):  — moved to a plugin


# class ListServersTool(Tool):  — moved to a plugin


# class ListAdminServersTool(Tool):  — moved to a plugin


# class ListChannelsTool(Tool):  — moved to a plugin


# class ListRolesTool(Tool):  — moved to a plugin


# class ListMembersTool(Tool):  — moved to a plugin


# class CreateCategoryTool(Tool):  — moved to a plugin


# class CreateChannelTool(Tool):  — moved to a plugin


# class EditChannelTool(Tool):  — moved to a plugin


# class DeleteChannelTool(Tool):  — moved to a plugin


# class EditCategoryTool(Tool):  — moved to a plugin


# class MoveChannelTool(Tool):  — moved to a plugin


# class CloneChannelTool(Tool):  — moved to a plugin


# class SyncChannelTool(Tool):  — moved to a plugin


# class LockdownTool(Tool):  — moved to a plugin


# class ListPermissionsTool(Tool):  — moved to a plugin


# class ManageInvitesTool(Tool):  — moved to a plugin


# class SoftbanMemberTool(Tool):  — moved to a plugin


# class ListTimeoutsTool(Tool):  — moved to a plugin


def _role_blocked(me, role) -> str:
    if int(getattr(role, "position", 0) or 0) >= _member_top_position(me):
        return (
            f"Error: role {getattr(role, 'name', role)} is equal/higher than "
            "my top role (hierarchy)"
        )
    return ""


def _role_is_everyone(role, guild) -> bool:
    if role is None:
        return False
    checker = getattr(role, "is_default", None)
    if callable(checker):
        with contextlib.suppress(Exception):
            if bool(checker()):
                return True
    rid = getattr(role, "id", None)
    gid = getattr(guild, "id", None) if guild is not None else None
    return rid is not None and gid is not None and rid == gid


def _same_role(left, right) -> bool:
    if left is None or right is None:
        return False
    if left is right:
        return True
    lid, rid = getattr(left, "id", None), getattr(right, "id", None)
    return lid is not None and lid == rid


def _role_ref(role) -> str:
    name = getattr(role, "name", None) or "role"
    return f"{name} ({getattr(role, 'id', '?')})"


def _parse_role_placement(position=None, above=None, below=None):
    """Return (kind, value, error). kind is position|above|below or None."""
    pos_text = None if position is None else str(position).strip()
    if pos_text == "":
        pos_text = None
    above_text = str(above or "").strip() or None
    below_text = str(below or "").strip() or None
    specified = [
        name
        for name, present in (
            ("position", pos_text is not None),
            ("above", above_text is not None),
            ("below", below_text is not None),
        )
        if present
    ]
    if len(specified) > 1:
        return None, None, "Error: use only one of position, above, or below"
    if not specified:
        return None, None, ""
    if pos_text is not None:
        if isinstance(position, bool) or not re.fullmatch(r"-?\d+", pos_text):
            return None, None, "Error: position must be a whole number"
        return "position", int(pos_text), ""
    if above_text is not None:
        return "above", above_text, ""
    return "below", below_text, ""


def _plan_role_move(
    guild,
    me,
    moving,
    *,
    position=None,
    above=None,
    below=None,
    actor=None,
):
    """Compute the new position of ``moving`` below the bot's top role.

    Returns (changes, summary, error). ``changes`` is ``[]`` on error or
    no-op, otherwise a single ``(moving, new_position)`` entry. Discord
    shifts the other roles itself; sending them too would include managed
    and Server Booster roles, which Discord refuses to reposition (403).
    Positions are ranks with @everyone at 0, so ``new_position`` is the
    moved role's 1-based slot in the movable band. Higher position = higher
    in Server Settings > Roles.
    """
    kind, value, err = _parse_role_placement(position, above, below)
    if err:
        return [], "", err
    if kind is None:
        return [], "", (
            "Error: provide position, above, or below to reorder a role"
        )
    if _role_is_everyone(moving, guild):
        return [], "", "Error: the @everyone role cannot be moved"
    bot_ceiling = _member_top_position(me)
    ceiling = bot_ceiling
    # The asker's own top role is a second ceiling. Otherwise someone with
    # manage_roles can drag a lower role above themselves when the bot sits higher.
    if actor is not None and not _is_guild_owner(guild, actor):
        ceiling = min(ceiling, _member_top_position(actor))
    whose = "your" if ceiling < bot_ceiling else "my"
    moving_pos = int(getattr(moving, "position", 0) or 0)
    if moving_pos >= ceiling:
        if whose == "your":
            return [], "", (
                f"Error: role {getattr(moving, 'name', moving)} is equal or higher "
                "than your top role (hierarchy)"
            )
        blocked = _role_blocked(me, moving)
        return [], "", blocked or (
            "Error: role is equal/higher than my top role (hierarchy)"
        )
    ordered = sorted(
        getattr(guild, "roles", None) or [],
        key=lambda role: (
            int(getattr(role, "position", 0) or 0),
            int(getattr(role, "id", 0) or 0),
        ),
    )
    movable = [
        role
        for role in ordered
        if not _role_is_everyone(role, guild)
        and int(getattr(role, "position", 0) or 0) < ceiling
    ]
    if not any(_same_role(role, moving) for role in movable):
        return [], "", (
            f"Error: {_role_ref(moving)} is outside the range I can reorder "
            "(must sit below my top role)"
        )
    rest = [role for role in movable if not _same_role(role, moving)]
    insert_at = 0
    relation = ""
    if kind == "position":
        pos = int(value)
        if pos < 1:
            return [], "", (
                "Error: position must be at least 1 (@everyone is always 0)"
            )
        if pos >= ceiling:
            return [], "", (
                f"Error: position {pos} is equal/higher than {whose} top role "
                f"(pos {ceiling}); I can only move roles to 1-{max(1, ceiling - 1)}"
            )
        max_pos = len(rest) + 1
        if pos > max_pos:
            return [], "", (
                f"Error: position {pos} is above the highest I can assign "
                f"({max_pos})"
            )
        insert_at = pos - 1
        relation = f"to position {pos}"
    else:
        target, find_err = _find_role(guild, value)
        if find_err:
            return [], "", find_err
        if _same_role(target, moving):
            return [], "", (
                "Error: a role cannot be placed above or below itself"
            )
        target_pos = int(getattr(target, "position", 0) or 0)
        if kind == "above":
            if _role_is_everyone(target, guild):
                insert_at = 0
                relation = "immediately above @everyone"
            elif target_pos >= ceiling:
                return [], "", (
                    f"Error: {_role_ref(target)} is equal/higher than {whose} top "
                    "role; I cannot place a role above it"
                )
            else:
                idx = next(
                    (
                        i
                        for i, item in enumerate(rest)
                        if _same_role(item, target)
                    ),
                    None,
                )
                if idx is None:
                    return [], "", (
                        f"Error: {_role_ref(target)} is not in the range I "
                        "can reorder around"
                    )
                insert_at = idx + 1
                relation = f"immediately above {_role_ref(target)}"
        elif _role_is_everyone(target, guild):
            return [], "", "Error: nothing can sit below @everyone"
        elif target_pos >= ceiling:
            if target_pos == ceiling:
                insert_at = len(rest)
                relation = f"immediately below {_role_ref(target)}"
            else:
                return [], "", (
                    f"Error: {_role_ref(target)} is above {whose} top role; "
                    "I cannot place a role immediately below it"
                )
        else:
            idx = next(
                (
                    i
                    for i, item in enumerate(rest)
                    if _same_role(item, target)
                ),
                None,
            )
            if idx is None:
                return [], "", (
                    f"Error: {_role_ref(target)} is not in the range I "
                    "can reorder around"
                )
            insert_at = idx
            relation = f"immediately below {_role_ref(target)}"
    new_pos = insert_at + 1
    current_pos = next(
        i for i, item in enumerate(movable, start=1) if _same_role(item, moving)
    )
    guild_name = getattr(guild, "name", None) or "this server"
    if current_pos == new_pos:
        summary = (
            f"{_role_ref(moving)} is already {relation} in {guild_name}"
        )
        return [], summary, ""
    summary = (
        f"Moved {_role_ref(moving)} {relation} in {guild_name} "
        f"(now pos {new_pos}; higher number is higher in "
        "Server Settings > Roles)"
    )
    return [(moving, new_pos)], summary, ""


async def _move_role_hierarchy(
    guild,
    me,
    role,
    *,
    position=None,
    above=None,
    below=None,
    reason: str = "",
    actor=None,
) -> str:
    changes, summary, err = _plan_role_move(
        guild,
        me,
        role,
        position=position,
        above=above,
        below=below,
        actor=actor,
    )
    if err:
        return err
    if not changes:
        return summary
    mover = getattr(guild, "edit_role_positions", None)
    if not callable(mover):
        return "Error: this Discord library cannot reorder role positions"
    # Only the moved role: Discord shifts the rest, and a full-band payload
    # that includes managed/booster roles is rejected with 403 (50013).
    moved, new_pos = changes[0]
    payload = {discord.Object(id=int(moved.id)): int(new_pos)}
    try:
        await mover(payload, reason=reason)
    except discord.Forbidden:
        return (
            f"Error: Discord denied reordering {_role_ref(role)} "
            "(manage_roles or hierarchy)"
        )
    except Exception as e:
        return f"Error reordering role: {e}"
    return summary


# class KickMemberTool(Tool):  — moved to a plugin


# class BanMemberTool(Tool):  — moved to a plugin


# class UnbanMemberTool(Tool):  — moved to a plugin


# class ListBansTool(Tool):  — moved to a plugin


# class TimeoutMemberTool(Tool):  — moved to a plugin


# class ManageRoleTool(Tool):  — moved to a plugin


# class PurgeMessagesTool(Tool):  — moved to a plugin


# class PinMessageTool(Tool):  — moved to a plugin


# class SetMemberNicknameTool(Tool):  — moved to a plugin


# class VoiceModTool(Tool):  — moved to a plugin


# class LockChannelTool(Tool):  — moved to a plugin


# class SetChannelPermissionsTool(Tool):  — moved to a plugin


# class EditServerTool(Tool):  — moved to a plugin


# class AuditLogTool(Tool):  — moved to a plugin


# class ManageEmojiTool(Tool):  — moved to a plugin


# class ChangeAvatarTool(Tool):  — moved to a plugin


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
        from knowledge_graph import graph_from_bot, refresh_site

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


# class CreateSiteTool(Tool):  — moved to a plugin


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


# class EditSiteTool(_SiteOwnedTool):  — moved to a plugin


# class SiteServerTool(_SiteOwnedTool):  — moved to a plugin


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


# class DeleteSiteTool(_SiteOwnedTool):  — moved to a plugin


# class ListSitesTool(Tool):  — moved to a plugin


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
    from web_search import SearchService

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


# class WebSearchTool(Tool):  — moved to a plugin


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


# class SendMessageTool(Tool):  — moved to a plugin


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


# class NoResponseTool(Tool):  — moved to a plugin


# class MoreToolsTool(Tool):  — moved to a plugin


# class SendFileTool(Tool):  — moved to a plugin


# class HostFileTool(Tool):  — moved to a plugin


async def _run_docker_cmd(
    *args: str, timeout: int = 30, output_limit: int | None = None
):
    """Run one `docker` command. Returns ``((stdout, stderr), returncode)``."""
    proc = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        if output_limit is None:
            output = proc.communicate()
        else:
            limit = max(0, int(output_limit))

            async def _read_limited(stream):
                data = bytearray()
                while True:
                    chunk = await stream.read(4096)
                    if not chunk:
                        break
                    if len(data) < limit:
                        data.extend(chunk[: limit - len(data)])
                return bytes(data)

            output = asyncio.gather(
                _read_limited(proc.stdout),
                _read_limited(proc.stderr),
                proc.wait(),
            )
            result = await asyncio.wait_for(output, timeout=timeout)
            return (result[0], result[1]), result[2]
        return await asyncio.wait_for(output, timeout=timeout), proc.returncode
    except (asyncio.TimeoutError, asyncio.CancelledError):
        # 2026-07-21: also catch CancelledError. If the parent
        # task is cancelled (channel lock timeout, bot shutdown,
        # ,cancel command), proc.communicate() raises CancelledError
        # and the old `except TimeoutError` did not match — the
        # subprocess was left running, eventually filling the
        # stdout/stderr pipes and wedging the container.
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.communicate()
            await proc.wait()
        raise


# Image used by the shell sandbox. Built from docker/Dockerfile on first use.
SANDBOX_IMAGE_NAME = "maxwell-shell"
SANDBOX_DOCKERFILE_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "docker")
)


async def _ensure_sandbox_image(image: str = SANDBOX_IMAGE_NAME) -> None:
    """Build the sandbox image if it is not present. Idempotent."""
    try:
        (_stdout, _stderr), code = await _run_docker_cmd(
            "image", "inspect", image, timeout=15
        )
    except FileNotFoundError as exc:
        raise RuntimeError("docker is not installed or not on PATH") from exc
    except asyncio.TimeoutError as exc:
        raise RuntimeError("docker did not respond") from exc
    if code == 0:
        return
    (_stdout, stderr), build_code = await _run_docker_cmd(
        "build", "-t", image, SANDBOX_DOCKERFILE_DIR, timeout=900
    )
    if build_code != 0:
        raise RuntimeError(
            stderr.decode(errors="replace").strip() or "docker build failed"
        )


def _taint_gate_blocks(tool: Any, message: Any, kwargs: dict) -> bool:
    """True when a destructive call must be refused on an untrusted turn.

    bot.py's dispatcher is the primary enforcement point and injects
    ``_confirmed`` when the user has actually confirmed. Tools keep their own
    check because that dispatcher is not the only caller — background ticks
    invokes ``tool.execute`` directly — but the two must agree on
    ``DISABLE_TAINT_GATE``, or turning the gate off in .env leaves the
    per-tool copy refusing anyway and the switch reads as broken.
    """
    bot = getattr(tool, "bot", None)
    if bot is None or kwargs.get("_confirmed", False):
        return False
    if getattr(getattr(bot, "config", None), "DISABLE_TAINT_GATE", False):
        return False
    checker = getattr(bot, "is_message_tainted", None)
    return bool(checker and checker(message))


# class ShellTool(Tool):  — moved to a plugin


def _shorten(text, n: int) -> str:
    """Collapse to one line and truncate. Shared by the live-message renderers."""
    t = " ".join(str(text or "").split())
    return t[:n] + ("…" if len(t) > n else "")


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


_ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


def _looks_like_zip_payload(raw: bytes, content_type: str = "", url: str = "") -> bool:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime in {"application/zip", "application/x-zip-compressed", "application/x-zip"}:
        return True
    if (raw or b"")[:4] in _ZIP_MAGIC:
        return True
    path = unquote(urlparse(url or "").path or "").lower()
    return path.endswith(".zip")


def _zip_archive_summary(raw: bytes, *, name: str = "", max_chars: int = 24000) -> str:
    """Readable listing + small UTF-8 text previews for a fetched ZIP payload."""
    try:
        archive = zipfile.ZipFile(BytesIO(raw))
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError(f"damaged ZIP archive: {exc}") from exc
    with archive:
        entries = archive.infolist()
        total = sum(info.file_size for info in entries)
        lines = [
            f"ZIP archive {name or '(unnamed)'} — {len(entries)} entries, "
            f"{total} bytes uncompressed:"
        ]
        for info in entries[:200]:
            suffix = "/" if info.is_dir() else f" ({info.file_size} bytes)"
            lines.append(f"- {info.filename}{suffix}")
        if len(entries) > 200:
            lines.append(f"... ({len(entries) - 200} more entries)")
        text = "\n".join(lines)
        budget = max_chars - len(text)
        previews: list[str] = []
        for info in entries:
            if budget <= 400 or info.is_dir() or info.file_size > 256 * 1024:
                continue
            try:
                with archive.open(info) as handle:
                    data = handle.read(64 * 1024)
            except (RuntimeError, OSError, zipfile.BadZipFile):
                continue
            if b"\x00" in data[:4096]:
                continue
            try:
                body = data.decode("utf-8").strip()
            except UnicodeDecodeError:
                try:
                    body = data[:-3].decode("utf-8").strip()
                except UnicodeDecodeError:
                    continue
            if not body:
                continue
            snippet = body[: min(4000, budget)]
            if len(body) > len(snippet):
                snippet += "\n... (truncated)"
            block = f"\n--- {info.filename} ---\n{snippet}"
            previews.append(block)
            budget -= len(block)
        if previews:
            text += "\n" + "\n".join(previews)
        elif len(entries) <= 200:
            text += "\n(No readable UTF-8 text entries; use the shell tool to extract it.)"
        if budget <= 0:
            text += "\n... (archive text truncated)"
        return text


# class FetchUrlTool(Tool):  — moved to a plugin


# class SeeImageTool(Tool):  — moved to a plugin


# class SeeVideoTool(Tool):  — moved to a plugin


# class SendMemeTool(Tool):  — moved to a plugin


# class SendMediaTool(Tool):  — moved to a plugin


# KiloTool removed — it was a host-level RCE escape hatch that bypassed
# the Docker sandbox. One prompt injection and the LLM owns your box.


def _is_voice_channel(ch) -> bool:
    if ch is None:
        return False
    try:
        if isinstance(ch, discord.VoiceChannel):
            return True
        stage = getattr(discord, "StageChannel", None)
        if stage is not None and isinstance(ch, stage):
            return True
    except Exception as e:
        # isinstance can fail against stubbed/mocked discord classes; the
        # type-name check below is the intended fallback.
        logger.debug("voice channel isinstance check failed: %s", e)
    return type(ch).__name__ in {"VoiceChannel", "StageChannel"}


def _find_member_voice(bot, user_id: int, prefer_guild=None):
    """Return (member, voice_channel) if that user is in a VC we can see."""
    guilds = []
    if prefer_guild is not None:
        guilds.append(prefer_guild)
    for guild in getattr(bot, "guilds", None) or []:
        if prefer_guild is not None and getattr(guild, "id", None) == getattr(
            prefer_guild, "id", None
        ):
            continue
        guilds.append(guild)
    for guild in guilds:
        member = None
        getter = getattr(guild, "get_member", None)
        if callable(getter):
            member = getter(user_id)
        if member is None:
            continue
        voice = getattr(member, "voice", None)
        channel = getattr(voice, "channel", None) if voice is not None else None
        if channel is not None:
            return member, channel
    return None, None


# class InboxListTool(Tool):  — moved to a plugin


# class InboxActTool(Tool):  — moved to a plugin


# --------------------------------------------------------------------------- #
# Chess
#
# The chess_* tools let this bot play a real game against a chosen player in
# a channel. Exactly one active game per channel; only that opponent may move.
# The model receives only FEN + legal moves and tactical notes. Board PNGs
# are posted to Discord for the player, never attached to model follow-ups.
# --------------------------------------------------------------------------- #

_CHESS_MENTION_RE = re.compile(r"<@!?(\d+)>")


def _chess_bot_name(bot=None) -> str:
    """Live people-facing name for this process (Maxwell, a nick, …)."""
    user = getattr(bot, "user", None) if bot is not None else None
    name = getattr(bot, "bot_name", None) if bot is not None else None
    name = str(
        name
        or getattr(user, "display_name", None)
        or getattr(user, "name", None)
        or process_name(bot)
        or identity_values().get("bot_name", "")
        or ""
    ).strip()
    return name or process_name(bot) or "Bot"


def _chess_user_label(user) -> str:
    return (
        str(
            getattr(user, "display_name", None)
            or getattr(user, "global_name", None)
            or getattr(user, "name", None)
            or getattr(user, "id", "")
            or "player"
        ).strip()
        or "player"
    )


def _chess_user_names(user) -> list[str]:
    names = []
    for attr in ("display_name", "global_name", "name", "nick"):
        val = getattr(user, attr, None)
        if val:
            names.append(str(val))
    uid = getattr(user, "id", None)
    if uid is not None:
        names.append(str(uid))
    return names


def _chess_is_self(bot, user) -> bool:
    if user is None:
        return False
    bot_user = getattr(bot, "user", None) if bot is not None else None
    uid = str(getattr(user, "id", "") or "")
    bot_id = str(getattr(bot_user, "id", "") or "")
    if uid and bot_id and uid == bot_id:
        return True
    needle = _chess_user_label(user).strip().lower()
    return bool(needle) and needle == _chess_bot_name(bot).lower()


def _chess_lookup_id(bot, message, uid: str):
    """Sync cache lookup only — never fetch over the network from a tool helper."""
    try:
        uid_int = int(uid)
    except (TypeError, ValueError):
        return None
    channel = getattr(message, "channel", None)
    guild = getattr(message, "guild", None) or getattr(channel, "guild", None)
    for obj in (guild, bot):
        if obj is None:
            continue
        for meth in ("get_member", "get_user"):
            fn = getattr(obj, meth, None)
            if not callable(fn):
                continue
            with contextlib.suppress(Exception):
                found = fn(uid_int)
                if found is not None:
                    return found
    return None


def _chess_resolve_player(message, opponent, bot) -> tuple[str, str]:
    """Who this bot is playing: ``(user_id, display_name)``.

    ``opponent`` is a mention, snowflake, or display name. Blank means the
    asker, unless the message @mentioned exactly one other human — then that
    person is the opponent.
    """
    author = getattr(message, "author", None)
    mentions = [u for u in (getattr(message, "mentions", None) or []) if u is not None]
    raw = str(opponent or "").strip()

    def _from_user(user):
        if user is None:
            raise ValueError("no opponent")
        if _chess_is_self(bot, user):
            raise ValueError(
                f"cannot play against {_chess_bot_name(bot)} — pick a human opponent"
            )
        if getattr(user, "bot", False):
            raise ValueError("bot opponents are not supported in chess; pick a human opponent")
        uid = str(getattr(user, "id", "") or "")
        if not uid:
            raise ValueError("opponent has no user id")
        return uid, _chess_user_label(user)

    if not raw:
        author_id = str(getattr(author, "id", "") or "")
        others = [
            u
            for u in mentions
            if not _chess_is_self(bot, u)
            and not getattr(u, "bot", False)
            and str(getattr(u, "id", "") or "") != author_id
        ]
        if len(others) == 1:
            return _from_user(others[0])
        return _from_user(author)

    mention = _CHESS_MENTION_RE.fullmatch(raw)
    if mention:
        uid = mention.group(1)
        for user in mentions:
            if str(getattr(user, "id", "") or "") == uid:
                return _from_user(user)
        found = _chess_lookup_id(bot, message, uid)
        if found is not None:
            return _from_user(found)
        raise ValueError("could not verify that opponent is human; mention a user visible in this server")

    if raw.isdigit() and len(raw) >= 15:
        for user in mentions:
            if str(getattr(user, "id", "") or "") == raw:
                return _from_user(user)
        found = _chess_lookup_id(bot, message, raw)
        if found is not None:
            return _from_user(found)
        raise ValueError("could not verify that opponent is human; mention a user visible in this server")

    needle = raw.lstrip("@").strip().lower()
    pool: list = list(mentions)
    if author is not None:
        pool.append(author)
    channel = getattr(message, "channel", None)
    guild = getattr(message, "guild", None) or getattr(channel, "guild", None)
    getter = getattr(guild, "get_member_named", None) if guild is not None else None
    if callable(getter):
        with contextlib.suppress(Exception):
            named = getter(raw.lstrip("@"))
            if named is not None:
                pool.append(named)
    members = list(getattr(guild, "members", None) or []) if guild is not None else []
    if members and len(members) <= 500:
        pool.extend(members)
    pool.extend(list(getattr(channel, "recipients", None) or []))

    matches = []
    seen: set[str] = set()
    for user in pool:
        uid = str(getattr(user, "id", "") or "") or str(id(user))
        if uid in seen:
            continue
        names = [n.lower() for n in _chess_user_names(user)]
        if needle in names or any(
            n.startswith(needle) and len(needle) >= 3 for n in names
        ):
            seen.add(uid)
            matches.append(user)

    if len(matches) == 1:
        return _from_user(matches[0])
    if len(matches) > 1:
        labels = ", ".join(_chess_user_label(u) for u in matches[:8])
        raise ValueError(
            f"opponent '{raw}' is ambiguous ({labels}). Use a mention or user id."
        )
    raise ValueError(
        f"could not find opponent '{raw}'. Mention them, pass their user id, "
        "or omit opponent to play the person who asked."
    )


def _chess_is_bot_resign(who: str, bot=None) -> bool:
    token = str(who or "").strip().lower().lstrip("@")
    if token in {"bot", "engine", "ai", "me"}:
        return True
    name = _chess_bot_name(bot).lower()
    aliases = {name}
    if name == "maxwell":
        aliases.add("max")
    return token in aliases


def _chess_color_name(color) -> str:
    return "white" if _chess and color == _chess.WHITE else "black"


def _chess_render_safe(game) -> bytes | None:
    """Render the board PNG, or None if Pillow/chess rendering is unavailable.

    The board is oriented for the human player: if they're on black, black sits
    at the bottom so the image reads like their own board, not the standard
    white-at-the-bottom view. Callers degrade to a text-only result rather than
    failing the whole tool.
    """
    try:
        perspective = (
            "black"
            if _chess and getattr(game, "player_color", None) == _chess.BLACK
            else "white"
        )
        return _chess_render_board_png(game.board, perspective=perspective)
    except Exception as exc:  # pragma: no cover - non-fatal
        logger.warning("chess board render failed: %s", exc)
        return None


def _chess_state_text(game, bot_name: str | None = None) -> str:
    """Compact position + legal moves for the model, without image payloads.

    When it is Maxwell's turn this is his entire view of the position, because
    he now picks the move himself instead of delegating to the search. A bare
    SAN list is not enough for that: the annotations say what each move
    captures, whether it checks or mates, and whether the piece lands on a
    square where it is simply taken.
    """
    name = str(bot_name or "").strip() or process_name() or "Bot"
    lines: list[str] = []
    lines.append("CHESS POSITION (FEN; no image needed):")
    lines.append(f"FEN: {game.fen}")
    last_move = game.history_san[-1] if game.history_san else "none"
    lines.append(f"Last move (SAN): {last_move}")
    lines.append(
        f"{name}={_chess_color_name(game.bot_color)} · "
        f"{game.player_name}={_chess_color_name(game.player_color)}"
    )
    result = game.result
    if result:
        lines.append(f"GAME OVER: {result}")
        return "\n".join(lines)

    lines.append(f"To move: {game.turn_label}")
    who = name if game.bot_turn else game.player_name
    lines.append(f"It is {who}'s move.")

    if game.bot_turn:
        # Maxwell's own turn: give him the annotated position, all of it. The
        # legal list is not truncated here — a move he cannot see is a move he
        # cannot play, and in a sharp position the cut-off 49th move is
        # sometimes the only one that does not lose.
        notes: list[str] = []
        annotated: list[str] = []
        if _chess_position_notes is not None:
            with contextlib.suppress(Exception):
                notes = list(_chess_position_notes(game.board))
        if _chess_annotate_legal_moves is not None:
            with contextlib.suppress(Exception):
                annotated = list(_chess_annotate_legal_moves(game.board))
        if notes:
            lines.append("")
            lines.append("POSITION:")
            lines.extend(f"  • {note}" for note in notes)
        moves = annotated or game.legal_san
        lines.append("")
        lines.append(f"YOUR LEGAL MOVES ({len(moves)}) — play exactly one of these:")
        lines.extend(f"  {item}" for item in moves)
        lines.append("")
        lines.append(
            "Pick the move yourself and pass it as chess_move(move='<SAN>'). "
            "Read the tags before choosing: take free material, answer threats "
            "to your own pieces, and do not play a move tagged LOSES THE PIECE "
            "unless you can show it wins more back. Play to win."
        )
    else:
        legal = game.legal_san
        lines.append(f"Legal moves for them ({len(legal)}): {', '.join(legal)}")
    return "\n".join(lines)


def _chess_save_png(bot, game, png: bytes) -> str | None:
    """Best-effort write of the board PNG to data/exports/chess for reuse."""
    try:
        if not png:
            return None
        data_dir = os.path.abspath(
            getattr(getattr(bot, "config", None), "DATA_DIR", "data") or "data"
        )
        out_dir = os.path.join(data_dir, "exports", "chess")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{game.game_id}.png")
        with open(path, "wb") as fh:
            fh.write(png)
        return path
    except Exception as exc:  # pragma: no cover - non-fatal
        logger.warning("Could not persist chess board png: %s", exc)
        return None


async def _chess_post_board(bot, message, game) -> bool:
    """Render once and post the player's board; return whether it was sent."""
    png = _chess_render_safe(game)
    if not png:
        return False
    _chess_save_png(bot, game, png)
    try:
        file = File(BytesIO(png), filename=f"chess-{game.game_id}.png")
        await message.channel.send(file=file)
        return True
    except discord.Forbidden:
        logger.warning(
            "Cannot post chess board in %s — missing permissions",
            getattr(message.channel, "id", "?"),
        )
    except discord.HTTPException as exc:
        logger.warning("Failed to post chess board: %s", exc)
    return False


async def _chess_record(bot, message, text: str) -> None:
    """Record a small chess line to channel memory so the model keeps continuity."""
    try:
        mem = getattr(bot, "memory", None)
        if mem is not None and hasattr(mem, "add_to_channel_memory"):
            channel_id = str(getattr(message.channel, "id", "") or "")
            item = {"author": "Tool", "content": text, "is_tool": True}
            writer = getattr(bot, "add_message_to_memory", None)
            if callable(writer):
                await writer(channel_id, item, message)
            else:
                item["guild_id"] = str(getattr(getattr(message, "guild", None), "id", "") or "")
                await mem.add_to_channel_memory(channel_id, item)
    except Exception as e:  # pragma: no cover
        # Memory write is best-effort; never fail the tool over it.
        logger.debug("Failed to record tool output in channel memory: %s", e)


# game_id -> consecutive illegal/absent moves on Maxwell's own turn. Maxwell
# picks his own moves now, so the failure mode to protect against is a game
# wedged forever because he keeps naming a move that is not legal. After
# _CHESS_MAX_MISSES tries the local search plays one move so the game advances;
# the counter resets on every successful move.
_CHESS_MISSES: dict[str, int] = {}
_CHESS_MAX_MISSES = 3


def _chess_note_miss(game_id: str) -> int:
    key = str(game_id or "")
    if not key:
        return 0
    count = _CHESS_MISSES.get(key, 0) + 1
    _CHESS_MISSES[key] = count
    if len(_CHESS_MISSES) > 256:
        for stale in list(_CHESS_MISSES)[:128]:
            _CHESS_MISSES.pop(stale, None)
    return count


def _chess_clear_misses(game_id: str) -> None:
    _CHESS_MISSES.pop(str(game_id or ""), None)


def _chess_miss_count(game_id: str) -> int:
    return _CHESS_MISSES.get(str(game_id or ""), 0)


def _chess_game_result(
    game,
    *,
    posted: bool,
    bot_name: str | None = None,
) -> str:
    """Text-only model result; board delivery stays in the Discord helper."""
    text = _chess_state_text(game, bot_name=bot_name)
    if posted:
        text += "\nBoard image posted to the channel."
    return text


# class ChessStartTool(Tool):  — moved to a plugin


# class ChessStateTool(Tool):  — moved to a plugin


# class ChessMoveTool(Tool):  — moved to a plugin


# class ChessResignTool(Tool):  — moved to a plugin


# class UsageTool(Tool):  — moved to a plugin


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
        from diagnostics_safety import redact_diagnostics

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


# class ReportTool(Tool):  — moved to a plugin


# class DebugTool(Tool):  — moved to a plugin


# class ManagePluginTool(Tool):  — moved to a plugin

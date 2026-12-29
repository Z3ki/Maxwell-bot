"""Discord guild resolution, permission checks and member hierarchy."""

import contextlib
import re
from typing import Any

import discord
from discord import Message

from maxwell.identity import process_name
from utils import actor_is_admin


def _clean_discord_name(value: str | None, *, max_len: int = 100) -> str:
    text = str(value or "").strip()
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text[:max_len].strip()


def _clean_channel_name(value: str | None) -> str:
    text = _clean_discord_name(value, max_len=100).lower()
    text = re.sub(r"\s+", "-", text).strip("-")
    return text[:100]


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


async def _permitted_guild(bot, message, guild_id, capability):
    """Resolve the server before checking the requested guild-wide capability."""
    guild, error = await _resolve_guild(bot, message, guild_id)
    if error:
        return None, error
    return guild, _missing_cap(guild, capability, message)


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

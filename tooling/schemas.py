"""OpenAI-compatible tool schemas for Maxwell native function calling.

Each entry maps a tool name to a JSON Schema ``parameters`` object. Descriptions
come from the live tool instances at request time so they stay in sync with
``get_description()``.
"""

from __future__ import annotations

import re
from typing import Any


def _obj(
    properties: dict[str, Any],
    required: list[str] | None = None,
    *,
    additional: bool = True,
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": additional,
    }
    if required:
        schema["required"] = required
    return schema


def _str(desc: str = "", **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "string", "description": desc}
    out.update(extra)
    return out


def _json_value(
    desc: str, *types: str, items: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Native JSON or its string encoding, with array constraints scoped to arrays.

    Explicit branches keep OpenAI-compatible schema translators from attaching
    array items to the string/object member of a mixed ``type`` list.
    """
    branches = []
    for kind in types:
        branch: dict[str, Any] = {"type": kind}
        if kind == "array":
            branch["items"] = items if items is not None else {}
        branches.append(branch)
    return {"description": desc, "anyOf": branches}


def _bool(desc: str = "") -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _int(desc: str = "") -> dict[str, Any]:
    return {"type": "integer", "description": desc}


def _num(desc: str = "") -> dict[str, Any]:
    return {"type": "number", "description": desc}


# parameter schemas only — descriptions are attached from tool.get_description()
TOOL_PARAMETERS: dict[str, dict[str, Any]] = {
    "image_generator": _obj(
        {"prompt": _str("Image generation prompt")},
        ["prompt"],
    ),
    "hd_image": _obj(
        {
            "prompt": _str(
                "What to generate, or — when an input image is supplied — the "
                "change to make to it (e.g. 'make the jacket red')"
            ),
            "image": _str(
                "Optional image to edit or use as reference: an http(s) URL "
                "(Discord CDN, a permanent URL from a previous image, any public "
                "link) or a local path this bot wrote. For several, pass a JSON "
                "list or a comma-separated string (max 4). Omit to generate from "
                "scratch; images attached to the user's message are used "
                "automatically."
            ),
        },
        ["prompt"],
    ),
    "react": _obj({
        "emoji": _str("Unicode or current-server/application emoji alias, ID or markup; animated supported"),
        "finish": {"type": "boolean", "default": True, "description": "End with just this reaction; false continues work/reply"},
        "message_id": _str("Optional message ID in this channel"),
    }, ["emoji"]),
    "list_expressions": _obj({"query": _str("Optional emoji/sticker name filter")}),
    "send_gif": _obj({"query": _str("Short GIF search phrase", minLength=1, maxLength=50), "index": {"type": "integer", "minimum": 0, "maximum": 9}}, ["query"]),
    "edit_message": _obj(
        {
            "message_id": _str("Message ID to edit"),
            "content": _str("New message content"),
        },
        ["message_id", "content"],
    ),
    "delete_message": _obj(
        {
            "message_id": _str("Message ID to delete"),
            "channel_id": _str("Optional channel ID if not the current channel"),
        },
        ["message_id"],
    ),
    "change_presence": _obj(
        {"status": _str("online | idle | dnd | invisible")},
        ["status"],
    ),
    "set_activity": _obj(
        {
            "text": _str("Activity or custom status text"),
            "type": _str("playing | watching | listening | competing | custom"),
            "elapsed": _str("Optional elapsed time (for custom status)"),
        },
        ["text"],
    ),
    "create_poll": _obj(
        {
            "question": _str("Poll question, max 300 chars"),
            "options": _json_value(
                "2-10 answers, max 55 chars each: a list of strings, or one comma-separated string",
                "array", "string",
                items={"type": "string"},
            ),
            "duration_hours": _num("Optional, 1-168 hours, default 24"),
            "multiple": _bool("Optional: let people pick more than one answer"),
        },
        ["question", "options"],
    ),
    "create_invite": _obj(
        {
            "server": _str(
                "Server name or ID when not the current room (required from DMs)"
            ),
            "channel_id": _str("Optional channel to create the invite from"),
            "max_uses": _int("Max uses (default 1)"),
            "max_age": _int("Max age in seconds"),
        }
    ),
    "bot_invite_url": _obj(
        {
            "kind": _str(
                "app (Add to my apps) | server (Add to a server) | both (default)"
            ),
            "permissions": _str(
                "Optional Discord permission bitfield for the server install"
            ),
            "guild_id": _str(
                "Optional server id to pre-select on the server install page"
            ),
        }
    ),
    "leave_server": _obj(
        {"server": _str("Server name or numeric ID to leave")},
        ["server"],
    ),
    "lookup_user": _obj(
        {
            "user_id": _str(
                "Numeric user ID or @mention. Returns bio/about me, banner, accent color, "
                "guild roles/nickname, account creation date, avatar, and voice status."
            )
        },
        ["user_id"],
    ),
    "manage_plugin": _obj(
        {
            "action": _str("Action to perform: 'list', 'enable', 'disable', 'status'"),
            "plugin": _str("Plugin name (e.g. 'checkers')"),
            "user_id": _str("Optional target user ID or @mention (defaults to caller)"),
            "is_global": _bool(
                "Whether to enable/disable plugin globally across all users (admin only)"
            ),
        },
        ["action"],
    ),
    "search_messages": _obj(
        {
            "query": _str("Optional substring to match in message text", maxLength=200),
            "author": _str("Author display name, username, or user ID", maxLength=100),
            "before": _str("Only messages before this ISO-8601 time or unix seconds", maxLength=40),
            "after": _str("Only messages after this ISO-8601 time or unix seconds", maxLength=40),
            "limit": _int("Max results, 1-10 (default 5)"),
            "message_id": _str("Look up a numeric message ID in the current channel", maxLength=22),
            "message_link": _str("Look up a Discord message link in this server", maxLength=300),
            "reply_reference": _str("Look up a reply target by numeric message ID", maxLength=22),
        },
    ),
    "set_nickname": _obj(
        {"nickname": _str("New nickname, or 'reset' to clear")},
        ["nickname"],
    ),
    "forward_message": _obj(
        {
            "message_id": _str("Message ID to forward"),
            "channel_id": _str("Destination channel ID"),
        },
        ["message_id", "channel_id"],
    ),
    "typing": _obj({}),
    "list_servers": _obj({}),
    "list_admin_servers": _obj(
        {
            "guild_id": _str("Optional server ID for one-server detail"),
        }
    ),
    "list_channels": _obj(
        {
            "guild_id": _str("Optional server ID"),
            "kind": _str("text | voice | category | forum | stage | all"),
            "query": _str("Optional name/topic filter"),
            "category_id": _str("Optional parent category ID"),
        }
    ),
    "list_roles": _obj(
        {
            "guild_id": _str("Optional server ID"),
            "query": _str("Optional role name/id filter"),
        }
    ),
    "list_members": _obj(
        {
            "guild_id": _str("Optional server ID"),
            "query": _str("Name, nick, or user id filter"),
            "role": _str("Optional role name or id"),
            "role_id": _str("Optional role id"),
            "status": _str("online | idle | dnd | offline | all"),
            "limit": _int("Max members to show (default 40, max 80)"),
        }
    ),
    "create_category": _obj(
        {
            "name": _str("Category name"),
            "position": _int("Optional position"),
            "nsfw": _bool("Whether the category is marked NSFW"),
            "guild_id": _str("Optional server ID"),
        },
        ["name"],
    ),
    "create_channel": _obj(
        {
            "name": _str("Channel name"),
            "type": _str("text | voice | announcement | forum | stage"),
            "kind": _str("Alias for type"),
            "category_id": _str("Optional parent category ID"),
            "category_name": _str("Optional parent category name"),
            "topic": _str("Optional channel topic"),
            "nsfw": _bool("NSFW flag"),
            "slowmode_seconds": _int("Slowmode delay in seconds"),
            "bitrate": _int("Voice/stage bitrate"),
            "user_limit": _int("Voice/stage user limit (0 = unlimited)"),
            "guild_id": _str("Optional server ID"),
        },
        ["name"],
    ),
    "edit_category": _obj(
        {
            "category_id": _str("Category ID"),
            "category_name": _str("Category name if id is omitted"),
            "name": _str("New category name"),
            "position": _int("New position"),
            "nsfw": _bool("NSFW flag"),
            "guild_id": _str("Optional server ID"),
        }
    ),
    "edit_channel": _obj(
        {
            "channel_id": _str("Channel ID"),
            "name": _str("New name"),
            "category_id": _str("New parent category ID"),
            "category_name": _str("New parent category name"),
            "topic": _str("New topic"),
            "slowmode_seconds": _int("Slowmode delay in seconds (0 to disable)"),
            "nsfw": _bool("Whether the channel is NSFW"),
            "position": _int("New position"),
            "bitrate": _int("Voice/stage bitrate"),
            "user_limit": _int("Voice/stage user limit"),
        },
        ["channel_id"],
    ),
    "move_channel": _obj(
        {
            "channel_id": _str("Channel ID to move"),
            "category_id": _str("Destination category ID, or 'none' to uncategorize"),
            "category_name": _str("Destination category name"),
            "position": _int("Optional position inside the category"),
        },
        ["channel_id"],
    ),
    "clone_channel": _obj(
        {
            "channel_id": _str("Channel or category to clone"),
            "name": _str("Optional name for the clone"),
            "category_id": _str("Optional category to put the clone in"),
            "category_name": _str("Optional category name"),
        },
        ["channel_id"],
    ),
    "sync_channel": _obj(
        {
            "channel_id": _str(
                "Channel ID to sync with its parent category, or a category ID to sync every child"
            )
        },
        ["channel_id"],
    ),
    "delete_channel": _obj(
        {
            "channel_id": _str("Channel or category ID"),
            "confirm_name": _str("Exact name confirmation"),
        },
        ["channel_id", "confirm_name"],
    ),
    "kick_member": _obj(
        {
            "user_id": _str("User ID or @mention to kick"),
            "reason": _str("Optional audit-log reason"),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id"],
    ),
    "ban_member": _obj(
        {
            "user_id": _str("User ID or @mention to ban"),
            "reason": _str("Optional audit-log reason"),
            "delete_message_seconds": _str(
                "Optional 0-604800 seconds of messages to delete"
            ),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id"],
    ),
    "unban_member": _obj(
        {
            "user_id": _str("User ID to unban"),
            "reason": _str("Optional audit-log reason"),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id"],
    ),
    "softban_member": _obj(
        {
            "user_id": _str("User ID or @mention to softban"),
            "reason": _str("Optional audit-log reason"),
            "delete_message_seconds": _str(
                "Optional 0-604800 seconds of messages to delete"
            ),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id"],
    ),
    "list_bans": _obj(
        {
            "guild_id": _str("Optional server ID"),
            "limit": _int("Max bans to list (default 20)"),
        }
    ),
    "timeout_member": _obj(
        {
            "user_id": _str("User ID or @mention"),
            "duration": _str("e.g. 10m, 1h, 1d; 0/clear to remove"),
            "reason": _str("Optional audit-log reason"),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id", "duration"],
    ),
    "list_timeouts": _obj(
        {
            "guild_id": _str("Optional server ID"),
            "limit": _int("Max members to list (default 25)"),
        }
    ),
    "manage_role": _obj(
        {
            "action": _str("list | create | edit | delete | add | remove | move"),
            "guild_id": _str("Optional server ID"),
            "name": _str("Role name (create/edit/lookup)"),
            "role_id": _str("Role ID"),
            "user_id": _str("Member for add/remove"),
            "color": _str("Optional hex color"),
            "hoist": _bool("Display separately"),
            "mentionable": _bool("Allow @role mentions"),
            "permissions": _str("Comma-separated Discord permission names"),
            "confirm_name": _str("Exact role name required to delete"),
            "position": _int(
                "Absolute hierarchy position for move/edit. Higher number is "
                "higher in Server Settings > Roles. @everyone is always 0."
            ),
            "above": _str(
                "Role name or id to place this role immediately above "
                "(move/edit). Example: name=Early Supporter, above=Q-Members"
            ),
            "below": _str(
                "Role name or id to place this role immediately below (move/edit)"
            ),
        },
        ["action"],
    ),
    "purge_messages": _obj(
        {
            "limit": _int("How many recent messages to delete (1-100, default 20)"),
            "channel_id": _str("Optional channel ID"),
            "user_id": _str("Optional author filter"),
        }
    ),
    "pin_message": _obj(
        {
            "message_id": _str("Message ID to pin or unpin"),
            "channel_id": _str("Optional channel ID"),
            "unpin": _bool("True to unpin instead of pin"),
        },
        ["message_id"],
    ),
    "set_member_nickname": _obj(
        {
            "user_id": _str("Member to nick"),
            "nickname": _str("New nickname, or reset to clear"),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id", "nickname"],
    ),
    "voice_mod": _obj(
        {
            "action": _str("mute | unmute | deafen | undeafen | move | disconnect"),
            "user_id": _str("Member in voice"),
            "channel_id": _str("Voice channel ID for move"),
            "guild_id": _str("Optional server ID"),
        },
        ["action", "user_id"],
    ),
    "lock_channel": _obj(
        {
            "channel_id": _str("Optional channel or category ID (defaults to current)"),
            "unlock": _bool("True to unlock"),
        }
    ),
    "lockdown": _obj(
        {
            "target": _str(
                "category_id, category_name, or 'server' to lock every text/voice channel"
            ),
            "unlock": _bool("True to unlock"),
            "guild_id": _str("Optional server ID"),
        }
    ),
    "set_channel_permissions": _obj(
        {
            "channel_id": _str("Channel or category ID"),
            "target": _str("Role ID, user ID, or everyone"),
            "allow": _str("Comma pairs like send_messages=false,view_channel=true"),
            "reset": _bool("True to clear that overwrite"),
        },
        ["channel_id", "target"],
    ),
    "list_permissions": _obj(
        {
            "channel_id": _str("Channel or category ID"),
        },
        ["channel_id"],
    ),
    "manage_invites": _obj(
        {
            "action": _str("list | revoke"),
            "code": _str("Invite code to revoke"),
            "guild_id": _str("Optional server ID"),
            "channel_id": _str("Optional channel filter for list"),
        },
        ["action"],
    ),
    "edit_server": _obj(
        {
            "name": _str("New server name"),
            "description": _str("New server description"),
            "verification_level": _str("none | low | medium | high | highest"),
            "explicit_content_filter": _str("disabled | no_role | all_members"),
            "afk_channel_id": _str("AFK voice channel ID, or none"),
            "afk_timeout": _int("AFK timeout in seconds"),
            "system_channel_id": _str("System channel ID, or none"),
            "icon_url": _str("Public image URL for the server icon"),
            "guild_id": _str("Optional server ID"),
        }
    ),
    "audit_log": _obj(
        {
            "guild_id": _str("Optional server ID"),
            "limit": _int("Entries to read (default 10)"),
        }
    ),
    "manage_emoji": _obj(
        {
            "action": _str("list | create | delete"),
            "name": _str("Emoji name"),
            "url": _str("Public image URL for create"),
            "emoji_id": _str("Emoji ID for delete"),
            "guild_id": _str("Optional server ID"),
        },
        ["action"],
    ),
    "change_avatar": _obj(
        {"url": _str("Direct image URL (jpg/png/gif/webp)")},
        ["url"],
    ),
    "create_site": _obj(
        {
            "name": _str("Short slug: lowercase, numbers, hyphens"),
            "title": _str(
                "Site title for listing/metadata — not a required on-page heading"
            ),
            "body": _str(
                "FULL HTML document (DOCTYPE through closing tags) for index.html. "
                "Served as-is: no restyle or layout template. Invent a new look each "
                "time unless the user specified one. Prefer this over stuffing HTML "
                "into chat. In visible HTML text use real line breaks or <br>, never "
                "literal \\n; keep \\n only inside intentional JavaScript/CSS strings. "
                "Ship the finished thing: every section written, every control wired "
                "to code that runs, every list populated with real content. No "
                "placeholders, no lorem ipsum, no TODO, no 'coming soon', no empty "
                "href='#' navigation, no stub function returning a fake value. A page "
                "whose body is just a 'Loading…' shell is a failure, not a start — if "
                "it takes 900 lines to actually work, write 900 lines."
            ),
            "url": _str(
                "Optional public http(s) URL of an existing HTML file to fetch "
                "and publish as index.html (Discord attachment, raw GitHub, any "
                "curlable page). Use instead of pasting body. body is not needed "
                "when url is set."
            ),
            "files": _json_value(
                'Optional extra files: {"style.css": "...", "app.js": "...", '
                '"about/index.html": "..."} or [{"path": ..., "content": ...}] — '
                "native JSON or a JSON string. Anything a static host serves — "
                "split a big page up, add subpages, ship a data.json. Paths are "
                "relative to the site root.",
                "string", "object", "array",
                items={"type": "object"},
            ),
            "backend": _bool(
                "Optional, default false. Enables only the built-in simple KV API. "
                "Use site_server for custom routes, auth, WebSockets, server-side "
                "secrets, or a SQLite database. Static HTML/CSS/JS sites omit it."
            ),
            "permanent": _bool(
                "Skip the auto-expiry clock so the site stays up until deleted"
            ),
            "encoding": _str("text (default) or base64 for exact bytes"),
            "images": _json_value(
                "Optional local image paths to include (a list, or a JSON list)",
                "string", "array",
                items={"type": "string"},
            ),
        },
        ["name", "title"],
    ),
    "edit_site": _obj(
        {
            "name": _str("Slug of the site to edit (see list_sites)"),
            "action": _str(
                "list | read | write | replace | check | delete | rename | backend | extend. "
                "check reports syntax, missing files, an empty page, and unwired controls. "
                "replace accepts one find/replace or patches= for several files."
            ),
            "path": _str("File inside the site, default index.html"),
            "content": _str("New file contents for write"),
            "files": _json_value(
                'Optional extra files to write at once: {"style.css": "...", '
                '"app.js": "..."} or [{"path": ..., "content": ...}] — native JSON '
                "or a JSON string.",
                "string", "object", "array",
                items={"type": "object"},
            ),
            "patches": _json_value(
                "For replace: several exact edits at once, applied together or not at all. "
                '[{"path":"app.js","find":"old","replace":"new","all":false}]. '
                "Native JSON or a JSON string. find must match the file exactly.",
                "string", "array",
                items={"type": "object"},
            ),
            "find": _str("For replace: exact existing text to swap out"),
            "replace": _str("For replace: what to put there (empty string deletes it)"),
            "all": _bool(
                "For replace: true = every occurrence, false = first only (default)"
            ),
            "title": _str("For rename: the new title"),
            "encoding": _str("text (default) or base64 for write"),
            "backend": _str("For backend: true | false | status | clear"),
            "permanent": _bool("For extend: stop this site expiring"),
            "start_line": _int(
                "For read: optional 1-based starting line. "
                "Omit to return the complete file."
            ),
        },
        ["name", "action"],
    ),
    "site_server": _obj(
        {
            "name": _str("Slug of the site this backend belongs to"),
            "action": _str(
                "list | read | write | replace | deploy | start | stop | restart | "
                "status | logs | env | request | rm | delete"
            ),
            "files": _json_value(
                'Server source: {"app.py": "...", "helpers.py": "..."} or '
                '[{"path": ..., "content": ...}] — native JSON or a JSON string. '
                "write merges these into the existing source (other files stay). "
                "deploy replaces the whole snapshot — missing files disappear. "
                "New apps use Python 3.12 + FastAPI/Uvicorn, one worker, no reload. "
                "app.py must listen on 0.0.0.0:$PORT. Python-chess is baked into "
                "the shared runtime: import chess for legal moves and game rules "
                "instead of implementing them yourself. SQLite is available in "
                "the stdlib; put the database at /data/app.db. Only /data is writable "
                "and survives a restart. Existing Flask applications are supported. "
                "Define local Python routes without the public prefix. Frontend: "
                "use the exact API mount in this tool's returned contract, including "
                "any Dev prefix, as apiBase with new URL(mount, location.origin); "
                "fetch(new URL('notes', apiBase)). Endpoint names have no leading "
                "slash. This works from nested pages too.",
                "string", "object", "array",
                items={"type": "object"},
            ),
            "path": _str(
                "For read/replace/rm/write-one-file: server file (default app.py). "
                "For request: local endpoint inside this site's published API "
                "mount (e.g. games or games/123/moves), optional query string. "
                "Omit for API root; no URLs or traversal."
            ),
            "content": _str(
                "For write of a single file: the new contents (or use files=)"
            ),
            "method": _str(
                "For request: GET (default), POST, PUT, PATCH, DELETE, HEAD, or OPTIONS. "
                "Owner/admin only; mutation methods require Public visibility. "
                "Calls the deployed public API outside the shell sandbox, without "
                "redirects; returns actual HTTP status and up to 12KB of response body."
            ),
            "body": _json_value(
                "For request: optional JSON request body, native JSON or JSON text. "
                "Use with POST/PUT/PATCH to verify API writes; do not use shell "
                "to call the public host.",
                "string", "object", "array", "number", "boolean", "null",
            ),
            "find": _str("For replace: exact existing text to swap out"),
            "replace": _str("For replace: what to put there"),
            "all": _bool(
                "For replace: true = every occurrence, false = first only (default)"
            ),
            "env": _str(
                'Secrets and config as JSON: {"API_KEY": "sk-..."}. Held outside '
                "the site directory, never served and never echoed back; read "
                "them with os.environ. Setting env restarts the server."
            ),
            "lines": _int("For logs: requested last lines; 0 or omitted returns all retained logs"),
            "start_line": _int(
                "For read: optional 1-based starting line. "
                "Omit to return the complete file."
            ),
        },
        ["name", "action"],
    ),
    "delete_site": _obj(
        {"name": _str("Slug of the site to delete")},
        ["name"],
    ),
    "list_sites": _obj(
        {
            "all_users": _bool(
                "Optional boolean. If true, list all published sites across all users."
            ),
        },
    ),
    "site_guide": _obj({}),
    "site_test": _obj(
        {
            "name": _str("Slug of the site to load"),
            "path": _str("Optional subpage or this site's own URL. Omit for the home page."),
            "url": _str("Alias of path, still limited to this site"),
            "wait": {
                "description": "Seconds to let JavaScript run (default 2, max 15)",
                "anyOf": [{"type": "number"}, {"type": "string"}],
            },
            "screenshot": _bool("Capture a screenshot for vision (default true)"),
        },
        ["name"],
    ),
    "host_file": _obj(
        {
            "url": _str(
                "Public http(s) URL to fetch and host (Discord attachment, raw file, "
                "any curlable link). Prefer this over pasting the file into chat."
            ),
            "path": _str("Local or shell path of a file already on disk"),
            "filename": _str("Name to serve as (required with content=)"),
            "content": _str("Inline file bytes as text or base64"),
            "encoding": _str("text (default) or base64 when using content="),
            "name": _str("Optional short slug for the public URL path"),
        },
    ),
    "create_thread": _obj(
        {
            "name": _str("Discord thread title (max 100 chars)"),
            "context": _str(
                "Required brief for the Maxwell that will talk in this thread: "
                "goal, decisions so far, constraints, what to do next. Injected "
                "into every turn in the thread."
            ),
            "opening": _str("Optional first message posted in the new thread"),
            "auto_archive": _int(
                "Auto-archive minutes: 60, 1440, 4320, or 10080 (default 1440)"
            ),
        },
        ["context"],
    ),
    "thread_control": _obj(
        {
            "action": _str(
                "status | list | context | rename | archive | unarchive"
            ),
            "thread_id": _str("Discord thread id; default is the current thread"),
            "context": _str("Brief to add or replace (action=context)"),
            "mode": _str("append (default) or replace, for action=context"),
            "name": _str("New title, for action=rename"),
        },
    ),
    "web_search": _obj(
        {
            "query": _str("Search query"),
            "max_results": _int("Optional result limit"),
            "engine": _str("Optional ddgs search engine hint; configured HTTP providers are tried first"),
            "time_range": _str("Optional publication recency filter; omit for maintained official pages", enum=["day", "week", "month", "year"]),
            "freshness": _str("Cache policy: live bypasses completed cache, recent allows 2 minutes (default), stable allows 30 minutes", enum=["live", "recent", "stable"]),
        },
        ["query"],
    ),
    "send_message": _obj(
        {
            "channel_id": _str(
                "Optional channel ID or DM recipient user ID. Other chats are "
                "not available from DMs; from a server they are admin-only. "
                "Omit to reply here."
            ),
            "content": _str("Message text (Discord markdown OK)"),
            "reply": _bool(
                "Discord quote-reply (the quoted-parent UI). Default true. "
                "Pass false only when you explicitly want a standalone first line. "
                "The first delivered message in a turn may quote-reply. Later "
                "send_message calls in that turn, including a later model round, "
                "are posted in the channel with no quote-reply. Keep reply on when the room has moved on, "
                "several people are talking, or you are answering an older line."
            ),
            "reply_to": _str(
                "Optional short quote or who said it, like nah or alice. Not an id."
            ),
        },
        ["content"],
    ),
    # NOTE: no more `reasoning_log` tool. Reasoning may ride inside a tool
    # call as an optional `reasoning` field (see tool_registry.extract_reasoning
    # / record_reasoning). It is not forced onto OpenAI schemas. Plain chat
    # goes through send_message.
    "no_response": _obj(
        {
            "reason": {
                "type": "string",
                "description": "Why this message does not need a reply.",
                "enum": [
                    "unrelated",
                    "spam",
                    "already_answered",
                    "user_requested_silence",
                    "other",
                ],
            }
        }
    ),
    "more_tools": _obj(
        {
            "need": _str(
                "What you are trying to do, in a few words — 'ban a raider', "
                "'look at this chart', 'run a script'. Used to point you at the right tool."
            )
        }
    ),
    "load_tools": _obj(
        {"names": {"type": "array", "items": _str("Tool name"), "description": "Exact tool names to load for this turn."}},
        ["names"],
        additional=False,
    ),
    "send_file": _obj(
        {
            "filename": _str("File name with extension"),
            "content": _str("File contents (text or base64)"),
            "encoding": _str("text or base64"),
            "path": _str("Optional existing on-disk path instead of content"),
        }
    ),
    "shell": _obj(
        {
            "command": _str(
                "Bash command to run in the sandbox. Newlines are only allowed "
                "inside a heredoc. To write a file: cat << 'EOF' > path/file.py "
                "then the body then a line containing only EOF. Put `> file` on "
                "the opener line, not after EOF."
            ),
            "files": _str("Optional comma-separated files to attach after the command"),
        },
        ["command"],
    ),
    "fetch_url": _obj(
        {
            "url": _str("URL to fetch"),
            "max_length": _int("Optional requested preview length; 0 or omitted returns full text"),
        },
        ["url"],
    ),
    "see_image": _obj(
        {
            "url": _str(
                "Image or GIF URL to look at: a direct jpg/png/gif/webp, "
                "a Discord CDN link, or a Tenor/Giphy/imgur GIF page"
            )
        },
        ["url"],
    ),
    "see_video": _obj(
        {
            "url": _str(
                "Direct mp4/webm/mov video URL to inspect with ffmpeg-derived "
                "frames. YouTube links are not downloaded."
            )
        },
        ["url"],
    ),
    "send_meme": _obj({"subreddit": _str("Optional subreddit name (e.g. me_irl)")}),
    "send_media": _obj(
        {"url": _str("Direct media URL to attach")},
        ["url"],
    ),
    "inbox_list": _obj({}),
    "inbox_act": _obj(
        {
            "action": _str(
                "accept, decline, dismiss, or read (read demotes a notice "
                "without clearing it)"
            ),
            "item_id": _str("Inbox item id, e.g. inb_412"),
            "user_id": _str("Requester Discord id if item_id is omitted"),
        },
        ["action"],
    ),
    "wait": _obj(
        {"seconds": _num("Pause this tool batch for pacing after a visible reply in a directed request; do not wait before replying (default 2, max 10). Ambient waits remain available.")},
    ),
    "sleep": _obj(
        {"duration_minutes": _int("Sleep window in minutes (1-60, default 30)")},
    ),
    "clear_sleep": _obj({}),
    # ---- Chess (Maxwell plays real chess himself against a chosen opponent) --
    "chess_start": _obj(
        {
            "opponent": _str(
                "Who plays against this bot: a mention, Discord user id, or "
                "display name. Omit to play the person who asked, or the "
                "single @mentioned human in the message."
            ),
            "bot_side": _str(
                "white | black | auto (default white). The side this bot plays. "
                "The opponent gets the other colour."
            ),
        }
    ),
    "chess_move": _obj(
        {
            "move": _str(
                "The move to play, in SAN (e4, Nf3, O-O, exd5, Qh5) or UCI "
                "(e2e4, e7e8q). On the player's turn this is THEIR move. On "
                "this bot's turn this is the move YOU chose — pick it from the "
                "annotated legal-move list in the previous result. There is no "
                "engine playing for you; omitting move on your own turn just "
                "returns the position again."
            ),
        }
    ),
    "chess_state": _obj({}),
    "chess_resign": _obj(
        {
            "side": _str(
                "who resigns: this bot's name | player (optional; default player)"
            ),
        }
    ),
    "usage": _obj({}),
    "debug": _obj({}),
    "report": _obj(
        {
            "what": _str("Short summary of the problem or report"),
            "details": _str("Optional extra context: who, where, what happened"),
            "kind": _str("report | error | info (default report)"),
        },
        ["what"],
    ),
}


# ---------------------------------------------------------------------------
# Result contract
# ---------------------------------------------------------------------------
# The model had no way to know whether a tool hands its output back. That
# ignorance cost us real turns: it would answer *before* web_search returned
# ("here's what I found: ...") because it assumed the call was fire-and-forget,
# and it would sit waiting for a second turn after `react`/`typing`, which
# never produce one, leaving the channel silent.
#
# These three sets are the single source of truth. build_openai_tools() stamps
# the matching one-line contract onto every tool description, the system prompt
# lists tools grouped by contract, and bot.py imports RESULT_TOOL_NAMES to
# decide whether a batch loops back for another model turn. Add a new tool to
# exactly one set — the prompt, the schema, and the dispatch loop all follow.

# Tools whose output is fed back to the model in a fresh turn.
RESULT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "react",
        "list_expressions",
        "delete_message",
        "change_presence",
        "set_nickname",
        "clear_sleep",
        "image_generator",
        "hd_image",
        "lookup_user",
        "manage_plugin",
        "search_messages",
        "create_invite",
        "bot_invite_url",
        "leave_server",
        "create_poll",
        "forward_message",
        "edit_message",
        # change_avatar returns a bare success ack ("Avatar changed
        # successfully"). Without a follow-up turn a model that calls only
        # this leaves the turn silent — the user sees the new avatar and no
        # text at all.
        "change_avatar",
        "list_servers",
        "list_channels",
        "list_roles",
        "list_members",
        "create_site",
        "edit_site",
        "delete_site",
        "site_server",
        "list_sites",
        "host_file",
        "site_guide",
        "site_test",
        "create_thread",
        "thread_control",
        "web_search",
        "fetch_url",
        "see_image",
        "see_video",
        "shell",
        "list_admin_servers",
        "create_category",
        "create_channel",
        "edit_category",
        "edit_channel",
        "move_channel",
        "clone_channel",
        "sync_channel",
        "delete_channel",
        "kick_member",
        "ban_member",
        "unban_member",
        "softban_member",
        "list_bans",
        "timeout_member",
        "list_timeouts",
        "manage_role",
        "purge_messages",
        "pin_message",
        "set_member_nickname",
        "voice_mod",
        "lock_channel",
        "lockdown",
        "set_channel_permissions",
        "list_permissions",
        "manage_invites",
        "edit_server",
        "audit_log",
        "manage_emoji",
        "send_file",
        "send_meme",
        "send_media",
        "inbox_list",
        "inbox_act",
        # Status changes return confirmation so failures are visible to the
        # model. A follow-up must preserve the user's requested status.
        "set_activity",
        # more_tools hands the full catalog back and must get a turn to use it.
        "more_tools",
        "load_tools",
        # chess + usage return data the model needs a follow-up turn to react to.
        "chess_start",
        "chess_move",
        "chess_state",
        "chess_resign",
        "usage",
        "debug",
        "report",
    }
)

# ── unused leftover (full catalog ships every turn; do not gate on this) ──
# Kept so older tests and comments that name this set still import cleanly.
CHAT_CORE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "send_message",
        "no_response",
        "react",
        "typing",
        "wait",
        "web_search",
        "fetch_url",
        "see_image",
        "see_video",
        "send_media",
        "send_meme",
        "image_generator",
        "hd_image",
        "more_tools",
        "chess_start",
        "chess_move",
        "chess_state",
        "chess_resign",
        "usage",
        "debug",
        "report",
    }
)

# Tools that end the turn outright. Nothing after them runs, and there is no
# follow-up turn unless a RESULT tool shared the same batch.
TURN_ENDING_TOOL_NAMES: frozenset[str] = frozenset(
    {"send_message", "send_rich_message", "no_response", "sleep", "send_gif"}
)

# Visible replies that may run back to back in one model response, e.g. a
# short line and then a card. Anything else after a delivered reply is skipped.
REPLY_BURST_TOOL_NAMES: frozenset[str] = frozenset({"send_message", "send_rich_message"})

# Plugin tools that declared ``returns_result = True``. Plugin names cannot live
# in the static set above — they are discovered at import time — and without
# this every plugin tool got the "returns nothing" contract, so the dispatch
# loop ended the turn and the plugin's output was never read by the model.
# Populated by PluginManager on load.
_PLUGIN_RESULT_TOOL_NAMES: set[str] = set()


def set_plugin_result_tools(names: set[str] | frozenset[str] | None) -> None:
    """Register which plugin tools hand their output back to the model."""
    _PLUGIN_RESULT_TOOL_NAMES.clear()
    for name in names or ():
        text = str(name or "").strip()
        if text:
            _PLUGIN_RESULT_TOOL_NAMES.add(text)


def returns_result(name: str) -> bool:
    """Whether ``name`` hands its output back for a follow-up turn."""
    try:
        from maxwell_core.tools.registry import get_global_registry

        spec = get_global_registry().get(name)
        if spec is not None:
            return bool(spec.returns_result)
    except Exception:
        pass
    return name in RESULT_TOOL_NAMES or name in _PLUGIN_RESULT_TOOL_NAMES


def ends_turn(name: str) -> bool:
    """Whether ``name`` ends the turn, preferring its live registered contract."""
    try:
        from maxwell_core.tools.registry import get_global_registry
        from maxwell_core.tools.spec import CONTRACT_ENDING

        spec = get_global_registry().get(name)
        if spec is not None:
            return spec.contract == CONTRACT_ENDING
    except Exception:
        pass
    return name in TURN_ENDING_TOOL_NAMES


# One line per contract class, appended to the tool's description so the model
# reads it in the same place it reads the parameters. Kept short on purpose —
# this text is paid for on every single request, for every single tool.
_CONTRACT_RESULT = " [returns output]"
_CONTRACT_ENDING = " [ends the turn]"
_CONTRACT_SILENT = " [returns nothing]"


def result_contract(name: str) -> str:
    """The one-line result contract appended to `name`'s description."""
    if returns_result(name):
        return _CONTRACT_RESULT
    if ends_turn(name):
        return _CONTRACT_ENDING
    return _CONTRACT_SILENT


def contract_groups(names: list[str]) -> dict[str, list[str]]:
    """Split `names` into the three contract buckets, order preserved."""
    groups: dict[str, list[str]] = {"result": [], "ending": [], "silent": []}
    for name in names:
        if returns_result(name):
            groups["result"].append(name)
        elif ends_turn(name):
            groups["ending"].append(name)
        else:
            groups["silent"].append(name)
    return groups


# Optional reasoning key. Not injected into OpenAI tool schemas (providers
# reject extra required fields, and forcing it made every call fail closed).
# Recovery parsers still accept it when a model emits it in leaked text —
# see _recovery_properties and tool_registry.extract_reasoning.
REASONING_PARAM: dict[str, Any] = {
    "type": "string",
    "description": (
        "Why this call, one sentence, first argument. Plain text only."
    ),
}


def _declared_parameters(name: str) -> dict[str, Any]:
    """Schema the model was shown, not a stale process-wide catalog entry.

    Native publication calls the live tool's ``get_parameters``. Text recovery
    has to use that same declaration: a plugin parameter absent from
    ``TOOL_PARAMETERS`` is otherwise dropped, and the leaked call is posted
    as a visible reply.
    """
    spec = None
    try:
        from maxwell_core.tools.registry import get_global_registry

        spec = get_global_registry().get(name)
    except Exception:
        spec = None
    if spec is not None:
        getter = getattr(getattr(spec, "tool", None), "get_parameters", None)
        if callable(getter):
            try:
                declared = getter()
            except Exception:
                declared = None
            if isinstance(declared, dict):
                return declared
        cached = getattr(spec, "parameters", None)
        if isinstance(cached, dict) and cached:
            return cached
    catalog = TOOL_PARAMETERS.get(name)
    return catalog if isinstance(catalog, dict) else {}


def _recovery_properties(name: str) -> dict[str, Any]:
    """Declared tool params plus optional ``reasoning``.

    ``build_openai_tools`` no longer stamps ``reasoning`` onto schemas, but
    leaked text dialects still emit it. Recovery must accept that key without
    treating it as a required schema field.
    """
    raw = _declared_parameters(name).get("properties")
    props = dict(raw) if isinstance(raw, dict) else {}
    props.setdefault("reasoning", REASONING_PARAM)
    return props


def _canonical_schema(value: Any) -> Any:
    """Stable object/required ordering without reordering semantic arrays."""
    if isinstance(value, dict):
        canonical = {}
        for key in sorted(value, key=str):
            item = value[key]
            if (
                key == "required"
                and isinstance(item, (list, tuple))
                and all(isinstance(entry, str) for entry in item)
            ):
                item = sorted(set(item))
            canonical[key] = _canonical_schema(item)
        return canonical
    if isinstance(value, (list, tuple)):
        return [_canonical_schema(item) for item in value]
    return value


def build_openai_tools(
    tools: dict[str, Any],
    *,
    allowed_names: set[str] | None = None,
    disabled_names: set[str] | None = None,
    max_description_chars: int = 1024,
) -> list[dict[str, Any]]:
    """Build OpenAI ``tools`` payload from live tool instances.

    Every description gets its result contract appended (see
    result_contract) so the model knows, per tool, whether the output comes
    back to it. The contract is added AFTER the description is truncated, so
    a long description can never eat the part that changes the model's plan.
    """
    try:
        max_description_chars = max(1, int(max_description_chars))
    except (TypeError, ValueError, OverflowError):
        max_description_chars = 1024
    disabled = disabled_names or set()
    out: list[dict[str, Any]] = []
    for name in sorted(tools):
        tool = tools[name]
        if name in disabled:
            continue
        if allowed_names is not None and name not in allowed_names:
            continue
        try:
            desc = str(tool.get_description() or "").strip()
        except Exception:
            desc = name
        if len(desc) > max_description_chars:
            desc = desc[: max_description_chars - 1] + "…"
        desc = (desc or name) + result_contract(name)
        # A live declaration can update even a built-in tool's schema. The
        # process-wide catalog is only a fallback for legacy implementations.
        getter = getattr(tool, "get_parameters", None)
        try:
            declared = getter() if callable(getter) else None
        except Exception:
            declared = None
        if declared is None:
            declared = TOOL_PARAMETERS.get(name)
        if not isinstance(declared, dict) or declared.get("type") != "object":
            declared = {
                "type": "object",
                "properties": {},
                "additionalProperties": True,
            }
        params = dict(declared)
        raw_props = params.get("properties")
        props = dict(raw_props) if isinstance(raw_props, dict) else {}
        params["properties"] = props
        raw_required = params.get("required")
        required = (
            [r for r in raw_required if isinstance(r, str)]
            if isinstance(raw_required, (list, tuple))
            else []
        )
        params["required"] = required
        out.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": _canonical_schema(params),
                },
            }
        )
    return out


def _decode_tool_arguments(raw_args: Any) -> dict[str, Any]:
    """Decode the argument shapes used by OpenAI-compatible providers.

    Providers are not consistent here: most send a JSON object string, some
    send an object directly, and a few double-encode the object or append
    harmless trailing markup. Keep that tolerance in one place so every
    native tool call reaches dispatch with the same ``dict`` shape.
    """
    import json

    if isinstance(raw_args, dict):
        return dict(raw_args)
    if not isinstance(raw_args, str):
        return {}

    text = raw_args.strip().lstrip("\ufeff")
    if not text:
        return {}

    # Unwrap at most two layers. This handles both:
    #   arguments='{"content":"hi"}'
    #   arguments='"{\\"content\\": \\"hi\\"}"'
    # and provider wrappers such as {"arguments": {...}}.
    current: Any = text
    parsed_json = False
    for _ in range(3):
        if isinstance(current, dict):
            if len(current) == 1:
                for wrapper in ("arguments", "parameters"):
                    if wrapper in current and isinstance(current[wrapper], (dict, str)):
                        current = current[wrapper]
                        break
                else:
                    return dict(current)
            else:
                return dict(current)
            continue
        if not isinstance(current, str):
            return {"_": current} if parsed_json else {}
        candidate = current.strip()
        try:
            current = json.loads(candidate)
            parsed_json = True
            continue
        except (json.JSONDecodeError, TypeError, ValueError):
            # raw_decode accepts a valid JSON object followed by provider
            # garbage, which has appeared in a few OpenAI-compatible streams.
            try:
                current, _end = json.JSONDecoder().raw_decode(candidate)
                parsed_json = True
                continue
            except (json.JSONDecodeError, TypeError, ValueError):
                break

    if isinstance(current, dict):
        return dict(current)
    if parsed_json:
        # Preserve the previous compatibility shape for valid JSON scalars.
        return {"_": current}

    # Last-resort compatibility for providers that emit a simple
    # ``key=value`` string instead of JSON. This is intentionally limited to
    # the old fallback behavior; it is never used for valid JSON.
    args: dict[str, Any] = {}
    for part in text.split():
        if "=" in part:
            key, value = part.split("=", 1)
            args[key.strip()] = value.strip().strip("\"'")
    if args:
        return args
    return {"content": text}


def normalize_native_tool_calls(raw_calls: list | None) -> list[dict[str, Any]]:
    """Normalize provider tool_calls into {id, name, arguments: dict, raw}."""
    normalized: list[dict[str, Any]] = []
    for i, call in enumerate(raw_calls or []):
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = str(fn.get("name") or call.get("name") or "").strip()
        if not name:
            continue
        # Some providers use tool_ name prefixes
        if name.lower().startswith("tool_"):
            name = name[5:]
        raw_args = fn.get("arguments", call.get("arguments", {}))
        args = _decode_tool_arguments(raw_args)
        call_id = str(call.get("id") or f"call_{i}_{name}")
        normalized.append(
            {
                "id": call_id,
                "name": name,
                "arguments": args,
                "raw": call,
            }
        )
    return normalized


# ── text-form tool-call recovery ─────────────────────────────────────────
# Native `tools=` is the only dispatch protocol we ask for, but models still
# hand the call back as ORDINARY TEXT instead of a tool_calls entry. Every
# family does it in its own dialect:
#
#   GLM / Kimi     <tool_call>send_message
#                  <arg_key>content</arg_key><arg_value>hola</arg_value>
#   Qwen / vLLM    <function=send_message><parameter=content>hola</parameter>
#   DeepSeek DSML  <invoke name="send_message"><parameter name="content">…
#   gpt-oss        to=functions.send_message …{"content": "hola"}
#   bare JSON      {"name": "send_message", "arguments": {"content": "hola"}}
#
# Before this module the only handling was defensive scrubbing, and both of
# its outcomes were bad: a dialect the scrubber knew got deleted (the reply
# vanished and the turn went silent), and a dialect it did not know got
# posted to the channel verbatim — the user reading a raw parameter dump
# ("reasoning … content … reply true") instead of the message.
#
# Recovery beats scrubbing: parse the leaked markup back into a real tool
# call so it EXECUTES. send_message actually sends, shell actually runs, and
# whatever prose surrounded the markup survives as the leftover text.

_RECOVERY_MAX_CALLS = 8

_FENCE_RE = re.compile(r"```.*?(?:```|$)|~~~.*?(?:~~~|$)", re.DOTALL)

# One (key, value) pair inside a leaked call body, per dialect.
_PAIR_PATTERNS: tuple[re.Pattern, ...] = (
    # GLM-4.x / Kimi K2
    re.compile(
        r"<arg_key>\s*(.*?)\s*</arg_key>\s*<arg_value>(.*?)(?:</arg_value>|$)",
        re.DOTALL | re.IGNORECASE,
    ),
    # Qwen / vLLM "<parameter=key>"
    re.compile(
        r"<parameter\s*=\s*([A-Za-z_]\w*)\s*>(.*?)(?:</parameter\s*>|$)",
        re.DOTALL | re.IGNORECASE,
    ),
    # Anthropic-style and DeepSeek DSML '<…parameter name="key" …>'
    re.compile(
        r"<[^<>]*parameter[^<>]*\bname\s*=\s*[\"']([^\"']+)[\"'][^<>]*>"
        r"(.*?)(?:</[^<>]*parameter[^<>]*>|$)",
        re.DOTALL | re.IGNORECASE,
    ),
    # '<arg>key</arg>value</arg>'
    re.compile(
        r"<arg>\s*([A-Za-z_]\w*)\s*</arg>(.*?)(?:</arg>|$)",
        re.DOTALL | re.IGNORECASE,
    ),
)

_TOOL_CALL_BLOCK_RE = re.compile(
    r"<tool_call\b[^>]*>(.*?)(?:</tool_call\s*>|$)", re.DOTALL | re.IGNORECASE
)
_FUNCTION_EQ_RE = re.compile(
    r"<function\s*=\s*([A-Za-z_][\w.]*)\s*>(.*?)(?:</function\s*>|$)",
    re.DOTALL | re.IGNORECASE,
)
_INVOKE_RE = re.compile(
    r"<[^<>]*invoke\b[^<>]*\bname\s*=\s*[\"']([^\"']+)[\"'][^<>]*>"
    r"(.*?)(?:</[^<>]*invoke[^<>]*>|$)",
    re.DOTALL | re.IGNORECASE,
)
# gpt-oss / harmony. Kept deliberately flat: the obvious pattern (an optional
# repeated "<|token|>" prefix glued to the name) nests quantifiers and takes
# seconds to fail on a reply that is mostly pipes. The header before the name
# is walked back separately, over a bounded window, so the leftover text is
# not a stray "<|channel|>commentary".
_HARMONY_RE = re.compile(r"\bto\s*=\s*functions?\.([A-Za-z_]\w*)", re.IGNORECASE)
_HARMONY_LEAD_RE = re.compile(r"<\|[^|<>]{0,32}\|>[^<>|]{0,32}$")
_HARMONY_LEAD_WINDOW = 96


def _harmony_call_start(text: str, pos: int) -> int:
    """Start of the "<|start|>assistant<|channel|>commentary " header at pos."""
    start = pos
    for _ in range(6):
        window = max(0, start - _HARMONY_LEAD_WINDOW)
        match = _HARMONY_LEAD_RE.search(text, window, start)
        if match is None or match.end() != start:
            break
        start = match.start()
    return start


# "send_message<arg>content</arg>hola</arg>" — a bare tool name glued to
# <arg> pairs, with no wrapper tag to find it by. Built per known-name set.
_BARE_ARG_BODY = r"((?:<arg>\s*[A-Za-z_]\w*\s*</arg>.*?</arg>)+)"
_bare_arg_cache: dict[frozenset, re.Pattern] = {}


def _bare_arg_call_re(names: frozenset) -> re.Pattern:
    cached = _bare_arg_cache.get(names)
    if cached is None:
        alt = (
            "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
            or r"(?!x)x"
        )
        cached = re.compile(
            rf"(?<![A-Za-z0-9_])({alt})\s*{_BARE_ARG_BODY}",
            re.DOTALL | re.IGNORECASE,
        )
        _bare_arg_cache[names] = cached
    return cached


_NAME_ATTR_RE = re.compile(r"""\bname\s*=\s*['"]([^'"]+)['"]""", re.IGNORECASE)
_BARE_NAME_LINE_RE = re.compile(r"^\s*([A-Za-z_][\w.]*)\s*$")
# `type` is first on OpenAI-shaped dumps (`{"type":"function","name":…}` /
# `{"type":"function","function":{…}}`). Still decoded by _args_from_json_obj,
# which ignores objects that have no tool name.
_JSON_OPEN_RE = re.compile(
    r'\{\s*"(?:name|tool|tool_name|function|type)"\s*:',
    re.IGNORECASE,
)
_JSON_FENCE_LANGS = frozenset({"", "json", "jsonc", "json5"})


def _fenced_spans(text: str) -> list[tuple[int, int]]:
    """Character ranges covered by fenced code blocks (never tool calls)."""
    return [(m.start(), m.end()) for m in _FENCE_RE.finditer(text)]


def _inside(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in spans)


def _json_only_fence_span(
    text: str, json_start: int, json_end: int, fences: list[tuple[int, int]]
) -> tuple[int, int] | None:
    """Fence span if this JSON object is the entire fenced body.

    Models (Grok especially) wrap a real tool-call JSON object in `````json``.
    Skipping that fence left the sanitizer to strip the object and post an
    empty `````json`` block to Discord. XML/tool markup inside a fence is
    still ignored — only a fence whose body is exactly one tool JSON counts.
    """
    json_body = text[json_start:json_end].strip()
    if not json_body:
        return None
    for fence_start, fence_end in fences:
        if not (fence_start <= json_start and json_end <= fence_end):
            continue
        block = text[fence_start:fence_end]
        if block.startswith("```"):
            mark = "```"
        elif block.startswith("~~~"):
            mark = "~~~"
        else:
            continue
        rest = block[len(mark) :]
        if rest.endswith(mark):
            rest = rest[: -len(mark)]
        lang, sep, body = rest.partition("\n")
        if not sep:
            body = lang
            lang = ""
            stripped = body.lstrip()
            lowered = stripped.lower()
            for prefix in ("jsonc", "json5", "json"):
                if lowered.startswith(prefix):
                    after = stripped[len(prefix) :].lstrip()
                    if after.startswith("{"):
                        lang = prefix
                        body = after
                    break
        if lang.strip().lower() not in _JSON_FENCE_LANGS:
            return None
        if body.strip() != json_body:
            return None
        return fence_start, fence_end
    return None


def _clean_tool_name(name: str) -> str:
    """Strip the wrappers providers put around a function name."""
    cleaned = str(name or "").strip().strip("\"'")
    for prefix in ("functions.", "tool_", "tools.", "namespace."):
        if cleaned.lower().startswith(prefix):
            cleaned = cleaned[len(prefix) :]
    # Some provider templates namespace the registry ("default.send_message",
    # "atem:send_message"); the tool registry never contains "." or ":".
    if "." in cleaned or ":" in cleaned:
        cleaned = re.split(r"[.:]", cleaned)[-1]
    return cleaned.strip()


def _balanced_json_object(text: str, start: int) -> tuple[Any, int] | None:
    """Parse the JSON object beginning at ``start``; return (value, end)."""
    import json

    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : i + 1]), i + 1
                except (ValueError, TypeError):
                    return None
    return None


def _args_from_json_obj(obj: Any) -> tuple[str, dict[str, Any]] | None:
    """Pull (name, arguments) out of a decoded tool-call JSON object."""
    if not isinstance(obj, dict):
        return None
    lowered = {str(k).lower(): v for k, v in obj.items()}
    if isinstance(lowered.get("function"), dict):
        inner = _args_from_json_obj(lowered["function"])
        if inner:
            return inner
    name = ""
    for key in ("name", "tool", "tool_name", "function"):
        value = lowered.get(key)
        if isinstance(value, str) and value.strip():
            name = value
            break
    if not name:
        return None
    args: Any = {}
    for key in ("arguments", "parameters", "args", "input"):
        if key in lowered:
            args = lowered[key]
            break
    if isinstance(args, str):
        args = _decode_tool_arguments(args)
    if not isinstance(args, dict):
        args = {}
    return _clean_tool_name(name), dict(args)


def _pairs_from_body(body: str, name: str) -> dict[str, Any]:
    """Decode one leaked call body into an arguments dict.

    Dialects are tried in order and the FIRST one that yields any pair wins,
    so a body carrying both ``<arg_key>`` pairs and stray angle brackets in a
    value does not get shredded by the looser patterns below it.
    """
    for pattern in _PAIR_PATTERNS:
        found = pattern.findall(body)
        if found:
            return {
                str(key).strip(): value.strip()
                for key, value in found
                if str(key).strip()
            }
    match = _JSON_OPEN_RE.search(body) or re.search(r"\{", body)
    if match:
        parsed = _balanced_json_object(body, match.start())
        if parsed is not None:
            decoded = _args_from_json_obj(parsed[0])
            if decoded:
                return decoded[1]
            if isinstance(parsed[0], dict):
                return dict(parsed[0])
    # Last dialect: the tool's own parameter names used as XML tags,
    # e.g. "<content>hola</content>". Only names the schema declares are
    # accepted (plus optional reasoning), so prose in angle brackets cannot
    # invent an argument.
    props = _recovery_properties(name)
    args: dict[str, Any] = {}
    for key in props:
        tag = re.search(
            rf"<{re.escape(key)}\s*>(.*?)(?:</{re.escape(key)}\s*>|$)",
            body,
            re.DOTALL | re.IGNORECASE,
        )
        if tag:
            args[key] = tag.group(1).strip()
    return args


# The Python-call dialect: ``send_message(reasoning=…, content=…)``. Models
# emit it constantly, nothing recovered it, so the whole parameter dump landed
# in the channel as the visible reply.
#
# Two things make it awkward, and both show up in every real example:
#   * values are unquoted and full of commas — "content=quedó santo pa, ya
#     tenés el aura" is ONE value, so splitting on commas truncates the reply
#     mid-sentence;
#   * keys repeat — the model likes to restate `reasoning` after `content`.
# So a comma only ends a value when a DECLARED parameter name and `=` follow
# it, and the first occurrence of a key wins.
_PAREN_ARG_KEY_RE = re.compile(r"([A-Za-z_]\w*)\s*=")
_paren_call_cache: dict[frozenset, re.Pattern] = {}


def _paren_call_re(names: frozenset) -> re.Pattern:
    cached = _paren_call_cache.get(names)
    if cached is None:
        alt = (
            "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
            or r"(?!x)x"
        )
        # The name must open the call and be followed immediately by
        # "key=", so ordinary prose containing "(" never matches.
        cached = re.compile(
            rf"(?<![A-Za-z0-9_])({alt})\s*\(\s*(?=[A-Za-z_]\w*\s*=)",
            re.IGNORECASE,
        )
        _paren_call_cache[names] = cached
    return cached


# ":)", ";-)", "=)" and friends. A smiley inside a value is not a closing
# paren, and Maxwell's rooms are full of them — without this, "content=mira
# esto :) jaja" gets cut to "mira esto :".
_EMOTICON_CLOSE_RE = re.compile(r"[:;=xX8]-?\)$")


def _quoted_argument_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    for match in re.finditer(r"=\s*(['\"])", text):
        if _inside(match.start(), spans):
            continue
        start = match.end() - 1
        quote = match.group(1)
        escaped = False
        end = len(text)
        for i in range(start + 1, len(text)):
            ch = text[i]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                end = i + 1
                break
        spans.append((start, end))
    return spans


def _balanced_paren_end(text: str, start: int) -> int:
    """Index just past the ``)`` closing the ``(`` at ``start``.

    Falls back to the end of the text when the model never closed it, which
    is better than dropping the call and posting the dump.
    """
    depth = 0
    quoted = _quoted_argument_spans(text)
    for i in range(start, len(text)):
        if _inside(i, quoted):
            continue
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            if _EMOTICON_CLOSE_RE.search(text[max(0, i - 2) : i + 1]):
                continue
            depth -= 1
            if depth == 0:
                return i + 1
    return len(text)


def _strip_wrapping_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _pairs_from_paren_body(interior: str, name: str) -> dict[str, Any]:
    """Split ``key=value, key=value`` where values may contain commas."""
    props = _recovery_properties(name)
    quoted = _quoted_argument_spans(interior)
    marks: list[tuple[int, int, str]] = []
    for match in _PAREN_ARG_KEY_RE.finditer(interior):
        if _inside(match.start(), quoted):
            continue
        key = match.group(1)
        if key not in props:
            continue
        before = interior[: match.start()].rstrip()
        # A key only starts a new argument at the very front or right after
        # the comma that ended the previous one. Anything else is a "x=y"
        # that happens to live inside a value.
        if before and not before.endswith(","):
            continue
        marks.append((match.start(), match.end(), key))
    args: dict[str, Any] = {}
    for index, (_start, value_at, key) in enumerate(marks):
        end = marks[index + 1][0] if index + 1 < len(marks) else len(interior)
        value = interior[value_at:end].strip().rstrip(",").strip()
        # First occurrence wins: the trailing repeat is the model echoing
        # itself, and the leading one is what it actually reasoned with.
        if key not in args:
            args[key] = _strip_wrapping_quotes(value)
    return args


def _coerce_args(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Cast string values to the JSON types the schema declares.

    A recovered call arrives as text, so ``reply`` is the string ``"true"``
    and ``max_results`` is ``"5"``. Tools take those through kwargs, where a
    non-empty string is truthy — ``reply="false"`` would Discord-reply.
    """
    raw = _declared_parameters(name).get("properties")
    props = dict(raw) if isinstance(raw, dict) else {}
    out: dict[str, Any] = {}
    for key, value in args.items():
        declared = props.get(key)
        kind = str((declared or {}).get("type") or "")
        if not isinstance(value, str) or not kind:
            out[key] = value
            continue
        text = value.strip()
        if kind == "boolean":
            lowered = text.lower()
            if lowered in {"true", "yes", "1", "on"}:
                out[key] = True
                continue
            if lowered in {"false", "no", "0", "off"}:
                out[key] = False
                continue
        elif kind in {"integer", "number"}:
            try:
                out[key] = int(text) if kind == "integer" else float(text)
                continue
            except (TypeError, ValueError):
                pass
        out[key] = value
    return out


# Keys of a leaked send_message whose tags were eaten before we saw the text
# (a markdown renderer, a scrubber, a client that swallows angle brackets),
# leaving a bare "key\nvalue" ladder as the visible reply.
_TAGLESS_KEYS = ("reasoning", "content", "reply", "reply_to")


def _recover_tagless_kv(text: str) -> tuple[str, dict[str, Any]] | None:
    """Recover a send_message whose markup was stripped down to key lines.

    Deliberately narrow: the text must OPEN on a bare parameter-name line and
    carry at least two of them including ``content``. A real reply that opens
    with a line reading only "reasoning" and later a line reading only
    "content" is not a thing anyone types.
    """
    lines = str(text or "").split("\n")
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    if first is None or lines[first].strip().lower() not in _TAGLESS_KEYS:
        return None
    args: dict[str, list[str]] = {}
    current: str | None = None
    for line in lines[first:]:
        key = line.strip().lower()
        if key in _TAGLESS_KEYS and key not in args:
            current = key
            args[current] = []
            continue
        if current is None:
            return None
        args[current].append(line)
    if len(args) < 2 or "content" not in args:
        return None
    joined = {key: "\n".join(value).strip() for key, value in args.items()}
    if not joined.get("content"):
        return None
    return "send_message", joined


def _iter_gated(pattern: re.Pattern, text: str, lowered: str, marker: str):
    """Run ``pattern`` only when a cheap literal marker is present."""
    if marker not in lowered:
        return ()
    return pattern.finditer(text)


def recover_text_tool_calls(
    text: str, known_names: Any = None
) -> tuple[list[dict[str, Any]], str]:
    """Parse tool calls a model wrote as visible text.

    Returns ``(raw_calls, leftover_text)``. ``raw_calls`` are in the provider's
    own ``tool_calls`` shape, so callers can feed them straight into the same
    dispatch path a native call takes. ``leftover_text`` is the response with
    the recovered markup removed — the prose the model wrote around the call.

    Only names in ``known_names`` are recovered. XML/tool markup inside a
    fenced code block is skipped (quoting syntax is not a call). A fence
    whose body is exactly one tool-call JSON object is recovered — Grok
    wraps real calls in ``json`` fences, and skipping those left Discord
    an empty fence after the sanitizer ate the object.
    """
    import json

    raw = str(text or "")
    if not raw.strip():
        return [], raw
    allowed = (
        {str(n).lower() for n in known_names} if known_names is not None else None
    )
    # Recovery runs on every reply the provider did not attach tool_calls to —
    # which is most of them. Cheap substring gates keep an ordinary chat
    # message from paying for six regex scans it can never match.
    lowered = raw.lower()
    fences = _fenced_spans(raw) if "```" in raw or "~~~" in raw else []

    found: list[tuple[int, int, str, dict[str, Any]]] = []

    def _add(start: int, end: int, name: str, args: dict[str, Any]) -> None:
        name = _clean_tool_name(name)
        if not name or _inside(start, fences):
            return
        if allowed is not None and name.lower() not in allowed:
            return
        found.append((start, end, name, args))

    for match in _iter_gated(_TOOL_CALL_BLOCK_RE, raw, lowered, "<tool_call"):
        body = match.group(1)
        name_attr = _NAME_ATTR_RE.search(match.group(0)[: match.group(0).find(">") + 1])
        name = name_attr.group(1) if name_attr else ""
        if not name:
            # "<tool_call>send_message\n<arg_key>…" — the name is whatever
            # leads the body, before the first tag or line break. Both the
            # newline-separated and the glued form show up in the wild.
            lead = re.split(r"[<\n]", body.lstrip(), maxsplit=1)[0]
            bare = _BARE_NAME_LINE_RE.match(lead)
            name = bare.group(1) if bare else ""
        if not name:
            json_match = _JSON_OPEN_RE.search(body)
            parsed = (
                _balanced_json_object(body, json_match.start()) if json_match else None
            )
            decoded = _args_from_json_obj(parsed[0]) if parsed else None
            if decoded:
                _add(match.start(), match.end(), decoded[0], decoded[1])
            continue
        _add(
            match.start(),
            match.end(),
            name,
            _pairs_from_body(body, _clean_tool_name(name)),
        )

    for pattern, marker in ((_FUNCTION_EQ_RE, "<function"), (_INVOKE_RE, "invoke")):
        for match in _iter_gated(pattern, raw, lowered, marker):
            name = _clean_tool_name(match.group(1))
            _add(
                match.start(), match.end(), name, _pairs_from_body(match.group(2), name)
            )

    if allowed and "<arg>" in lowered:
        for match in _bare_arg_call_re(frozenset(allowed)).finditer(raw):
            name = _clean_tool_name(match.group(1))
            _add(
                match.start(), match.end(), name, _pairs_from_body(match.group(2), name)
            )

    # send_message(reasoning=…, content=…) — a call written as a Python call.
    if allowed and "(" in raw and "=" in raw:
        for match in _paren_call_re(frozenset(allowed)).finditer(raw):
            name = _clean_tool_name(match.group(1))
            open_paren = raw.find("(", match.end(1))
            if open_paren == -1:
                continue
            end = _balanced_paren_end(raw, open_paren)
            interior = raw[
                open_paren + 1 : end - 1 if raw[end - 1 : end] == ")" else end
            ]
            args = _pairs_from_paren_body(interior, name)
            if args:
                _add(match.start(), end, name, args)

    for match in _iter_gated(_HARMONY_RE, raw, lowered, "functions."):
        name = _clean_tool_name(match.group(1))
        brace = raw.find("{", match.end())
        parsed = _balanced_json_object(raw, brace) if brace != -1 else None
        if parsed is None:
            continue
        args = parsed[0] if isinstance(parsed[0], dict) else {}
        decoded = _args_from_json_obj(args)
        _add(
            _harmony_call_start(raw, match.start()),
            parsed[1],
            name,
            decoded[1] if decoded else dict(args),
        )

    for match in _JSON_OPEN_RE.finditer(raw):
        parsed = _balanced_json_object(raw, match.start())
        if parsed is None:
            continue
        decoded = _args_from_json_obj(parsed[0])
        if not decoded:
            continue
        start, end = match.start(), parsed[1]
        wrapped = _json_only_fence_span(raw, start, end, fences)
        if wrapped:
            name = _clean_tool_name(decoded[0])
            if name and (allowed is None or name.lower() in allowed):
                found.append((wrapped[0], wrapped[1], name, decoded[1]))
            continue
        _add(start, end, decoded[0], decoded[1])

    # Drop overlaps (a <tool_call> wrapper and the JSON inside it both match),
    # keeping the outermost span so the wrapper is removed from the text too.
    found.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    kept: list[tuple[int, int, str, dict[str, Any]]] = []
    for span in found:
        if any(not (span[1] <= k[0] or span[0] >= k[1]) for k in kept):
            continue
        kept.append(span)
        if len(kept) >= _RECOVERY_MAX_CALLS:
            break
    kept.sort(key=lambda item: item[0])

    if not kept:
        tagless = _recover_tagless_kv(raw)
        if tagless is None:
            return [], raw
        name, args = tagless
        if allowed is not None and name.lower() not in allowed:
            return [], raw
        kept = [(0, len(raw), name, args)]

    leftover = raw
    for start, end, _name, _args in reversed(kept):
        leftover = leftover[:start] + leftover[end:]
    leftover = re.sub(r"\n{3,}", "\n\n", leftover).strip()

    calls: list[dict[str, Any]] = []
    for i, (_start, _end, name, args) in enumerate(kept):
        calls.append(
            {
                "id": f"recovered_{i}_{name}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(_coerce_args(name, args)),
                },
            }
        )
    return calls, leftover


# Tool output is complete by default. Explicit callers may still choose a
# round budget, but results inside a retained round are never clipped.
TOOL_TAIL_MAX_MESSAGES = 0
TOOL_TAIL_MAX_CHARS = 0


def message_chars(message: dict) -> int:
    """Prompt size of one chat message, tool_calls included.

    An assistant turn replayed in a tool loop carries its arguments (a
    create_site body, a shell script, a long send_message) and those are real
    prompt tokens — counting only ``content`` leaves a budget blind to the
    heaviest messages in the conversation.
    """
    extra = 0
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function")
        if isinstance(fn, dict):
            extra += len(str(fn.get("name") or "")) + len(
                str(fn.get("arguments") or "")
            )
    content = message.get("content", "")
    if isinstance(content, str):
        return len(content) + extra
    if isinstance(content, list):
        return (
            sum(
                len(str(part.get("text", "")))
                for part in content
                if isinstance(part, dict)
            )
            + extra
        )
    return len(str(content or "")) + extra


def tool_tail_groups(tail: list[dict]) -> list[list[dict]]:
    """Split a tool-loop tail into (assistant, tool, tool, ...) rounds.

    A ``role: "tool"`` message is only valid while the assistant message that
    emitted its ``tool_call_id`` is still present, so grouping is what makes
    trimming safe.
    """
    groups: list[list[dict]] = []
    for msg in tail:
        if msg.get("role") == "tool" and groups:
            groups[-1].append(msg)
        else:
            groups.append([msg])
    return groups


def trim_tool_tail(
    tail: list[dict],
    *,
    max_messages: int = TOOL_TAIL_MAX_MESSAGES,
    max_chars: int = TOOL_TAIL_MAX_CHARS,
) -> list[dict]:
    """Preserve the tail unless a caller explicitly requests a round budget.

    Never slices mid-round: a plain ``tail[-24:]`` can cut an assistant message
    away from the ``role: "tool"`` replies carrying its tool_call_ids, which
    OpenAI-compatible providers reject with a 400 ("tool_call_id not found").
    Whole rounds are dropped instead, and the newest round always survives so
    the model still sees what it just ran.
    """
    if max_messages <= 0 and max_chars <= 0:
        return list(tail)
    groups = tool_tail_groups(tail)
    used = sum(message_chars(m) for m in tail)
    count = len(tail)
    while len(groups) > 1 and (
        (max_messages > 0 and count > max_messages)
        or (max_chars > 0 and used > max_chars)
    ):
        dropped = groups.pop(0)
        count -= len(dropped)
        used -= sum(message_chars(m) for m in dropped)
    return [msg for group in groups for msg in group]


# Site tools carry the page itself in arguments. Replacing that with
# ``[large content omitted, N chars]`` made the follow-up model write the
# placeholder onto the live site. Keep the real HTML for these.
KEEP_FULL_TOOL_ARGS: frozenset[str] = frozenset(
    {
        "create_site",
        "edit_site",
        "site_server",
    }
)


def elide_tool_calls_for_history(
    tool_calls: list[dict],
    *,
    heavy_keys: tuple[str, ...] = ("body", "content", "code", "html", "data"),
    max_chars: int = 2000,
) -> list[dict]:
    """Copy tool_calls with huge argument strings elided for context budget.

    Site-building tools are left intact: the next turn needs the real HTML
    to keep editing, and an omitted-placeholder looks like page content.
    """
    import copy
    import json

    out = copy.deepcopy(tool_calls or [])
    for call in out:
        fn = call.get("function")
        name = ""
        if isinstance(fn, dict):
            name = str(fn.get("name") or "")
        elif isinstance(call.get("name"), str):
            name = call["name"]
        if name in KEEP_FULL_TOOL_ARGS:
            continue
        if not isinstance(fn, dict):
            continue
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                if len(raw_args) > max_chars:
                    fn["arguments"] = json.dumps(
                        {"_elided": f"[large arguments omitted, {len(raw_args)} chars]"}
                    )
                continue
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            continue
        if not isinstance(args, dict):
            continue
        changed = False
        for key in heavy_keys:
            val = args.get(key)
            if isinstance(val, str) and len(val) > max_chars:
                args[key] = f"[large {key} omitted, {len(val)} chars]"
                changed = True
        if changed:
            fn["arguments"] = json.dumps(args, ensure_ascii=False)
    return out

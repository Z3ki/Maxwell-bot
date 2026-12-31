"""Historical tool names shared by the dashboard and native tool contracts.

Keep the persisted dashboard order stable when plugin discovery is unavailable.
New plugin names and result contracts come from the live registry.
"""

LEGACY_TOOL_NAMES = (
    "image_generator", "hd_image", "change_presence", "set_activity",
    "react", "edit_message", "delete_message", "create_poll", "create_invite",
    "bot_invite_url", "lookup_user", "search_messages", "set_nickname",
    "forward_message", "typing", "list_servers", "list_admin_servers",
    "list_channels", "list_roles", "list_members", "leave_server",
    "create_category", "create_channel", "edit_category", "edit_channel",
    "move_channel", "clone_channel", "sync_channel", "delete_channel",
    "kick_member", "ban_member", "unban_member", "softban_member", "list_bans",
    "timeout_member", "list_timeouts", "manage_role", "purge_messages", "pin_message",
    "set_member_nickname", "voice_mod", "lock_channel", "lockdown",
    "set_channel_permissions", "list_permissions", "manage_invites",
    "edit_server", "audit_log", "manage_emoji", "change_avatar",
    "create_site", "edit_site", "delete_site", "site_server", "list_sites",
    "host_file", "site_guide", "site_test", "create_thread", "thread_control",
    "web_search", "no_response", "shell", "fetch_url", "see_image", "see_video",
    "send_file", "send_message", "send_meme", "send_media", "inbox_list", "inbox_act",
    "sleep", "clear_sleep", "wait", "more_tools",
    "chess_start", "chess_move", "chess_state", "chess_resign",
    "manage_plugin", "usage", "debug", "report", "github_repo",
)

# The historical result contract also covers two names outside the fallback
# catalog. github_repo publishes its contract through the plugin registry.
RESULT_TOOL_NAMES = frozenset(LEGACY_TOOL_NAMES).difference(
    {"wait", "no_response", "send_message", "github_repo", "typing", "sleep"}
).union({"list_expressions", "load_tools"})

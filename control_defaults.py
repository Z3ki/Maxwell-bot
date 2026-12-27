"""Shared control defaults for Maxwell Bot.

Single source of truth for DEFAULT_CONTROL, KNOWN_TOOLS, and parse_bool.
Both bot.py and api_server.py import from here so config ranges never drift.
"""

HISTORY_DEFAULT_MIGRATION = "_history_default_50_migration"


def migrate_history_default(control: dict) -> bool:
    """Record the one-time migration and return whether a write is needed."""
    if HISTORY_DEFAULT_MIGRATION in control:
        return False
    changes = []
    if type(control.get("memory_history_messages")) is int and control["memory_history_messages"] == 40:
        control["memory_history_messages"] = 50
        changes.append({"key": "memory_history_messages", "from": 40, "to": 50})
    control[HISTORY_DEFAULT_MIGRATION] = {"changes": changes}
    return True


def parse_bool(value, default: bool = False) -> bool:
    """Parse persisted/env booleans. bool("false") is True because Python is an asshole."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def parse_int(value, default):
    """Parse a persisted integer setting; integral values only.

    Accepts ints, integral floats (30.0) and strings holding either ("30",
    " 30.0 "), so a number typed into the dashboard survives a reload. A
    non-integral value (30.5, "30.5"), inf/nan, or anything unparseable
    returns ``default`` instead of being truncated.
    """
    if isinstance(value, int):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            pass
        try:
            value = float(text)
        except ValueError:
            return default
    if isinstance(value, float):
        return int(value) if value.is_integer() else default
    return default


def audio_input_enabled(owner) -> bool:
    """Whether audio bytes should reach the model.

    ``ENABLE_AUDIO_INPUT=false`` is a hard off. Dashboard ``process_audio``
    can still mute audio when the env switch is on.
    """
    cfg = getattr(owner, "config", None)
    if cfg is not None and not parse_bool(
        getattr(cfg, "ENABLE_AUDIO_INPUT", True), True
    ):
        return False
    control = getattr(owner, "_control", None) or {}
    if isinstance(control, dict) and "process_audio" in control:
        return parse_bool(control.get("process_audio"), False)
    if cfg is None:
        return False
    return parse_bool(getattr(cfg, "ENABLE_AUDIO_INPUT", False), False)


# Canonical DEFAULT_CONTROL — both bot and API import this.
# If you change a value here, it changes everywhere. That's the point.


def _safe_object(value):
    return value if isinstance(value, dict) else {}


def _coerce_int(value, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def sanitize_control(control):
    control = _safe_object(control)
    out = {
        k: v
        for k, v in control.items()
        if k not in DEFAULT_CONTROL and k not in DEAD_CONTROL_KEYS
    }
    out.update(DEFAULT_CONTROL)
    # This setting was retired when site creation stopped using a per-user
    # quota. Drop it even when it is present in an older control.json.
    out.pop("create_site_quota_per_user", None)
    for key, default in DEFAULT_CONTROL.items():
        value = control.get(key, default)
        if isinstance(default, bool):
            out[key] = parse_bool(value, default)
        elif isinstance(default, int):
            # Accept "30", 30.0 and "30.0" alike. These two keys reject
            # non-integral values instead of truncating them; the bot's load
            # and the dashboard write must agree on what a value means.
            if key in {"max_response_chars", "live_max_output_tokens"}:
                out[key] = parse_int(value, default)
            else:
                try:
                    out[key] = int(float(value))
                except (TypeError, ValueError, OverflowError):
                    out[key] = default
        elif isinstance(default, float):
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                out[key] = default
        elif isinstance(default, dict):
            # {guild_id: channel_id} maps (guild_solo_channel). Ids only, so a
            # hand-edited control.json cannot smuggle anything into the gate.
            if key == "guild_disabled_capabilities":
                allowed = set(GUILD_CAPABILITIES)
                out[key] = (
                    {
                        str(guild_id).strip(): sorted(
                            {
                                str(group).strip()
                                for group in groups
                                if str(group).strip() in allowed
                            }
                        )
                        for guild_id, groups in value.items()
                        if str(guild_id).strip().isdigit() and isinstance(groups, list)
                    }
                    if isinstance(value, dict)
                    else {}
                )
            elif key == "guild_plugin_overrides":
                out[key] = (
                    {
                        str(guild_id).strip(): {
                            str(plugin_id).strip(): enabled
                            for plugin_id, enabled in plugins.items()
                            if str(plugin_id).strip().isidentifier()
                            and type(enabled) is bool
                        }
                        for guild_id, plugins in value.items()
                        if str(guild_id).strip().isdigit()
                        and isinstance(plugins, dict)
                    }
                    if isinstance(value, dict)
                    else {}
                )
            else:
                out[key] = (
                    {
                        str(k).strip(): str(v).strip()
                        for k, v in value.items()
                        if str(k).strip().isdigit() and str(v).strip().isdigit()
                    }
                    if isinstance(value, dict)
                    else {}
                )
        elif isinstance(default, list):
            if isinstance(value, list):
                items = [str(x).strip()[:64] for x in value if str(x).strip()]
                out[key] = (
                    [x for x in items if x in KNOWN_TOOLS]
                    if key == "disabled_tools"
                    else items[:500]
                )
            else:
                out[key] = []
        else:
            out[key] = value
    out["per_user_cooldown_seconds"] = max(
        0, min(out["per_user_cooldown_seconds"], 3600)
    )
    out["bot_ping_cooldown_seconds"] = max(
        0.0, min(float(out.get("bot_ping_cooldown_seconds") or 0), 3600.0)
    )
    out["bot_ping_max_per_bot"] = max(
        0, min(_coerce_int(out.get("bot_ping_max_per_bot"), 5), 1000)
    )
    out["bot_ping_window_seconds"] = max(
        10, min(_coerce_int(out.get("bot_ping_window_seconds"), 600), 86400)
    )
    # 0 = sites never expire; otherwise a year is the ceiling.
    out["site_ttl_hours"] = max(0, min(_coerce_int(out.get("site_ttl_hours"), 24), 8760))
    out["max_image_size_mb"] = max(1, min(out["max_image_size_mb"], 25))
    out["ai_timeout_seconds"] = max(10, min(out["ai_timeout_seconds"], 14400))
    out["live_turn_timeout_seconds"] = max(1, min(out["live_turn_timeout_seconds"], 14400))
    # Subagent whole-job budget: 1 min to 4 h, same ceiling provider_limits uses.
    out["task_workers_timeout_seconds"] = max(
        60,
        min(
            _coerce_int(
                out.get("task_workers_timeout_seconds"),
                DEFAULT_CONTROL.get("task_workers_timeout_seconds", 7200),
            ),
            14400,
        ),
    )
    out["inbound_retry_attempts"] = max(1, min(out["inbound_retry_attempts"], 5))
    out["inbound_retry_delay_seconds"] = max(1, min(out["inbound_retry_delay_seconds"], 300))
    out["gap_recovery_max_messages"] = max(0, min(out["gap_recovery_max_messages"], 100))
    out["tool_iteration_timeout_seconds"] = max(
        60,
        min(_coerce_int(out.get("tool_iteration_timeout_seconds"), 3600), 14400),
    )
    # X: the same clamps the bot applies in _load_control, so the dashboard
    # cannot show a value the bot would quietly refuse.
    out["x_posts_per_hour"] = max(
        0, min(_coerce_int(out.get("x_posts_per_hour"), 8), 100)
    )
    out["x_cache_seconds"] = max(
        0, min(_coerce_int(out.get("x_cache_seconds"), 60), 3600)
    )
    out["x_mention_poll_seconds"] = max(
        60, min(_coerce_int(out.get("x_mention_poll_seconds"), 300), 3600)
    )
    # History budgets. Clamped so a fat-fingered dashboard value can't zero
    # the prompt context or ask SQLite for half a million rows per turn.
    out["memory_history_messages"] = max(0, min(out["memory_history_messages"], 2000))
    out["memory_context_budget"] = max(1000, min(out["memory_context_budget"], 500000))
    # The bot's _load_control is the source of truth for these two; parse
    # the submitted value the same way it does so the dashboard never shows
    # a number the bot would run differently.
    out["tool_history_messages"] = max(
        0,
        min(
            parse_int(
                control.get(
                    "tool_history_messages",
                    DEFAULT_CONTROL.get("tool_history_messages", 10),
                )
                or 0,
                0,
            ),
            30,
        ),
    )
    default_budget = DEFAULT_CONTROL.get("prompt_context_budget", 96000)
    out["prompt_context_budget"] = max(
        10000,
        min(
            parse_int(
                control.get("prompt_context_budget", default_budget)
                or default_budget,
                default_budget,
            ),
            2000000,
        ),
    )
    out["message_quota_limit"] = max(
        1,
        min(
            _coerce_int(
                out.get("message_quota_limit"),
                DEFAULT_CONTROL["message_quota_limit"],
            ),
            100_000,
        ),
    )
    out["message_quota_window_seconds"] = max(
        60,
        min(
            _coerce_int(
                out.get("message_quota_window_seconds"),
                DEFAULT_CONTROL["message_quota_window_seconds"],
            ),
            7 * 24 * 3600,
        ),
    )
    out["live_max_output_tokens"] = max(
        256, min(_coerce_int(out.get("live_max_output_tokens"), 4096), 32768)
    )
    out["max_tool_iterations"] = max(0, min(out["max_tool_iterations"], 100))
    out["max_response_chars"] = max(80, min(out["max_response_chars"], 8000))
    out["base_personality"] = DEFAULT_CONTROL["base_personality"]
    for dead_key in DEAD_CONTROL_KEYS:
        out.pop(dead_key, None)
    for key in [name for name in out if str(name).startswith("vc_")]:
        out.pop(key, None)
    return out


DEFAULT_CONTROL = {
    "bot_enabled": True,
    # Off until bot_control.json turns it on. A saved true is enforced.
    "message_quota_enabled": False,
    "message_quota_limit": 150,
    "message_quota_window_seconds": 5 * 60 * 60,
    "log_messages": False,
    "error_replies": True,
    # When True, the apology posted on a failed turn carries a short,
    # secret-redacted line of the ACTUAL exception (type + message) instead of
    # a bare "Sorry, please try again." Operators could only see the real cause
    # by tailing pm2 logs, which meant every user report was "it just said
    # sorry". Turn off if you don't want internals visible in a channel.
    "error_details": True,
    "typing_indicator": True,
    "store_memory": True,
    # ─── repetition guards ──────────────────────────────────────────────
    # Collapse repetition inside a single reply before it is sent: laugh runs
    # ("jajajajajaja" -> "ja"), doubled words, a sentence said twice, a phrase
    # repeated. Never touches fenced code. `response_guard` has done this since
    # it was written; until now nothing called it.
    "scrub_repetitions": True,
    # The other half: tell him when he has opened several messages running with
    # the same phrase. No single message is wrong, so nothing downstream can
    # catch it, and the model reads its own last reply as evidence of what it
    # sounds like and does it again.
    "self_repetition_note_enabled": True,
    "emoji_context_enabled": True,
    "music_context_enabled": True,
    "reply_dms": True,
    "reply_groups": True,
    "reply_mentions": True,
    # Direct requests must end in a visible answer, not discretionary silence.
    "require_direct_response": True,
    "respond_to_edited_mentions": True,
    # Bounds the whole live turn, tool loop included. 180s cut off ordinary
    # multi-step tool work (site builds, shell + verify) mid-turn.
    "live_turn_timeout_seconds": 900,
    "premium_task_workers_enabled": True,
    # Temporary open gate. False means every account can delegate. Flip this
    # back to True when the free-for-all ends. Schedules and storage stay
    # on the plan either way.
    "subagents_require_premium": False,
    "task_workers_max_active": 4,
    "task_workers_max_steps": 200,
    # Subagent whole-job budget (2h). The model may ask for up to 4h via
    # delegate_task timeout_minutes; see provider_limits.WORKER_TIMEOUT_MAX_SECONDS.
    "task_workers_timeout_seconds": 7200,
    "inbound_retry_attempts": 2,
    "inbound_retry_delay_seconds": 5,
    # Unused for answering: startup skips the offline backlog instead of
    # replaying history. Kept so old control.json keys still sanitize.
    "gap_recovery_max_messages": 0,
    # Other Discord bots and webhooks use the same mention, reply, and DM
    # rules as people. Maxwell never answers his own messages. Set this
    # false to ignore other bots and webhooks again.
    "reply_to_bots": True,
    # Limits on answering other bots (reply_to_bots is the master switch):
    # seconds between answers to the same bot in one channel,
    # max answered bot pings per bot per channel within the window below.
    "bot_ping_cooldown_seconds": 3.0,
    "bot_ping_max_per_bot": 5,
    "bot_ping_window_seconds": 600,
    # Guild ids where bot pings are answered. Empty = every guild; DMs are
    # not affected by this list.
    "bot_ping_allowed_guilds": [],
    # Unused for starting turns. Reactions are stored on the message and
    # shown in context; they never kick off a live reply.
    "reaction_replies": False,
    "per_user_cooldown_seconds": 1.5,
    "process_images": True,
    # Dashboard switch for model audio input; ENABLE_AUDIO_INPUT is a hard off.
    "process_audio": True,
    "max_image_size_mb": 10,
    # When True, the `sleep` tool and `/sleep` command can put the bot
    # into a 1-60 minute sleep window where the triggering channel gets
    # a one-shot "max is sleeping, back in Xm" notice (never a DM).
    # Default ON so the 2026-07-19 'goodnight spam' complaint has a
    # real off-switch.
    # Operators who want the bot to always be available can flip this
    # to False in dashboard.
    "enable_sleep": True,
    # ─── nightly fallback model ─────────────────────────────────────────
    # During local 22:00–09:00 hours, start requests on the configured
    # AI_FALLBACK_* endpoint/model instead of putting Maxwell to sleep.
    # If no fallback is configured, the primary provider is used normally.
    "enable_night_fallback": True,
    "night_fallback_start_hour": 22,
    "night_fallback_end_hour": 9,
    "ai_timeout_seconds": 3600,
    # Context budgets are in characters. memory_context_budget is half of
    # prompt_context_budget; keep that ratio when changing either.
    "memory_history_messages": 50,
    "memory_context_budget": 48000,
    "tool_history_messages": 8,
    "prompt_context_budget": 96000,
    "live_max_output_tokens": 4096,
    "max_tool_iterations": 50,
    "tool_iteration_timeout_seconds": 3600,
    "max_response_chars": 4000,
    # Prefer OpenAI-style native tool_calls when the provider supports them.
    # When this is off, the prompt teaches bare JSON lines — not XML tags.
    "native_tool_calls": True,
    # Experimental: route action/agentic requests to AI_PREMIUM_MODEL even
    # without a premium plan grant.
    "experimental_premium_model": False,
    "tools_enabled": True,
    # Hours a generated site lives before the cleanup loop removes it.
    # 0 = never expire. A site created with permanent=true (or extended via
    # edit_site) ignores this. Used to be a hardcoded 86400 in two places.
    "site_ttl_hours": 0,
    # Inject a restrictive CSP <meta> into every generated page. Off by
    # default: the page is the model's own document and the hosting layer is
    # where a policy belongs — the meta tag could only ever subtract from what
    # the page was written to do. Turn on if your static host sets no CSP for
    # generated sites.
    "site_inject_csp": False,
    # Legacy control retained for existing settings; native tool schemas use
    # per-turn loading independently of this flag.
    "lean_chat_tools": False,
    # Unused for posting: ticket greetings are configured per server via slash commands.
    # Kept so existing control.json files still load.
    "auto_ticket_greeting": False,
    "disabled_tools": [],
    "ignore_users": [],
    "allowed_channels": [],
    "blocked_channels": [],
    # {guild_id: [capability, ...]}; this is a per-server deny list. The
    # capability names are fixed in GUILD_CAPABILITIES below.
    "guild_disabled_capabilities": {},
    # {guild_id: {plugin_id: bool}}; explicit per-server plugin tool/event
    # overrides. Missing plugins inherit their global/per-user setting.
    "guild_plugin_overrides": {},
    "disabled_commands": [],
    # {guild_id: channel_id}. When a server has an entry, Maxwell only speaks
    # in that one channel there — every other channel in that server is dead to
    # him. Set with `/solo`, cleared with `/solo arguments:off`.
    # Scoped per server on purpose: allowed_channels is global, so using it to
    # quiet one server silences him everywhere.
    "guild_solo_channel": {},
    "base_personality": (
        "Natural, friendly, respectful and direct. Keep replies concise, "
        "and explain more when the user or task needs it."
    ),

}

DEAD_CONTROL_KEYS = frozenset(
    {
        # Global inference admission was retired. Persisted values must not
        # restore the old shared two-call pool after upgrading.
        "ai_concurrency",
        # Durable RAG, entity, and graph retrieval no longer run in the bot.
        "long_term_memory_enabled",
        "cross_context_enabled",
        "cross_context_max_items",
        "cross_context_min_importance",
        "entity_memory_enabled",
        "entity_memory_max_items",
        "knowledge_graph_enabled",
        "context_tier_recent_weight",
        "context_tier_ltm_weight",
        "context_tier_entity_weight",
        "context_tier_facts_weight",
        "context_tier_web_weight",

        "auto_mode_enabled",
        "auto_eval_every",
        "auto_max_recent_replies",
        "auto_recent_window_minutes",
        "auto_inactivity_minutes",
        "auto_decider_prompt",
        # Conversation watch (unmentioned follow-ups after a ping) was
        # removed. Persisted values must not re-enable the old 60s window.
        "conversation_watch_enabled",
        "conversation_watch_seconds",
        "conversation_watch_debounce_seconds",
        "conversation_watch_pressure",
        # Intel engine was removed in d455e4b. These keys can linger in
        # persisted bot_control.json from older installs; strip them so
        # the dashboard's stale-key warning list stays clean.
        "intel_enabled",
        "intel_interval_seconds",
        "intel_feed_urls",
        "intel_run_history",
        # Removed memory actors and delegated workers must stay retired even
        # when an existing bot_control.json still enables them.
        'aux_api_key',
        'aux_base_url',
        'aux_disable_reasoning',
        'aux_model',
        'cross_context_dm_to_global_admin_only',
        'cross_context_extract_enabled',
        'cross_context_extract_threshold',
        'cross_context_extract_timeout_seconds',
        'entity_memory_from_extract',
        'rem_enabled',
        'rem_interval_seconds',
        'rem_max_turns',
        'rem_prompt_body',
        "bg_max_tokens",
        "bg_timeout_seconds",
        "bg_max_iters",
        "bg_context_chars",
        "autofix_enabled",
        "autofix_open_pr",
        "autofix_max_per_hour",
        "autofix_cooldown_hours",
        "context_cleanup_enabled",
        "context_cleanup_interval_seconds",
        "context_cleanup_ltm_enabled",
        # Leftovers found in live bot_control.json with zero read sites in the
        # codebase. Progress is per-server via _progress_servers now (see the
        # note in bot._load_control); the removed sub-agent knobs used to live
        # here; cross_context_budget was superseded by
        # cross_context_max_items + memory_context_budget.
        "progress_messages",
        "subagent_delegate",
        "subagent_docker",
        "subagent_max_concurrent_per_user",
        "subagent_max_timeout_minutes",
        "cross_context_budget",
        # Replaced by the nightly fallback model routing above. These keys can
        # remain in persisted control files from the old automatic sleep code,
        # but must not re-enable the removed night-sleep behavior.
        "enable_night_sleep",
        "night_sleep_start_hour",
        "night_sleep_end_hour",
        # Self-bot / unofficial X / YouTube scraping were removed.
        "x_post_enabled",
        "x_posts_per_hour",
        "x_cache_seconds",
        "x_mention_poll_seconds",
        # Retired token spend caps; message counts are the only usage measure.
        "daily_user_token_limit_enabled",
        "daily_user_token_limit",
        # Billing, plans, and mail were removed outright. A persisted value
        # must not resurrect any of them.
        "premium_billing_enabled",
        "premium_discovery_enabled",
        "message_quota_personal_plus_limit",
        "message_quota_server_plus_limit",
        "message_quota_server_fair_use_limit",
        "email_inbox_poll_seconds",
        # Voice-channel listening and speech output were removed. These keys
        # can linger in bot_control.json; strip them so they are not editable
        # and cannot turn the removed path back on.
        "vc_rms_threshold",
        "vc_pause_seconds",
        "vc_min_seconds",
        "vc_max_seconds",
        "vc_preroll_seconds",
        "vc_ai_timeout_seconds",
        "vc_ai_max_tokens",
        "vc_memory_history_messages",
        "vc_cross_context_enabled",
        "vc_max_response_chars",
        "vc_tts_engine",
        "vc_tts_voice",
        "vc_reply_mode",
        "vc_response_mode",
        "vc_wake_words",
        "vc_interrupt_enabled",
        "vc_interrupt_grace_seconds",
        "vc_debug",
        "vc_min_voiced_seconds",
        "vc_min_voiced_frames",
        "vc_max_decode_drops",
    }
)

# Fallback catalog used if plugin manifests cannot be scanned (e.g. tests
# that stub the plugins directory). The live list is discovered from
# plugins/*/plugin.json so adding a tool no longer requires editing this file.
_FALLBACK_KNOWN_TOOLS = [
    "image_generator",
    "hd_image",
    "change_presence",
    "set_activity",
    "react",
    "edit_message",
    "delete_message",
    "create_poll",
    "create_invite",
    "bot_invite_url",
    "lookup_user",
    "search_messages",
    "set_nickname",
    "forward_message",
    "typing",
    "list_servers",
    "list_admin_servers",
    "list_channels",
    "list_roles",
    "list_members",
    "leave_server",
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
    "change_avatar",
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
    "no_response",
    "shell",
    "fetch_url",
    "see_image",
    "see_video",
    "send_file",
    "send_message",
    "send_meme",
    "send_media",
    "inbox_list",
    "inbox_act",
    "sleep",
    "clear_sleep",
    "wait",
    "more_tools",
    "chess_start",
    "chess_move",
    "chess_state",
    "chess_resign",
    "manage_plugin",
    "usage",
    "debug",
    "report",
    "github_repo",
]


def _known_tools() -> list[str]:
    try:
        from maxwell_core.plugins.catalog import discover_tool_names

        discovered = discover_tool_names()
    except Exception:
        discovered = []
    seen: set[str] = set()
    out: list[str] = []
    for name in list(discovered) + list(_FALLBACK_KNOWN_TOOLS):
        if name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


# Dashboard disable-list and API sanitizer. Derived from plugin manifests
# plus the fallback catalog so older installs keep every historical name.
KNOWN_TOOLS = _known_tools()


GUILD_CAPABILITIES = {
    "shell": "Linux shell",
    "web": "Web search and inspection",
    "sites": "Website hosting and editing",
    "creative": "Images and games",
    "files": "File attachments",
    "memory": "Memory tools",
    "moderation": "Moderation and server management",
    "plugins": "Optional plugins",
}

_GUILD_MODERATION_TOOLS = frozenset({
    "edit_message", "delete_message", "create_poll", "create_invite",
    "set_nickname", "create_category", "create_channel", "edit_category",
    "edit_channel", "move_channel", "clone_channel", "sync_channel",
    "delete_channel", "kick_member", "ban_member", "unban_member",
    "softban_member", "list_bans", "timeout_member", "list_timeouts",
    "manage_role", "purge_messages", "pin_message", "set_member_nickname",
    "voice_mod", "lock_channel", "lockdown", "set_channel_permissions",
    "list_permissions", "manage_invites", "edit_server", "audit_log",
    "manage_emoji", "create_thread", "thread_control",
})


def guild_capability_for_tool(name: str, *, plugin_owned: bool = False) -> str | None:
    """Map a tool to its coarse, server-configurable capability group."""
    tool = str(name or "").strip()
    if tool == "shell":
        return "shell"
    if tool in {"web_search", "fetch_url", "see_image", "see_video", "inspect_media_url"}:
        return "web"
    if tool in {
        "create_site", "edit_site", "delete_site", "list_sites", "host_file",
        "site_server", "site_guide", "site_test",
    }:
        return "sites"
    if tool in {"image_generator", "hd_image", "send_meme", "send_gif", "chess_start", "chess_move", "chess_state", "chess_resign"} or tool.startswith("checkers_"):
        return "creative"
    if tool in {"send_file", "send_media", "storage"}:
        return "files"
    if tool in _GUILD_MODERATION_TOOLS:
        return "moderation"
    if tool.startswith(("ltm_", "memory_", "entity_", "knowledge_graph_")) or tool in {"recall_cross_server_memory", "search_messages", "context"}:
        return "memory"
    return "plugins" if plugin_owned else None

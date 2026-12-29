"""Discord extras plugin: rich messages, reminders, media inspection, and progress UI."""


def setup(bot, ctx):
    from maxwell.discord import user_install as ui
    from .admin_commands import install_admin_commands
    from .command_suite import install_command_suite
    from .interaction_progress import install_interaction_progress
    from .updates import MaxwellUpdatesTool
    from .config_tools import ConfigureTool, GetConfigurationTool, OpenConfigurationTool
    from .rich_interactions import install_rich_interactions
    from .user_install_features import (
        install_user_install_features,
    )

    from .tools import (
        InspectMediaUrlTool,
        ReminderStore,
        ReminderTool,
        SendRichMessageTool,
        deliver_due_reminders,
    )
    from .user_preferences import UserPreferenceStore, bind_message_tracking
    from .task_agents import TaskAgentStore
    from .task_workers import DelegateTaskTool
    from .task_jobs import TaskJobs, ManageTasksTool
    from .byok import CredentialVault

    store = ReminderStore(ctx.store_path("reminders.json"))

    async def _reminder_tick():
        await deliver_due_reminders(bot, store)

    ctx.every(5.0, _reminder_tick, run_immediately=True)

    # Upgrade the personal-app command definitions before on_ready syncs them to
    # Discord, and teach its webhook transport to preserve embeds/views/files.
    preferences = UserPreferenceStore(ctx.store_path("user_preferences.json"))
    bot._user_preferences = preferences
    bind_message_tracking(bot, preferences)
    bot._byok_vault = CredentialVault(ctx.store_path("byok.sqlite3"))
    bot._worker_byok_vault = CredentialVault(ctx.store_path("worker_byok.sqlite3"))
    bot._task_agents = TaskAgentStore(ctx.store_path("task_agents.sqlite3"))
    bot._task_jobs = TaskJobs(bot, ctx.store_path("task_jobs.sqlite3"))
    ctx.every(30.0, bot._task_jobs.tick)
    install_user_install_features(bot)
    install_command_suite(bot, preferences)

    # Official-bot bio cleanup, retired `,confirm` command, plugin runtime
    # guards, style-freedom, autonomy routing, and visible-output suppression
    # live in the host. Do not wrap those methods here.

    # App commands keep text answers in the deferred interaction. Actual tool
    # dispatch can show concrete tool names while the answer is prepared.
    install_interaction_progress(bot, ctx)

    # Keep AI answers as normal Discord text; explicit rich-message tools still work.
    ui.unwrap_session_send("maxwell_embed")

    # Keep stale owner-only command registrations removed. Protected global
    # controls and diagnostics are exposed through the owner scope of `/config`.
    install_admin_commands(bot)

    # Rich messages now support stateful callback buttons. The action registry
    # is persistent, clicks are routed through on_interaction back into Maxwell,
    # and the same layer exposes managed persistent views/dynamic items to plugins.
    rich_tool = SendRichMessageTool(bot)
    install_rich_interactions(bot, ctx, rich_tool)

    return [
        DelegateTaskTool(bot),
        ManageTasksTool(bot),
        MaxwellUpdatesTool(bot),
        GetConfigurationTool(bot),
        ConfigureTool(bot),
        OpenConfigurationTool(bot),
        ReminderTool(bot, store),
        rich_tool,
        InspectMediaUrlTool(bot),
    ]


async def teardown(bot):
    manager = getattr(bot, "_task_jobs", None)
    if manager is not None:
        await manager.close()
    from maxwell.discord import user_install as ui

    ui.unwrap_session_send("maxwell_embed")
    ui.unwrap_session_send("interaction_progress")
    from .admin_commands import DIAGNOSTICS_COMMAND_NAME, MAINTENANCE_COMMAND_NAME, STATS_COMMAND_NAME
    from .command_suite import uninstall_command_suite

    ui.unregister_command(DIAGNOSTICS_COMMAND_NAME)
    ui.unregister_command(MAINTENANCE_COMMAND_NAME)
    ui.unregister_command(STATS_COMMAND_NAME)
    ui.unregister_interaction_handler("admin_commands")
    uninstall_command_suite(bot)
    ui.unregister_interaction_handler("interaction_progress")
    ui.unregister_interaction_handler("message_requests")
    from .interaction_progress import uninstall_interaction_progress

    await uninstall_interaction_progress(bot)
    del bot

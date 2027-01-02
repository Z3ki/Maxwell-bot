"""Subagents stay on normal Discord chat and DMs, not app interactions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from bot import MaxwellBot
from plugins.maxwell_extras.task_workers import DelegateTaskTool

APP_PLATFORM = "user_install"


def _catalog_bot():
    bot = SimpleNamespace(
        tools={
            "delegate_task": object(),
            "manage_tasks": object(),
            "shell": object(),
        },
        _control={},
        plugin_manager=None,
        _is_admin=lambda uid: False,
    )
    message = SimpleNamespace(author=SimpleNamespace(id=123), guild=None)
    return bot, message


def test_app_platform_never_offers_delegate_task_but_keeps_other_tools():
    bot, message = _catalog_bot()
    discord = MaxwellBot._turn_tool_names(bot, "discord", message)
    assert "delegate_task" in discord
    app = MaxwellBot._turn_tool_names(bot, APP_PLATFORM, message)
    assert "delegate_task" not in app
    assert "manage_tasks" in app and "shell" in app


def test_message_tool_platform_overrides_the_argument():
    bot, message = _catalog_bot()
    message.tool_platform = APP_PLATFORM
    names = MaxwellBot._turn_tool_names(bot, "discord", message)
    assert "delegate_task" not in names


def test_authorization_refuses_delegate_task_from_an_app_interaction():
    bot = SimpleNamespace(
        _control={},
        _message_tool_platform=lambda m: str(
            getattr(m, "tool_platform", "discord") or "discord"
        ),
    )
    handler = SimpleNamespace(tool_name="delegate_task")
    app_message = SimpleNamespace(
        tool_platform=APP_PLATFORM,
        author=SimpleNamespace(id=123),
        guild=None,
        channel=SimpleNamespace(id=1),
    )
    denied = MaxwellBot._authorize_tool_execution(
        bot, app_message, "delegate_task", handler, {}
    )
    assert denied == "refused: subagents are only available in normal chat and DMs"
    discord_message = SimpleNamespace(
        tool_platform="discord",
        author=SimpleNamespace(id=123),
        guild=None,
        channel=SimpleNamespace(id=1),
    )
    assert (
        MaxwellBot._authorize_tool_execution(
            bot, discord_message, "delegate_task", handler, {}
        )
        is None
    )


def test_delegate_task_tool_refuses_app_interaction_messages():
    bot = SimpleNamespace(_control={})
    tool = DelegateTaskTool(bot)
    message = SimpleNamespace(
        author=SimpleNamespace(id=123),
        guild=None,
        channel=SimpleNamespace(id=1),
        tool_platform=APP_PLATFORM,
    )
    assert asyncio.run(tool._eligible(message)) is False
    refused = asyncio.run(tool.run(message, tasks=[{"task": "do the thing"}]))
    assert refused == "refused: subagents are not available from app commands"

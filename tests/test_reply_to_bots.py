"""Other Discord bots follow the same mention, reply, and DM rules as people."""

import asyncio
from types import SimpleNamespace

import discord

from bot import MaxwellBot
from maxwell.control_defaults import DEFAULT_CONTROL
from test_inbound_reliability import USER, _bot, _drain, _message
from test_prompt_cache import FakeMemory, _bot as prompt_bot, _message as prompt_message
from utils import actor_is_admin

ADMIN_ID = "1001"


class _Tool:
    def __init__(self, name, **attrs):
        self.tool_name = name
        for key, value in attrs.items():
            setattr(self, key, value)

    def get_parameters(self):
        return {"type": "object", "properties": {}}


def _auth_bot():
    bot = object.__new__(MaxwellBot)
    bot._control = {"tools_enabled": True, "disabled_tools": []}
    bot.plugin_manager = None
    bot._is_admin = lambda uid: str(uid) == ADMIN_ID
    bot.config = SimpleNamespace()
    return bot


def _auth_message(*, user_id):
    return SimpleNamespace(
        id="m-1",
        author=SimpleNamespace(id=user_id, bot=False, display_name="Owner"),
        guild=SimpleNamespace(id="3003", name="g"),
        channel=SimpleNamespace(id="c-1"),
        response_visibility="public",
    )


def _run(bot, message):
    async def run():
        await bot.on_message(message)
        await _drain(bot)

    asyncio.run(run())


def test_reply_to_bots_defaults_on():
    assert DEFAULT_CONTROL["reply_to_bots"] is True


def test_mentioned_bot_is_answered_like_a_person(tmp_path):
    bot = _bot(tmp_path)
    bot._control["reply_to_bots"] = DEFAULT_CONTROL["reply_to_bots"]
    message = _message(bot, content="hey maxwell")
    message.author.bot = True
    message.author.display_name = "OtherBot"

    _run(bot, message)

    row = bot._request_journal.get(message.id)
    assert row["status"] == "delivered"
    assert len(message.channel.sent) == 1


def test_bot_reply_to_maxwell_is_answered_without_a_mention(tmp_path):
    bot = _bot(tmp_path)
    bot._control["reply_to_bots"] = True
    parent = _message(bot, mid=50, content="earlier", directed=False)
    parent.author = SimpleNamespace(id=USER.id, display_name="Maxwell", bot=True)
    message = _message(bot, mid=102, content="and you?", directed=False)
    message.author = SimpleNamespace(id=42, display_name="OtherBot", bot=True)
    message.reference = SimpleNamespace(message_id=50, resolved=parent)

    _run(bot, message)

    row = bot._request_journal.get(message.id)
    assert row["status"] == "delivered"
    assert len(message.channel.sent) == 1


def test_unprompted_bot_message_does_not_start_a_turn(tmp_path):
    bot = _bot(tmp_path)
    bot._control["reply_to_bots"] = True
    message = _message(bot, content="deploy finished", directed=False)
    message.author.bot = True

    _run(bot, message)

    row = bot._request_journal.get(message.id)
    assert (row["status"], row["reason"]) == ("suppressed", "not_addressed")
    assert message.channel.sent == []


def test_maxwell_never_replies_to_himself(tmp_path):
    bot = _bot(tmp_path)
    bot._control["reply_to_bots"] = True
    message = _message(bot, content="talking to myself")
    message.author.id = USER.id
    message.author.bot = True

    _run(bot, message)

    row = bot._request_journal.get(message.id)
    assert (row["status"], row["reason"]) == ("suppressed", "self_message")
    assert message.channel.sent == []


def test_reply_to_bots_off_still_ignores_a_mention(tmp_path):
    bot = _bot(tmp_path)
    bot._control["reply_to_bots"] = False
    message = _message(bot, content="hey")
    message.author.bot = True

    _run(bot, message)

    row = bot._request_journal.get(message.id)
    assert (row["status"], row["reason"]) == ("suppressed", "bot_author")
    assert message.channel.sent == []


def test_bot_dm_is_answered_when_dms_are_on(tmp_path):
    bot = _bot(tmp_path)
    bot._control["reply_to_bots"] = True
    bot._control["reply_dms"] = True
    message = _message(bot, content="dm hello", directed=False)
    message.author.bot = True
    message.guild = None

    class FakeDM(discord.DMChannel):
        def __init__(self, channel):
            self.id = channel.id
            self.name = "dm"
            self.sent = channel.sent
            self.messages = channel.messages

        def permissions_for(self, _user):
            return SimpleNamespace(view_channel=True, read_message_history=True)

        async def send(self, content=None, **_kwargs):
            sent = SimpleNamespace(id=10000 + len(self.sent), content=content)
            self.sent.append(sent)
            return sent

    message.channel = FakeDM(message.channel)
    message.reply = message.channel.send

    _run(bot, message)

    row = bot._request_journal.get(message.id)
    assert row["status"] == "delivered"
    assert len(message.channel.sent) == 1


def test_bot_and_webhook_cannot_inherit_owner_tools():
    tool = _Tool("admin_tool", requires_admin=True)

    def decide(message):
        return MaxwellBot._authorize_tool_execution(
            _auth_bot(), message, "admin_tool", tool, {}
        )

    bot_author = _auth_message(user_id=ADMIN_ID)
    bot_author.author.bot = True
    assert "restricted to Maxwell operators" in decide(bot_author)

    webhook = _auth_message(user_id=ADMIN_ID)
    webhook.webhook_id = 55
    assert "restricted to Maxwell operators" in decide(webhook)

    assert decide(_auth_message(user_id=ADMIN_ID)) is None


def test_bot_admin_id_does_not_bypass_the_ignore_list():
    host = SimpleNamespace(
        _is_admin=lambda uid: str(uid) == "1",
        _blacklist={"1"},
        _control={"ignore_users": []},
    )
    bot_message = SimpleNamespace(
        author=SimpleNamespace(id="1", bot=True), webhook_id=None
    )
    human = SimpleNamespace(author=SimpleNamespace(id="1", bot=False), webhook_id=None)
    assert actor_is_admin(host, bot_message) is False
    assert actor_is_admin(host, human) is True
    assert MaxwellBot._author_is_ignored(host, bot_message) is True
    assert MaxwellBot._author_is_ignored(host, human) is False


def test_other_bots_are_labeled_in_history_and_the_live_turn():
    history = [
        {
            "message_id": "10",
            "author": "Helper",
            "author_id": "777",
            "author_is_bot": True,
            "content": "bot said hello",
            "timestamp": "2026-10-18T00:00:00+00:00",
        },
        {
            "message_id": "11",
            "author": "alice",
            "author_id": "456",
            "author_is_bot": False,
            "content": "human said hello",
            "timestamp": "2026-10-18T00:00:01+00:00",
        },
    ]
    bot = prompt_bot(FakeMemory(history))
    message = prompt_message()
    message.author.bot = True
    message.author.display_name = "OtherBot"
    message.author.id = 555
    messages = asyncio.run(MaxwellBot._build_messages(bot, message, "ping"))
    body = "\n".join(str(row["content"]) for row in messages)
    assert "OtherBot(555) [bot]" in body
    transcript = next(
        row["content"]
        for row in messages
        if str(row["content"]).startswith("<previous_conversation>")
    )
    for line in str(transcript).splitlines():
        if "bot said hello" in line:
            assert "[bot]" in line
        if "human said hello" in line:
            assert "[bot]" not in line


def test_bot_ping_guild_allowlist_blocks_unlisted_guild(tmp_path):
    bot = _bot(tmp_path)
    bot._control["bot_ping_allowed_guilds"] = ["999"]
    message = _message(bot, content="hey maxwell")
    message.author.bot = True
    message.author.display_name = "OtherBot"

    _run(bot, message)

    row = bot._request_journal.get(message.id)
    assert (row["status"], row["reason"]) == ("suppressed", "bot_guild_not_allowed")
    assert message.channel.sent == []


def test_bot_ping_guild_allowlist_allows_listed_guild(tmp_path):
    bot = _bot(tmp_path)
    bot._control["bot_ping_allowed_guilds"] = ["33"]
    message = _message(bot, content="hey maxwell")
    message.author.bot = True
    message.author.display_name = "OtherBot"

    _run(bot, message)

    row = bot._request_journal.get(message.id)
    assert row["status"] == "delivered"
    assert len(message.channel.sent) == 1


def test_bot_ping_cooldown_suppresses_rapid_second_ping(tmp_path):
    bot = _bot(tmp_path)
    bot._control["bot_ping_cooldown_seconds"] = 60
    first = _message(bot, mid=101, content="hey maxwell")
    first.author.bot = True
    first.author.display_name = "OtherBot"
    _run(bot, first)
    second = _message(bot, mid=102, content="hey again")
    second.author.bot = True
    second.author.display_name = "OtherBot"
    _run(bot, second)

    assert bot._request_journal.get(first.id)["status"] == "delivered"
    row = bot._request_journal.get(second.id)
    assert (row["status"], row["reason"]) == ("suppressed", "bot_cooldown")


def test_bot_ping_max_per_bot_window(tmp_path):
    bot = _bot(tmp_path)
    bot._control["bot_ping_cooldown_seconds"] = 0
    bot._control["bot_ping_max_per_bot"] = 2
    bot._control["bot_ping_window_seconds"] = 600
    for mid in (101, 102, 103):
        message = _message(bot, mid=mid, content=f"ping {mid}")
        message.author.bot = True
        message.author.display_name = "OtherBot"
        _run(bot, message)

    assert bot._request_journal.get(101)["status"] == "delivered"
    assert bot._request_journal.get(102)["status"] == "delivered"
    row = bot._request_journal.get(103)
    assert (row["status"], row["reason"]) == ("suppressed", "bot_rate_limited")


def test_bot_ping_limits_are_per_bot(tmp_path):
    bot = _bot(tmp_path)
    bot._control["bot_ping_cooldown_seconds"] = 60
    first = _message(bot, mid=101, content="hey maxwell")
    first.author.bot = True
    first.author.id = 42
    first.author.display_name = "BotA"
    _run(bot, first)
    second = _message(bot, mid=102, content="hey maxwell")
    second.author.bot = True
    second.author.id = 43
    second.author.display_name = "BotB"
    _run(bot, second)

    assert bot._request_journal.get(101)["status"] == "delivered"
    assert bot._request_journal.get(102)["status"] == "delivered"

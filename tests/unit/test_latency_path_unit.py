"""Hot-path latency: no compose sleep, no deprecated interaction read,
a bounded transcript window, and a journal that fsyncs only the checkpoint.
"""

from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from context_hydration import requester_can_read_history
from conversation_memory import ConversationMemoryManager, aligned_history_keep
from maxwell_core.memory.scope import MemoryRequester
from message_pipeline import RequestJournal


def test_aligned_history_keep_moves_only_on_block_boundaries():
    assert aligned_history_keep(0, 50, 10) == 0
    assert aligned_history_keep(30, 50, 10) == 30
    assert aligned_history_keep(100, 50, 10) == 50
    # 101 messages: the cut jumps forward and the prefix stays reusable
    # until the next boundary, instead of sliding every message.
    assert aligned_history_keep(101, 50, 10) == 41
    assert aligned_history_keep(110, 50, 10) == 50
    assert aligned_history_keep(55, 50, 10) == 45


def test_history_permission_check_does_not_read_message_interaction():
    class Message:
        __slots__ = (
            "interaction_metadata",
            "channel",
            "author",
            "guild",
            "guild_id",
        )

        def __init__(self):
            self.interaction_metadata = None
            self.guild = SimpleNamespace(id=99)
            self.guild_id = 99
            self.author = SimpleNamespace(id=4)
            self.channel = SimpleNamespace(
                id=42,
                permissions_for=lambda _requester: SimpleNamespace(
                    view_channel=True, read_message_history=True
                ),
            )

        @property
        def interaction(self):
            raise AssertionError("discord.Message.interaction was read")

    assert requester_can_read_history(Message()) is True


def test_wrapped_interaction_adapters_still_use_interaction_permissions():
    source = SimpleNamespace(
        id=42,
        permissions_for=lambda _requester: SimpleNamespace(
            view_channel=True, read_message_history=True
        ),
    )
    interaction = SimpleNamespace(
        channel=source,
        channel_id=42,
        guild=None,
        guild_id=99,
        user=SimpleNamespace(id=4),
        permissions=SimpleNamespace(view_channel=True, read_message_history=False),
    )
    message = SimpleNamespace(interaction=interaction, channel=source, guild=None)
    assert requester_can_read_history(message) is False
    interaction.permissions.read_message_history = True
    assert requester_can_read_history(message) is True


def test_prompt_history_keeps_a_stable_oldest_row_and_pins(tmp_path):
    async def scenario():
        memory = ConversationMemoryManager(str(tmp_path), max_messages=200)
        memory.preferences.set_default("100", "tracking", "on")
        memory.tracks_message_content = lambda _uid, _started=None: True
        requester = MemoryRequester("100", "c1", "g1", is_admin=True)
        try:
            await memory.add_to_channel_memory(
                "c1",
                {
                    "message_id": "tool-old",
                    "guild_id": "g1",
                    "author_id": "100",
                    "content": "Called web_search",
                    "is_tool": True,
                    "timestamp": "2026-10-11T00:00:00+00:00",
                },
            )
            for i in range(55):
                await memory.add_to_channel_memory(
                    "c1",
                    {
                        "message_id": f"m{i:03d}",
                        "guild_id": "g1",
                        "author_id": "100",
                        "content": f"line {i}",
                        "timestamp": f"2026-10-12T00:00:{i:02d}+00:00",
                    },
                )
            first = await memory.get_prompt_history(
                "c1",
                requester=requester,
                chat_limit=50,
                tool_limit=8,
                block=10,
                pin_ids=("m000",),
            )
            chats = [row["message_id"] for row in first if not row.get("is_tool")]
            tools = [row["message_id"] for row in first if row.get("is_tool")]
            assert chats[0] == "m000"  # pin outside the window
            assert "m010" in chats
            assert chats[-1] == "m054"
            assert "m009" not in chats
            assert tools == ["tool-old"]
            await memory.add_to_channel_memory(
                "c1",
                {
                    "message_id": "m055",
                    "guild_id": "g1",
                    "author_id": "100",
                    "content": "line 55",
                    "timestamp": "2026-10-12T00:00:55+00:00",
                },
            )
            second = await memory.get_prompt_history(
                "c1",
                requester=requester,
                chat_limit=50,
                tool_limit=8,
                block=10,
                pin_ids=("m000",),
            )
            chats = [row["message_id"] for row in second if not row.get("is_tool")]
            assert chats[0] == "m000"
            assert "m010" in chats
            assert chats[-1] == "m055"
            assert "m009" not in chats
            full = await memory.get_channel_memory("c1", requester=requester)
            assert len(full) == 57  # 55 chats + 1 new + 1 tool
            newest = await memory.get_channel_memory("c1", requester=requester, limit=3)
            assert [row["message_id"] for row in newest] == ["m053", "m054", "m055"]
        finally:
            memory._executor.shutdown(wait=True)

    asyncio.run(scenario())


def test_journal_status_writes_skip_full_fsync(tmp_path, monkeypatch):
    pragmas: list[str] = []
    connect = sqlite3.connect

    class TrackingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if isinstance(sql, str) and "synchronous" in sql.lower():
                pragmas.append(sql)
            return super().execute(sql, *args, **kwargs)

    def tracked(*args, **kwargs):
        kwargs["factory"] = TrackingConnection
        return connect(*args, **kwargs)

    monkeypatch.setattr("message_pipeline.sqlite3.connect", tracked)
    journal = RequestJournal(tmp_path / "requests.sqlite3")
    pragmas.clear()
    assert journal.accept("1", "2") is True
    assert any("NORMAL" in item for item in pragmas)
    assert not any("FULL" in item for item in pragmas)
    pragmas.clear()
    journal.update("1", "running")
    assert any("NORMAL" in item for item in pragmas)
    assert not any("FULL" in item for item in pragmas)
    pragmas.clear()
    journal.update("1", "running", effects_started=True)
    assert any("FULL" in item for item in pragmas)


def test_turn_context_is_skipped_for_suppressed_receipts():
    from bot_parts.messages import MessagesMixin

    bot = SimpleNamespace(
        user=SimpleNamespace(id=9),
        _control={"reply_to_bots": False, "reply_mentions": True, "reply_groups": True},
        _dm_replies_allowed=lambda _message: False,
        _directly_addressed=lambda message: bool(getattr(message, "mentions", None)),
        _is_same_user_interrupt=lambda _message: False,
    )
    channel = SimpleNamespace(id=22)
    guild_message = SimpleNamespace(
        author=SimpleNamespace(id=11, bot=False),
        channel=channel,
        guild=SimpleNamespace(id=33),
        mentions=[],
    )
    # Not a discord.Guild channel type, so the helper treats a bare object
    # with a guild as a guild message via message.guild.
    assert MessagesMixin._message_needs_turn_context(bot, guild_message) is False
    bot_message = SimpleNamespace(
        author=SimpleNamespace(id=8, bot=True),
        channel=channel,
        guild=SimpleNamespace(id=33),
        mentions=[bot.user],
        webhook_id=None,
    )
    assert MessagesMixin._message_needs_turn_context(bot, bot_message) is False
    guild_message.mentions = [bot.user]
    assert MessagesMixin._message_needs_turn_context(bot, guild_message) is True


def test_reply_typing_delay_is_zero():
    from bot import MaxwellBot

    assert MaxwellBot._reply_typing_delay(SimpleNamespace(), "hello there") == 0.0


@pytest.mark.parametrize("total,count,block,keep", [(55, 50, 10, 45), (56, 50, 10, 46)])
def test_window_grows_inside_a_chunk(total, count, block, keep):
    assert aligned_history_keep(total, count, block) == keep

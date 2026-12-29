"""Admin-only Discord user-install (/maxwell)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bot import MaxwellBot
from bot_tools import SendMessageTool
from maxwell.discord.user_install import (
    USER_INSTALL_COMMAND_NAME,
    USER_INSTALL_COMMANDS,
    USER_INSTALL_MESSAGE_ASK,
    USER_INSTALL_MESSAGE_CAP,
    USER_INSTALL_MESSAGE_SUMMARIZE,
    UserInstallChannelAdapter,
    UserInstallMessageAdapter,
    UserInstallSession,
    _ephemeral,
    bind_user_install_author,
    build_user_install_turn,
    handle_user_install_interaction,
    is_user_install_command,
    is_user_install_message,
    merge_user_install_history,
    parse_user_install_command,
    snapshot_channel_history,
)


class FakeResponse:
    def __init__(self):
        self.deferred = False
        self.messages = []

    def is_done(self):
        return self.deferred or bool(self.messages)

    async def defer(self, *, ephemeral=False):
        self.deferred = True
        self.deferred_ephemeral = ephemeral

    async def send_message(self, content, ephemeral=False, **kwargs):
        self.messages.append({"content": content, "ephemeral": ephemeral, **kwargs})


class FakeFollowup:
    def __init__(self):
        self.sent = []
        self.payloads = []

    async def send(self, content=None, file=None, ephemeral=False, **kwargs):
        self.payloads.append({"content": content, "file": file, "ephemeral": ephemeral, **kwargs})
        msg = SimpleNamespace(id=len(self.sent) + 1, content=content, file=file)

        async def edit(*, content=None, **_kwargs):
            if content is not None:
                msg.content = content
            return msg

        msg.edit = edit
        self.sent.append(msg)
        return msg


def _interaction(*, user_id=1, prompt="hello", name="maxwell", image=None):
    options = [{"name": "prompt", "type": 3, "value": prompt}]
    resolved = {}
    if image is not None:
        options.append({"name": "image", "type": 11, "value": "att1"})
        resolved["attachments"] = {
            "att1": {
                "id": "att1",
                "filename": "pic.png",
                "url": "https://cdn.discordapp.com/pic.png",
                "content_type": "image/png",
                "size": 12,
            }
        }
    return SimpleNamespace(
        id=99,
        type=2,
        channel_id=555,
        channel=SimpleNamespace(name="general", id=555),
        guild=None,
        user=SimpleNamespace(
            id=user_id, name="admin", display_name="admin", bot=False
        ),
        data={"name": name, "options": options, "resolved": resolved},
        response=FakeResponse(),
        followup=FakeFollowup(),
    )


def test_command_payload_is_user_install_only():
    assert len(USER_INSTALL_COMMANDS) == 4
    kinds = {(c["name"], c["type"]) for c in USER_INSTALL_COMMANDS}
    assert (USER_INSTALL_COMMAND_NAME, 1) in kinds
    assert (USER_INSTALL_MESSAGE_ASK, 3) in kinds
    assert (USER_INSTALL_MESSAGE_SUMMARIZE, 3) in kinds
    assert (USER_INSTALL_MESSAGE_ASK, 2) in kinds
    assert all(c["integration_types"] == [1] for c in USER_INSTALL_COMMANDS)


def test_parse_prompt_and_image():
    interaction = _interaction(prompt="look", image=True)
    prompt, atts = parse_user_install_command(interaction)
    assert prompt == "look"
    assert atts[0].filename == "pic.png"
    assert atts[0].url.endswith("pic.png")


def test_user_install_webhook_and_ephemeral_replies_disable_mentions():
    async def run():
        interaction = _interaction(prompt="@everyone <@123>")
        session = UserInstallSession(interaction)
        await session.send("@everyone <@123>")
        mentions = interaction.followup.payloads[0]["allowed_mentions"]
        assert mentions.everyone is False
        assert mentions.users is False
        assert mentions.roles is False
        assert mentions.replied_user is False

        await _ephemeral(interaction, "@everyone <@123>")
        ephemeral_mentions = interaction.followup.payloads[1]["allowed_mentions"]
        assert ephemeral_mentions.everyone is False
        assert ephemeral_mentions.users is False
        assert ephemeral_mentions.roles is False

    asyncio.run(run())


def test_is_user_install_command_filters_name():
    assert is_user_install_command(_interaction())
    assert is_user_install_command(_interaction(name=USER_INSTALL_MESSAGE_ASK))
    assert not is_user_install_command(_interaction(name="help"))


def test_maxwell_command_defaults_to_public_visibility():
    from plugins.maxwell_extras.user_install_features import _enhanced_build_turn

    interaction = _interaction(prompt="hello")
    turn = _enhanced_build_turn(interaction, build_user_install_turn)

    assert turn is not None
    assert turn["visibility"] == "public"


def test_message_command_uses_target_as_reply_parent():
    interaction = _interaction(name=USER_INSTALL_MESSAGE_ASK, prompt="unused")
    interaction.data = {
        "name": USER_INSTALL_MESSAGE_ASK,
        "type": 3,
        "target_id": "88",
        "resolved": {
            "messages": {
                "88": {
                    "id": "88",
                    "content": "look at this bug",
                    "author": {
                        "id": "7",
                        "username": "alice",
                        "global_name": "Alice",
                    },
                    "attachments": [
                        {
                            "id": "a1",
                            "filename": "shot.png",
                            "url": "https://cdn.discordapp.com/shot.png",
                            "content_type": "image/png",
                            "size": 4,
                        }
                    ],
                    "embeds": [{"title": "trace", "description": "boom"}],
                }
            }
        },
    }
    turn = build_user_install_turn(interaction)
    assert turn is not None
    assert turn["prompt"] == "Respond to this message."
    parent = turn["reference"].resolved
    assert parent.content.startswith("look at this bug")
    assert "boom" in parent.content
    assert parent.attachments[0].filename == "shot.png"
    from datetime import datetime

    from utils import render_discord_context_text

    interaction.data["resolved"]["messages"]["88"]["timestamp"] = (
        "2026-09-12T14:19:38.123000+00:00"
    )
    parent = build_user_install_turn(interaction)["reference"].resolved
    assert isinstance(parent.created_at, datetime)
    rendered = render_discord_context_text(parent, parent.content)
    assert "2026-09-12 14:19:38 UTC" in rendered


def test_summarize_and_user_command_prompts():
    msg = _interaction(name=USER_INSTALL_MESSAGE_SUMMARIZE)
    msg.data = {
        "name": USER_INSTALL_MESSAGE_SUMMARIZE,
        "type": 3,
        "target_id": "1",
        "resolved": {
            "messages": {
                "1": {
                    "id": "1",
                    "content": "long post",
                    "author": {"id": "2", "username": "bob"},
                }
            }
        },
    }
    assert build_user_install_turn(msg)["prompt"] == "Summarize this message."
    user_cmd = _interaction(name=USER_INSTALL_MESSAGE_ASK)
    user_cmd.data = {
        "name": USER_INSTALL_MESSAGE_ASK,
        "type": 2,
        "target_id": "9",
        "resolved": {
            "users": {
                "9": {
                    "id": "9",
                    "username": "carol",
                    "global_name": "Carol",
                }
            }
        },
    }
    turn = build_user_install_turn(user_cmd)
    assert "Carol" in turn["prompt"]
    assert turn["mentions"][0].id == 9


def test_merge_user_install_history_prefers_current_snapshot_in_message_order():
    memory = [{"message_id": "1", "content": "stored"}]
    extra = [
        {"message_id": "1", "content": "dup"},
        {"message_id": "2", "content": "live"},
    ]
    merged = merge_user_install_history(memory, extra)
    assert [row["message_id"] for row in merged] == ["1", "2"]
    assert merged[0]["content"] == "dup"
    assert merge_user_install_history([], extra) == extra


def test_history_merge_keeps_tool_rows_and_snapshot_edits_in_time_order():
    memory = [
        {"message_id": "100", "content": "old", "timestamp": "2026-10-03T12:00:00Z"},
        {"message_id": "tool:100", "is_tool": True, "content": "result", "timestamp": "2026-10-03T12:00:01Z"},
        {"message_id": "300", "content": "stored new", "timestamp": "2026-10-03T12:00:03Z"},
    ]
    extra = [
        {"message_id": "100", "content": "edited", "timestamp": "2026-10-03T12:00:00Z"},
        {"message_id": "200", "content": "missing", "timestamp": "2026-10-03T12:00:02Z"},
        {"message_id": "300", "content": "stored new", "timestamp": "2026-10-03T12:00:03Z"},
    ]
    merged = merge_user_install_history(memory, extra)
    assert [row["message_id"] for row in merged] == ["100", "tool:100", "200", "300"]
    assert merged[0]["content"] == "edited"
    assert memory[0]["content"] == "old"


def test_snapshot_channel_history_reads_async_history():
    class Chan:
        def __init__(self):
            self.id = 555

        def history(self, *, limit=25):
            async def gen():
                # Discord history() is newest-first.
                for i in (2, 1, 0):
                    yield SimpleNamespace(
                        id=i,
                        content=f"line {i}",
                        author=SimpleNamespace(
                            id=3, display_name="n", name="n", bot=False
                        ),
                        attachments=[],
                        created_at=None,
                    )

            return gen()

    interaction = _interaction()
    interaction.channel = Chan()
    rows = asyncio.run(snapshot_channel_history(None, interaction))
    assert [row["content"] for row in rows] == ["line 0", "line 1", "line 2"]


@pytest.mark.parametrize("allowed", [False, True])
@pytest.mark.parametrize("payload_permissions", [False, True])
def test_snapshot_respects_requester_history_permissions(allowed, payload_permissions):
    interaction = _interaction()
    interaction.guild = SimpleNamespace(id=77)
    permissions = SimpleNamespace(view_channel=True, read_message_history=allowed)
    calls = []

    async def history(*, limit):
        calls.append(limit)
        yield SimpleNamespace(
            id=1, content="older message",
            author=SimpleNamespace(id=3, display_name="n", bot=False),
            attachments=[], created_at=None,
        )

    interaction.channel.history = history
    interaction.channel.permissions_for = lambda member: permissions
    if payload_permissions:
        interaction.permissions = permissions
        interaction.channel.permissions_for = lambda member: SimpleNamespace(
            view_channel=True, read_message_history=not allowed
        )
    rows = asyncio.run(snapshot_channel_history(None, interaction))
    assert bool(rows) is allowed
    assert bool(calls) is allowed


def test_snapshot_fails_closed_without_guild_permission_evidence():
    interaction = _interaction()
    interaction.guild_id = 77

    def history(**kwargs):
        raise AssertionError("History must not be fetched without requester permissions")

    interaction.channel.history = history
    assert asyncio.run(snapshot_channel_history(None, interaction)) == []


@pytest.mark.parametrize("allowed", [False, True])
def test_adapter_history_requires_requester_permissions(allowed):
    interaction = _interaction()
    interaction.guild = SimpleNamespace(id=77)
    calls = []

    async def history(*, limit=None, **kwargs):
        calls.append(("history", limit))
        yield SimpleNamespace(id=1, content="secret")

    async def fetch_message(mid):
        calls.append(("fetch", mid))
        return SimpleNamespace(id=mid, content="secret")

    interaction.channel.history = history
    interaction.channel.fetch_message = fetch_message
    interaction.channel.permissions_for = lambda member: SimpleNamespace(
        view_channel=True, read_message_history=allowed
    )
    channel = UserInstallChannelAdapter(UserInstallSession(interaction))

    async def go():
        rows = [row async for row in channel.history(limit=5)]
        if allowed:
            assert [row.content for row in rows] == ["secret"]
            assert (await channel.fetch_message(1)).content == "secret"
        else:
            assert rows == []
            with pytest.raises(LookupError):
                await channel.fetch_message(1)

    asyncio.run(go())
    assert bool(calls) is allowed


def test_adapter_send_caps_at_six():
    interaction = _interaction()
    asyncio.run(interaction.response.defer())
    msg = UserInstallMessageAdapter(interaction, "hi")
    assert is_user_install_message(msg)

    async def run():
        for i in range(USER_INSTALL_MESSAGE_CAP + 2):
            await msg.channel.send(f"chunk {i}")
        return interaction.followup.sent

    sent = asyncio.run(run())
    assert len(sent) == USER_INSTALL_MESSAGE_CAP
    last = sent[-1]
    assert "chunk 5" in last.content
    assert "chunk 6" in last.content
    assert "chunk 7" in last.content


def _notice_bot(tmp_path):
    from plugins.maxwell_extras.user_preferences import UserPreferenceStore

    store = UserPreferenceStore(tmp_path / "user_preferences.json")
    bot = SimpleNamespace(
        _user_preferences=store,
        config=SimpleNamespace(MAXWELL_PUBLIC_BASE_URL="https://operator.example.test"),
        _is_admin=lambda uid: False,
        on_message=None,
    )
    sent = []

    async def on_message(message):
        await message.channel.send("Here is the explanation.")

    bot.on_message = on_message
    bot._spawn_detached = sent.append
    return bot, store, sent


def test_policy_notice_is_sent_after_the_answer(tmp_path):
    # d500aa9: an ephemeral follow-up is dismissed when the answer lands, so a
    # private answer carries the one-time note itself, exactly once.
    bot, store, sent = _notice_bot(tmp_path)
    interaction = _interaction(user_id=2, prompt="explain this")
    interaction.data["options"].append(
        {"name": "visibility", "type": 3, "value": "private"}
    )
    interaction.client = bot  # Discord always sets this
    assert asyncio.run(handle_user_install_interaction(bot, interaction)) is True
    assert interaction.followup.payloads == []

    asyncio.run(sent[0])
    contents = [row["content"] for row in interaction.followup.payloads]
    assert len(contents) == 1
    assert "Terms" in contents[0]
    assert contents[0].endswith("Here is the explanation.")
    assert interaction.followup.payloads[0]["ephemeral"] is True
    assert store.consents.review("2") == []

    asyncio.run(UserInstallSession(interaction, visibility="private").send("Again."))
    assert interaction.followup.payloads[-1]["content"] == "Again."


def test_public_answer_gets_the_policy_notice_by_dm(tmp_path):
    # d500aa9: a public answer is not painted with the note; it is DM'd once.
    bot, store, sent = _notice_bot(tmp_path)
    interaction = _interaction(user_id=2, prompt="explain this")
    interaction.client = bot
    dms = []

    async def dm(text):
        dms.append(text)

    interaction.user.send = dm
    assert asyncio.run(handle_user_install_interaction(bot, interaction)) is True
    asyncio.run(sent[0])
    contents = [row["content"] for row in interaction.followup.payloads]
    assert contents == ["Here is the explanation."]
    assert len(dms) == 1 and "Terms" in dms[0]
    assert store.consents.review("2") == []


def test_handle_spawns_for_non_admin():
    interaction = _interaction(user_id=2, prompt="ping me")
    spawned = []

    async def on_message(message):
        return None

    def spawn(coro):
        spawned.append(coro.cr_frame.f_locals["message"])
        coro.close()

    bot = SimpleNamespace(
        _is_admin=lambda uid: str(uid) == "1",
        _spawn_detached=spawn,
        on_message=on_message,
    )
    claimed = asyncio.run(handle_user_install_interaction(bot, interaction))
    assert claimed is True
    assert interaction.response.deferred is True
    assert interaction.response.deferred_ephemeral is False
    assert spawned
    assert is_user_install_message(spawned[0])
    assert spawned[0].content == "ping me"
    assert spawned[0].response_visibility == "public"
    assert spawned[0].channel.id == 555
    assert spawned[0].guild is None

def test_private_maxwell_can_send_ephemeral_reply_but_not_to_another_channel():
    interaction = _interaction(user_id=2, prompt="hi")
    bot = object.__new__(MaxwellBot)
    bot._control = {"tools_enabled": True, "disabled_tools": []}
    bot.plugin_manager = None
    bot._last_bot_send = {}
    message = UserInstallMessageAdapter(interaction, "hi", visibility="private")
    tool = SendMessageTool(bot)

    async def run():
        await interaction.response.defer(ephemeral=True)
        sent = await MaxwellBot._invoke_request_tool(
            bot, message, "send_message", tool, content="Hello!"
        )
        blocked = await MaxwellBot._invoke_request_tool(
            bot, message, "send_message", tool, content="Don't post", channel_id="123456789"
        )
        return sent, blocked

    sent, blocked = asyncio.run(run())
    assert sent == "__MESSAGE_SENT__\nHello!"
    assert blocked.startswith("Error: sending to another channel")
    assert interaction.followup.payloads[0]["content"] == "Hello!"
    assert interaction.followup.payloads[0]["ephemeral"] is True
    assert len(interaction.followup.payloads) == 1


def test_private_maxwell_keeps_the_source_guild_for_server_tools():
    interaction = _interaction(user_id=2, prompt="play a song")
    member = SimpleNamespace(
        id=2,
        name="admin",
        display_name="admin",
        bot=False,
        voice=SimpleNamespace(channel=None),
        guild=None,
    )
    guild = SimpleNamespace(id=777, get_member=lambda uid: member if uid == 2 else None)
    member.guild = guild
    interaction.guild = guild
    interaction.channel = SimpleNamespace(
        name="general",
        id=555,
        permissions_for=lambda _member: SimpleNamespace(send_messages=False),
    )
    message = UserInstallMessageAdapter(interaction, "play a song", visibility="private")
    assert message.response_visibility == "private"
    assert message.guild is guild
    assert message.channel.guild is guild
    assert str(message.channel.id).startswith("private:")
    assert message.channel.permissions_for(member).send_messages is False
    bot = object.__new__(MaxwellBot)
    bot._control = {"tools_enabled": True, "disabled_tools": []}
    bot.plugin_manager = None
    bot._last_bot_send = {}
    bot._is_admin = lambda _uid: False
    tool = SendMessageTool(bot)

    async def run():
        await bind_user_install_author(message)
        await interaction.response.defer(ephemeral=True)
        return await MaxwellBot._invoke_request_tool(
            bot,
            message,
            "send_message",
            tool,
            content="nope",
            channel_id="123456789012345678",
        )

    blocked = asyncio.run(run())
    assert message.author is member
    assert "private reply" in blocked


def test_public_visibility_is_set_before_defer_and_keeps_server_scope():
    interaction = _interaction(user_id=2, prompt="ping me")
    interaction.data["options"].append(
        {"name": "visibility", "type": 3, "value": "public"}
    )
    spawned = []

    async def on_message(message):
        return None

    def spawn(coro):
        spawned.append(coro.cr_frame.f_locals["message"])
        coro.close()

    bot = SimpleNamespace(
        _is_admin=lambda _uid: False,
        _spawn_detached=spawn,
        on_message=on_message,
    )
    assert asyncio.run(handle_user_install_interaction(bot, interaction)) is True
    assert interaction.response.deferred_ephemeral is False
    assert spawned[0].response_visibility == "public"
    assert spawned[0].channel.id == 555


def test_handle_defers_and_spawns_for_admin():
    interaction = _interaction(user_id=1, prompt="ping me")
    spawned = []

    async def on_message(message):
        return None

    def spawn(coro):
        spawned.append(coro.cr_frame.f_locals["message"])
        coro.close()

    bot = SimpleNamespace(
        _is_admin=lambda uid: str(uid) == "1",
        _spawn_detached=spawn,
        on_message=on_message,
    )
    claimed = asyncio.run(handle_user_install_interaction(bot, interaction))
    assert claimed is True
    assert interaction.response.deferred is True
    assert spawned
    assert is_user_install_message(spawned[0])
    assert spawned[0].content == "ping me"


def test_directly_addressed_for_user_install():
    bot = SimpleNamespace(user=SimpleNamespace(id=111))
    bot._directly_addressed = MaxwellBot._directly_addressed.__get__(bot)
    bot._self_ids = lambda: {111}
    msg = UserInstallMessageAdapter(_interaction(), "hi")
    msg.guild = SimpleNamespace(id=1)
    assert bot._directly_addressed(msg) is True


def test_policy_skips_channel_allowlist_for_user_install():
    bot = SimpleNamespace(
        _control={
            "bot_enabled": True,
            "blocked_channels": ["555"],
            "allowed_channels": ["999"],
            "ignore_users": [],
        },
        _blacklist=set(),
    )
    bot._is_admin = lambda uid: False
    bot._solo_blocks = lambda message: True
    bot._queued_request_policy_reason = MaxwellBot._queued_request_policy_reason.__get__(
        bot
    )
    msg = UserInstallMessageAdapter(_interaction(), "hi")
    assert bot._queued_request_policy_reason(msg) == ""


def test_handle_ignores_other_commands():
    interaction = _interaction(name="wiki")
    bot = SimpleNamespace(_is_admin=lambda uid: True)
    assert asyncio.run(handle_user_install_interaction(bot, interaction)) is False


def test_saved_visibility_is_used_for_slash_and_message_actions(tmp_path, monkeypatch):
    from maxwell.discord import user_install as ui
    from plugins.maxwell_extras import user_install_features as features
    from plugins.maxwell_extras.user_preferences import UserPreferenceStore

    store = UserPreferenceStore(tmp_path / "preferences.json")
    monkeypatch.setattr(ui, "_INTERACTION_HANDLERS", [])
    monkeypatch.setattr(ui, "USER_INSTALL_NAMES", ui.USER_INSTALL_NAMES | {features.MESSAGE_EXPLAIN, features.MESSAGE_FACT_CHECK})
    monkeypatch.setattr(features, "_USER_PREFERENCE_STORE", store)
    original = ui.build_user_install_turn
    monkeypatch.setattr(ui, "build_user_install_turn", lambda interaction: features._enhanced_build_turn(interaction, original))

    async def run():
        received = []

        async def on_message(message):
            received.append(message)
            await message.reply("answer")

        bot = SimpleNamespace(_user_preferences=store, on_message=on_message)
        for visibility in ("public", "private"):
            store.set_default(1, "visibility", visibility)
            for name in ("maxwell", "Ask Maxwell", "Summarize", features.MESSAGE_EXPLAIN, features.MESSAGE_FACT_CHECK):
                interaction = _interaction(name=name)
                if name != "maxwell":
                    interaction.data.update(type=3, target_id="42", options=[], resolved={"messages": {
                        "42": {"id": "42", "content": "selected content", "author": {"id": "7", "username": "Alice"},
                               "attachments": [{"id": "9", "filename": "voice-message.ogg", "content_type": "audio/ogg",
                                                "url": "https://cdn.discordapp.com/voice.ogg", "duration_secs": 3,
                                                "waveform": "AAAA"}]}
                    }})
                assert await ui.handle_user_install_interaction(bot, interaction)
                assert interaction.response.deferred_ephemeral is (visibility == "private")
                answer = next(row for row in interaction.followup.payloads if row["content"] == "answer")
                assert answer["ephemeral"] is (visibility == "private")
                if name != "maxwell":
                    message = received[-1]
                    assert message.user_install_message_action
                    assert "message action" in message.user_install_note.lower() or "message context menu" in message.user_install_note.lower()
                    assert message.reference.resolved.content == "selected content"
                    attachment = message.reference.resolved.attachments[0]
                    assert attachment.duration == 3
                    assert attachment.waveform == "AAAA"
            user_action = _interaction(name="Ask Maxwell")
            user_action.data.update(type=2, target_id="7", options=[], resolved={
                "users": {"7": {"id": "7", "username": "Alice"}}
            })
            assert await ui.handle_user_install_interaction(bot, user_action)
            assert user_action.response.deferred_ephemeral is (visibility == "private")
            answer = next(row for row in user_action.followup.payloads if row["content"] == "answer")
            assert answer["ephemeral"] is (visibility == "private")
            explicit = _interaction()
            explicit.data["options"].append({"name": "visibility", "value": "private" if visibility == "public" else "public"})
            assert await ui.handle_user_install_interaction(bot, explicit)
            assert explicit.response.deferred_ephemeral is (visibility == "public")

    asyncio.run(run())


def test_private_dm_app_receives_live_context_and_participant_metadata(tmp_path, monkeypatch):
    import discord
    from maxwell.discord import user_install as ui
    from plugins.maxwell_extras.user_preferences import UserPreferenceStore
    store = UserPreferenceStore(tmp_path / "prefs.json")
    store.set_default(1, "visibility", "private")
    store.set_default(1, "tracking", "on")
    monkeypatch.setattr(ui, "_INTERACTION_HANDLERS", [])
    observed = []

    async def on_message(message):
        observed.append(message)

    async def history(*, limit):
        yield SimpleNamespace(id=10, content="our earlier DM conversation", attachments=[],
                              author=SimpleNamespace(id=7, display_name="Alice", bot=False), created_at=None)

    interaction = _interaction()
    interaction.channel = SimpleNamespace(id=555, name=None, type=discord.ChannelType.private,
                                          recipient=SimpleNamespace(id=7, display_name="Alice", bot=False), history=history)
    bot = SimpleNamespace(_user_preferences=store, on_message=on_message)
    assert asyncio.run(ui.handle_user_install_interaction(bot, interaction))
    message = observed[0]
    assert message.response_visibility == "private"
    assert message.user_install_source_kind == "DM"
    assert "Alice" in message.user_install_note
    assert "DM with Alice" in message.user_install_note
    assert message.user_install_history[0]["content"] == "our earlier DM conversation"
    assert message.channel.recipient.id == 7
    # Server ephemeral requests still do not fetch server history.
    interaction = _interaction()
    interaction.guild_id = 123
    interaction.channel.history = history
    asyncio.run(ui.handle_user_install_interaction(bot, interaction))
    assert observed[-1].user_install_history == []


def test_resolved_message_keeps_reply_chain_buttons_embeds_and_audio():
    from maxwell.discord import user_install as ui
    from utils import render_discord_context_text
    interaction = _interaction()
    target = ui._message_from_resolved({
        "id": "42", "channel_id": "555", "content": "this broke", "author": {"id": "7", "username": "Alice"},
        "referenced_message": {"id": "41", "channel_id": "555", "content": "earlier DM question", "author": {"id": "1", "username": "requester"}},
        "attachments": [{"id": "8", "filename": "voice-message.ogg", "content_type": "audio/ogg", "duration_secs": 3}],
        "embeds": [{"title": "error", "description": "connection refused"}],
        "components": [{"type": 1, "components": [{"type": 2, "label": "Try again", "custom_id": "retry"}]}],
        "message_snapshots": [{"message": {"content": "forwarded conversation", "attachments": [{"id": "9", "filename": "forwarded.png", "content_type": "image/png"}]}}],
    }, interaction)
    assert target.reference.resolved.content == "earlier DM question"
    assert target.attachments[0].duration == 3
    context = render_discord_context_text(target)
    assert "Try again" in context
    assert "connection refused" in context
    assert "voice-message.ogg" in context
    assert "forwarded conversation" in context
    assert "forwarded.png" in context


def test_register_replaces_only_the_matching_discord_command_type(monkeypatch):
    from maxwell.discord import user_install as ui

    monkeypatch.setattr(ui, "USER_INSTALL_COMMANDS", [
        {"name": "Ask Maxwell", "type": 2},
        {"name": "Ask Maxwell", "type": 3},
    ])
    monkeypatch.setattr(ui, "USER_INSTALL_NAMES", frozenset({"Ask Maxwell"}))
    ui.register_command({"name": "Ask Maxwell", "type": 3, "contexts": [0]})
    assert {cmd["type"] for cmd in ui.USER_INSTALL_COMMANDS} == {2, 3}
    assert len(ui.USER_INSTALL_COMMANDS) == 2
    assert next(cmd for cmd in ui.USER_INSTALL_COMMANDS if cmd["type"] == 3)["contexts"] == [0]


def test_failed_non_ai_command_does_not_start_public_ai_turn(monkeypatch):
    from maxwell.discord import user_install as ui

    async def failing_handler(*_):
        raise RuntimeError("private operator detail")

    monkeypatch.setattr(ui, "USER_INSTALL_NAMES", ui.USER_INSTALL_NAMES | {"settings-form"})
    monkeypatch.setattr(ui, "_INTERACTION_HANDLERS", [(5, "settings_form", failing_handler)])
    received = []

    async def on_message(message):
        received.append(message)

    # A plugin may have a prompt-like option, but erroring on its handler must
    # never be interpreted as a different operation or a public AI turn.
    interaction = _interaction(name="settings-form", prompt="private input")
    assert asyncio.run(ui.handle_user_install_interaction(SimpleNamespace(on_message=on_message), interaction))
    assert not received
    assert not interaction.response.deferred
    assert interaction.response.messages[0]["ephemeral"] is True
    assert "unavailable" in interaction.response.messages[0]["content"]
    assert "private operator detail" not in interaction.response.messages[0]["content"]


def test_stalled_preference_read_gets_private_error_without_ai_turn(monkeypatch):
    import time
    from maxwell.discord import user_install as ui

    monkeypatch.setattr(ui, "_INTERACTION_HANDLERS", [])
    monkeypatch.setattr(ui, "USER_INSTALL_PREFLIGHT_SECONDS", 0.02)
    received = []

    def slow_store_get(*_):
        time.sleep(0.1)
        return {"defaults": {"visibility": "private"}}

    async def on_message(message):
        received.append(message)

    interaction = _interaction()
    bot = SimpleNamespace(on_message=on_message, _user_preferences=SimpleNamespace(get=slow_store_get))
    assert asyncio.run(ui.handle_user_install_interaction(bot, interaction))
    assert not received
    assert not interaction.response.deferred
    assert interaction.response.messages[0]["ephemeral"] is True
    assert "taking too long" in interaction.response.messages[0]["content"]

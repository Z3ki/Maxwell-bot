"""Exercise the conversation service through its explicit transport interface."""

import asyncio
import copy
from types import SimpleNamespace

import pytest

from maxwell_core.context_budget import allocate
from maxwell_core.prompts.conversation import (
    ConversationPromptBuilder,
    ConversationPromptHooks,
)

_HISTORY_OK = SimpleNamespace(view_channel=True, read_message_history=True)


class Memory:
    def __init__(self, *, failed=False, cold=False):
        self.failed = failed
        self.cold = cold
        self.requests = []
        self.rows = [
            {
                "author": "Alice",
                "author_id": "42",
                "content": "older message",
                "message_id": "5",
            },
            {
                "author": "Maxwell",
                "author_id": "1",
                "content": "older reply",
                "message_id": "6",
            },
        ]

    async def get_channel_memory(self, channel, *, requester):
        self.requests.append(requester)
        return self.rows

    def get_long_term_memory(self, requester):
        self.requests.append(requester)
        return [{"content": "cold-start authorized fact"}]

    async def rag_search(self, query, *, kinds, requester, **kwargs):
        self.requests.append(requester)
        if self.failed:
            raise RuntimeError("backend unavailable")
        if self.cold:
            return []
        if kinds == ["ltm"]:
            return [
                {"kind": "ltm", "similarity": 0.8, "content": "authorized durable fact"}
            ]
        return [
            {
                "kind": "message",
                "similarity": 0.8,
                "content": "recalled message",
                "author": "Alice",
                "timestamp": "2026-09-01T12:00:00Z",
            }
        ]

    async def recall_web_results(self, query, *, requester, **kwargs):
        self.requests.append(requester)
        if self.cold:
            return []
        return [
            {
                "similarity": 0.8,
                "url": "https://example.com/source",
                "title": "Source",
                "content": "Source\nSource\nhistorical page text",
                "timestamp": "2026-09-01T12:00:00Z",
            }
        ]

    async def get_relevant_shared_context(self, *, requester, **kwargs):
        self.requests.append(requester)
        if self.failed:
            raise RuntimeError("backend unavailable")
        return [
            {"scope": "user:42", "importance": 5, "content": "authorized shared fact"}
        ]


def service(*, failed=False, cold=False, short=False, private=False, **controls):
    memory = Memory(failed=failed, cold=cold)
    host = SimpleNamespace(
        _control={
            "base_personality": "test",
            "music_context_enabled": False,
            "emoji_context_enabled": False,
            "entity_memory_enabled": False,
            "long_term_memory_enabled": True,
            "cross_context_enabled": True,
            **controls,
        },
        _base_knowledge="CORE INSTRUCTIONS",
        _discord_chat_protocol="CHAT PROTOCOL",
        _drugged_until={},
        _recent_users={},
        _guild_emojis={},
        _is_admin=lambda _user: False,
        _is_short_live_turn=lambda *_args: short,
        _shared_fact_relevant=lambda *_args: True,
        _tool_system_prompt=lambda **_kwargs: "",
        _reply_parent_context_lines=lambda _message: ["trusted reply-parent context"],
        memory=memory,
        user=SimpleNamespace(id=1, display_name="Maxwell"),
        bot_name="Maxwell",
        config=SimpleNamespace(),
    )

    async def entity(*_args, **_kwargs):
        return None, []

    hooks = ConversationPromptHooks(
        apply_prompt_budget=lambda _host, messages: messages,
        context_budget_plan=lambda *_args: allocate(80000),
        entity_profile_for=entity,
        graph_prompt_block=lambda *_args, **_kwargs: "",
        message_content_chars=lambda row: len(str(row.get("content") or "")),
        prompt_budget_chars=lambda _host: 100000,
        render_entity_block=lambda *_args: "",
        self_repetition_note=lambda *_args: "",
        thread_prompt_block=lambda *_args: "",
        trim_middle=lambda text, limit: text[:limit],
    )
    message = SimpleNamespace(
        id=9,
        author=SimpleNamespace(id=42, display_name="Alice", bot=False),
        channel=SimpleNamespace(
            id=20,
            name="chat",
            permissions_for=lambda _user: _HISTORY_OK,
        ),
        guild=SimpleNamespace(id=30, name="Guild"),
        mentions=[],
        response_visibility="private" if private else "public",
    )
    return ConversationPromptBuilder(host, hooks), message, memory


def build(builder, message, **kwargs):
    return asyncio.run(builder.build(message, "latest request", **kwargs))


def test_per_turn_context_is_marked_private():
    builder, message, _ = service()
    messages = build(builder, message)
    context = next(row["content"] for row in messages if "Memory scope:" in row["content"])
    assert context.startswith("[PRIVATE INTERNAL CONTEXT]\n")
    assert "never repeat or quote" in context
    assert context.endswith("[/PRIVATE INTERNAL CONTEXT]")


def test_history_and_live_turn_show_edit_and_deleted_notes():
    from maxwell.discord.message_revisions import remember_revision, revision_overlay_for

    builder, message, memory = service()
    memory.rows[0]["prior_texts"] = ["hello there"]
    memory.rows[0]["edit_count"] = 1
    memory.rows[1]["deleted"] = True
    messages = build(builder, message)
    history = next(row["content"] for row in messages if "older message" in row["content"])
    assert '[edited: was "hello there"]' in history
    assert "[deleted]" in history
    assert "older reply" in history

    remember_revision(
        builder.host,
        channel_id="20",
        guild_id="30",
        message_id="9",
        note={"prior_texts": ["before edit"], "edit_count": 1},
    )
    builder.host.revision_overlay_for = (
        lambda channel_id, message_id, guild_id="": revision_overlay_for(
            builder.host, channel_id, message_id, guild_id
        )
    )
    live = build(builder, message)[-1]["content"]
    assert '[edited: was "before edit"]' in live
    remember_revision(
        builder.host,
        channel_id="999",
        guild_id="30",
        message_id="8",
        note={"prior_texts": ["other room"], "edit_count": 2},
    )
    leaked = build(builder, message)[-1]["content"]
    assert "other room" not in leaked
    assert '[edited: was "before edit"]' in leaked


def test_only_scoped_recent_history_is_read_despite_legacy_retrieval_controls():
    builder, message, memory = service()
    before = copy.deepcopy(memory.rows)
    messages = build(builder, message)
    all_text = "\n".join(row["content"] for row in messages)
    assert "older message" in all_text
    assert "older reply" in all_text
    for retired in ("authorized durable fact", "recalled message", "authorized shared fact", "historical page text"):
        assert retired not in all_text
    assert memory.rows == before
    assert len(memory.requests) == 1
    req = memory.requests[0]
    assert (req.user_id, req.channel_id, req.guild_id, req.is_admin) == ("42", "20", "30", False)
    assert messages[0]["content"].startswith("CORE INSTRUCTIONS")
    assert "latest request" in messages[-1]["content"]
    assert "trusted reply-parent context" in messages[-1]["content"]


def test_cold_legacy_embeddings_do_not_trigger_fallback_fact_reads():
    builder, message, memory = service(cold=True)
    messages = build(builder, message)
    assert len(memory.requests) == 1
    assert any("older message" in row["content"] for row in messages)
    assert not any("cold-start authorized fact" in row["content"] for row in messages)


def test_optional_memory_failures_preserve_instructions_history_and_live_request():
    builder, message, _ = service(failed=True)
    messages = build(builder, message)
    assert messages[0]["content"].startswith("CORE INSTRUCTIONS")
    assert any("older message" in row["content"] for row in messages)
    assert "latest request" in messages[-1]["content"]
    assert not any("backend unavailable" in row["content"] for row in messages)


@pytest.mark.parametrize("short", [False, True])
def test_disabled_lookup_tiers_do_not_call_memory_backends(short):
    builder, message, memory = service(
        short=short, long_term_memory_enabled=False, cross_context_enabled=False
    )
    messages = build(builder, message)
    assert len(memory.requests) == 1  # The authorized this-channel transcript only.
    assert not any("authorized durable fact" in row["content"] for row in messages)
    assert "latest request" in messages[-1]["content"]


def test_short_ambient_turn_skips_optional_lookups_but_keeps_this_chat():
    builder, message, memory = service(short=True)
    messages = build(builder, message)
    assert len(memory.requests) == 1
    assert any("older message" in row["content"] for row in messages)


@pytest.mark.parametrize("private", [False, True])
def test_prompt_does_not_inject_conversation_watch_instructions(private):
    builder, message, _ = service(private=private)
    messages = build(builder, message)
    all_text = "\n".join(row["content"] for row in messages)
    assert "watch-only context" not in all_text
    assert "Soft follow-up:" not in all_text
    assert "Watch signals:" not in all_text


def test_cancelling_scoped_history_read_stops_prompt_construction():
    builder, message, _ = service()

    async def cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError()

    builder.host.memory.get_channel_memory = cancelled
    with pytest.raises(asyncio.CancelledError):
        build(builder, message)


def test_media_request_keeps_media_manifest_in_live_turn():
    builder, message, _ = service()
    messages = build(
        builder, message, has_media=True, media_summary="current media manifest"
    )
    assert "current media manifest" in messages[-1]["content"]
    assert any("Multimodal:" in row["content"] for row in messages)


def test_disabled_audio_input_forbids_inventing_a_transcript():
    builder, message, _ = service(process_audio=False)
    builder.host.config.ENABLE_AUDIO_INPUT = False
    messages = build(
        builder, message, has_media=True, media_summary="current media manifest"
    )
    joined = "\n".join(row["content"] for row in messages)
    assert "Audio input is off" in joined
    assert "Do not transcribe them" in joined
    assert "don't claim you can't see/hear them" not in joined
    assert "Do not claim you heard any audio" in joined


def test_enabled_audio_input_still_asks_the_model_to_inspect_it():
    builder, message, _ = service(process_audio=True)
    builder.host.config.ENABLE_AUDIO_INPUT = True
    messages = build(builder, message, has_media=True)
    joined = "\n".join(row["content"] for row in messages)
    assert "Audio input is off" not in joined
    assert "don't claim you can't see/hear them" in joined


def test_request_options_apply_only_to_live_turn_and_leave_prefix_stable():
    builder, message, memory = service()
    message.user_install_request_instructions = "Give a thorough answer. Respond in Spanish."
    messages = build(builder, message)
    assert "thorough answer" in messages[-1]["content"]
    assert not any("thorough answer" in row["content"] for row in messages[:-1])
    message.user_install_request_instructions = "Do not use web_search or fetch_url for this request."
    changed = build(builder, message)
    assert messages[:2] == changed[:2]
    assert "thorough answer" not in changed[-1]["content"]
    assert memory.rows[0]["content"] == "older message"


def test_speaker_mapping_keeps_duplicate_names_and_append_only_transcript():
    builder, message, memory = service()
    memory.rows.append({"author": "Alice", "author_id": "43", "content": "other Alice", "message_id": "7"})
    before = build(builder, message)
    history = before[1]["content"]
    assert "u1: older message" in history and "u2: other Alice" in history
    mapping = before[2]["content"]
    assert '"u1":{"name":"Alice","id":"42"}' in mapping
    assert '"u2":{"name":"Alice","id":"43"}' in mapping
    memory.rows.append({"author": "Bob", "author_id": "44", "content": "new participant", "message_id": "8"})
    after = build(builder, message)
    assert before[0] == after[0]
    assert history.removesuffix("\n</previous_conversation>") in after[1]["content"]


def test_selected_reply_target_is_named_by_message_id_inside_history():
    builder, message, memory = service()
    memory.rows.append({"author": "Alice", "author_id": "42", "content": "this one", "message_id": "7", "reply_to_message_id": "5", "reply_to_author": "Alice", "reply_to_author_id": "42", "reply_to_content": "older message"})
    messages = build(builder, message)
    history = messages[1]["content"]
    assert "[message 5]" in history
    assert "reply_to=message 5" in history
    assert history.count("older message") == 1


def test_live_media_manifest_and_attachments_share_one_signed_url():
    from datetime import datetime, timezone

    builder, message, _ = service()
    url = "https://cdn.discordapp.com/attachments/1/2/sample.mp3?ex=1&is=2&hm=signed&"
    message.created_at = datetime(2026, 10, 9, tzinfo=timezone.utc)
    message.attachments = [SimpleNamespace(filename="sample.mp3", url=url, content_type="audio/mpeg", duration=18)]
    messages = build(builder, message, has_media=True, media_summary="Audio available:\n1. sample.mp3 (audio/mpeg, new) — " + url)
    assert messages[-1]["content"].count(url) == 1
    assert "18s" in messages[-1]["content"]


def test_older_relevant_history_is_recalled_without_changing_recent_prefix(tmp_path):
    from maxwell.conversation_memory import ConversationMemoryManager

    async def scenario():
        builder, message, _ = service(memory_history_messages=2, tool_history_messages=0)
        memory = ConversationMemoryManager(str(tmp_path))
        memory.preferences.set_default("42", "tracking", "on")
        builder.host.memory = memory
        try:
            for index in range(8):
                await memory.add_to_channel_memory("20", {
                    "message_id": str(100 + index), "guild_id": "30", "author": "Alice",
                    "author_id": "42", "content": "Birch deployment uses Go" if index == 0 else f"recent weather {index}",
                    "timestamp": f"2026-10-11T12:00:0{index}+00:00",
                })
            await memory.add_to_channel_memory("20", {
                "message_id": "200", "guild_id": "31", "content": "Birch private other guild",
            })
            messages = await builder.build(message, "What did I decide about Birch?")
            historical = [row for row in messages[:-1] if "Birch deployment uses Go" in row["content"]]
            assert len(historical) == 1 and historical[0]["role"] == "user"
            assert all("private other guild" not in row["content"] for row in messages)
            assert sum("recent weather 7" in row["content"] for row in messages) == 1
            changed = await builder.build(message, "What did I decide about Mercury?")
            assert messages[:2] == changed[:2]
            assert all("Birch deployment uses Go" not in row["content"] for row in changed)
            builder.host._control["memory_history_messages"] = 0
            disabled = await builder.build(message, "What did I decide about Birch?")
            assert all("Birch deployment uses Go" not in row["content"] for row in disabled)
            builder.host._control["memory_history_messages"] = 2
            message.user_install = True
            message.user_install_history_limit = 2
            explicit = await builder.build(message, "What did I decide about Birch?")
            assert all("Birch deployment uses Go" not in row["content"] for row in explicit)
        finally:
            await memory.flush()
    asyncio.run(scenario())

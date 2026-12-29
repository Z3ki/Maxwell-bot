"""Edit trails, unfurls, deletions, and channel isolation."""

import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from bot import MaxwellBot
from maxwell.conversation_memory import ConversationMemoryManager
from maxwell_core.memory.scope import MemoryRequester
from maxwell.discord.message_revisions import (
    MAX_EDIT_COUNT,
    MAX_PRIOR_SNIPPETS,
    MAX_SNIPPET_CHARS,
    MAX_TRACKED_REVISIONS,
    apply_revision,
    append_revision_annotation,
    classify_edit,
    format_revision_annotation,
    remember_revision,
    revision_overlay_for,
    snippet,
)


def _msg(content, *, attachments=None, stickers=None, embeds=None):
    return SimpleNamespace(
        content=content,
        attachments=list(attachments or []),
        stickers=list(stickers or []),
        embeds=list(embeds or []),
    )


def _att(att_id, name, size="4"):
    return SimpleNamespace(id=att_id, filename=name, size=size)


def test_snippet_bounds_and_neutralizes_quotes():
    assert snippet('say "hi"') == "say 'hi'"
    long = "word " * 80
    cut = snippet(long)
    assert len(cut) == MAX_SNIPPET_CHARS
    assert cut.endswith("…")
    assert '"' not in cut


def test_embed_only_change_is_not_an_edit():
    before = _msg("look", embeds=[SimpleNamespace(description="first")])
    after = _msg("look", embeds=[SimpleNamespace(description="unfurled later")])
    assert classify_edit(before, after, content_in_payload=True) is None
    assert classify_edit(None, after, content_in_payload=False) is None
    assert classify_edit(None, after, content_in_payload=None) is None


def test_attachment_and_sticker_changes_are_compact():
    before = _msg("hi", attachments=[_att(1, "a.png")])
    after = _msg("hi", attachments=[_att(2, "b.png")])
    delta = classify_edit(before, after, content_in_payload=True)
    note = apply_revision(None, delta, "hi")
    assert format_revision_annotation(note) == "[edited: attachments changed]"

    sticker_before = _msg("hi", stickers=[SimpleNamespace(id=1, name="wave")])
    sticker_after = _msg(
        "hi",
        stickers=[SimpleNamespace(id=2, name="wave")],
        attachments=[_att(3, "c.png")],
    )
    both = classify_edit(sticker_before, sticker_after, content_in_payload=True)
    note = apply_revision(None, both, "hi")
    assert note["payload_note"] == "attachments and stickers changed"


def test_multiple_edits_keep_first_and_latest_prior_only():
    note = None
    current = "one"
    versions = ["two", "three", "four", "five", "six"]
    for nxt in versions:
        delta = classify_edit(
            _msg(current), _msg(nxt), content_in_payload=True
        )
        note = apply_revision(note, delta, nxt)
        current = nxt
    assert note["edit_count"] == 5
    assert note["prior_texts"] == ["one", "five"]
    assert len(note["prior_texts"]) <= MAX_PRIOR_SNIPPETS
    assert "three" not in note["prior_texts"]
    assert format_revision_annotation(note) == '[edited ×5: "one" → "five"]'
    again = apply_revision(
        {"edit_count": MAX_EDIT_COUNT, "prior_texts": ["one", "five"], "has_current_text": True, "current_text": "six"},
        classify_edit(_msg("six"), _msg("seven"), content_in_payload=True),
        "seven",
    )
    assert again["edit_count"] == MAX_EDIT_COUNT


def test_uncached_edit_without_a_stored_body_has_no_fake_quote():
    delta = classify_edit(None, _msg("changed"), content_in_payload=True)
    note = apply_revision(None, delta, "changed")
    assert note["prior_unavailable"] is True
    assert note["prior_texts"] == []
    assert format_revision_annotation(note) == "[edited]"


def test_uncached_edit_uses_stored_wording_then_stops_growing():
    seeded = apply_revision(None, None, "original")
    assert format_revision_annotation(seeded) == ""
    first = apply_revision(
        seeded, classify_edit(None, _msg("original"), content_in_payload=True), "original"
    )
    assert first["edit_count"] == 0
    changed = apply_revision(
        seeded, classify_edit(None, _msg("changed"), content_in_payload=True), "changed"
    )
    assert changed["prior_texts"] == ["original"]
    assert changed["prior_unavailable"] is False
    assert format_revision_annotation(changed) == '[edited: was "original"]'


def test_deleted_mark_does_not_invent_a_body():
    note = apply_revision(None, classify_edit(_msg("secret"), _msg("public"), content_in_payload=True), "public")
    from maxwell.discord.message_revisions import mark_deleted_note

    deleted = mark_deleted_note(note)
    rendered = format_revision_annotation(deleted)
    assert rendered == '[edited: was "secret"] [deleted]'
    bare = mark_deleted_note(None)
    assert "secret" not in str(bare.values())
    assert format_revision_annotation(bare) == "[deleted]"


def test_long_history_line_keeps_the_annotation():
    body = "x" * 3000
    note = {"prior_texts": ["before"], "edit_count": 1}
    rendered = append_revision_annotation(body, note, limit=2500)
    assert len(rendered) <= 2500
    assert rendered.endswith('[edited: was "before"]')
    assert rendered.startswith("x")


def test_overlay_is_channel_and_guild_scoped_and_bounded():
    bot = SimpleNamespace()
    remember_revision(
        bot, channel_id="c1", guild_id="g1", message_id="9",
        note={"prior_texts": ["secret"], "edit_count": 1},
    )
    assert revision_overlay_for(bot, "c2", "9", "g1") is None
    assert revision_overlay_for(bot, "c1", "9", "g2") is None
    assert revision_overlay_for(bot, "c1", "9", "g1")["prior_texts"] == ["secret"]
    for index in range(MAX_TRACKED_REVISIONS + 5):
        remember_revision(
            bot, channel_id="c1", guild_id="g1", message_id=str(index),
            note={"current_text": "n", "has_current_text": True},
        )
    assert revision_overlay_for(bot, "c1", "0", "g1") is None
    assert len(bot._message_revisions) <= MAX_TRACKED_REVISIONS
    remember_revision(
        bot, channel_id="c1", guild_id="g1", message_id="keep",
        note={"prior_texts": ["stay"], "edit_count": 1},
    )
    bot._message_revisions["keep"]["at"] = time.monotonic() - 7 * 60 * 60
    assert revision_overlay_for(bot, "c1", "keep", "g1") is None


def test_history_revisions_do_not_cross_channels_or_guilds(tmp_path):
    async def scenario():
        memory = ConversationMemoryManager(str(tmp_path), max_messages=20)
        try:
            await memory.add_to_channel_memory("c1", {
                "message_id": "9", "guild_id": "g1", "author_id": "100",
                "content": "secret words", "revision_text": "secret words",
                "prior_texts": ["older secret"], "edit_count": 1,
                "timestamp": "2026-12-18T00:00:00+00:00",
            })
            await memory.add_to_channel_memory("c2", {
                "message_id": "8", "guild_id": "g1", "author_id": "100",
                "content": "other room", "timestamp": "2026-12-18T00:00:01+00:00",
            })
            assert await memory.get_message_metadata("c2", "9", "g1") == {}
            assert await memory.get_message_metadata("c1", "9", "g2") == {}
            assert await memory.mark_message_deleted("c2", "9", "g1") is False
            assert await memory.mark_message_deleted("c1", "9", "g2") is False
            requester = MemoryRequester("u1", "c1", "g1", is_admin=False)
            row = (await memory.get_channel_memory("c1", requester=requester))[0]
            assert row["content"] == "secret words"
            assert row.get("deleted") is not True
            assert await memory.mark_message_deleted("c1", "9", "g1") is True
            marked = (await memory.get_channel_memory("c1", requester=requester))[0]
            assert marked["content"] == "secret words"
            assert marked["deleted"] is True
            assert marked["prior_texts"] == ["older secret"]
            other = await memory.get_channel_memory(
                "c2", requester=MemoryRequester("u1", "c2", "g1", is_admin=False)
            )
            assert other[0]["content"] == "other room"
            assert other[0].get("deleted") is not True
            memory.preferences.set_default("100", "tracking", "off")
            assert await memory.get_message_metadata("c1", "9", "g1") == {}
        finally:
            await memory.flush()

    asyncio.run(scenario())


class _Memory:
    def __init__(self):
        self.rows = []

    async def add_to_channel_memory(self, channel_id, row):
        self.rows.append((str(channel_id), dict(row)))


def _message(message_id, content, *, author_id=11, bot=False, attachments=None):
    author = SimpleNamespace(id=author_id, display_name="Alice", bot=bot)
    channel = SimpleNamespace(id=22, name="chat", guild=SimpleNamespace(id=7, name="g"))
    return SimpleNamespace(
        id=message_id,
        content=content,
        author=author,
        channel=channel,
        guild=channel.guild,
        embeds=[],
        attachments=list(attachments or []),
        stickers=[],
        components=[],
        poll=None,
        mentions=[],
        channel_mentions=[],
        role_mentions=[],
        mention_everyone=False,
        reference=None,
        created_at=datetime(2026, 12, 18, tzinfo=timezone.utc),
        type=SimpleNamespace(name="default"),
    )


def _bot():
    bot = object.__new__(MaxwellBot)
    bot._connection = SimpleNamespace(user=SimpleNamespace(id=1, display_name="Maxwell"))
    bot.get_channel = lambda *_args, **_kwargs: None
    bot._control = {
        "store_memory": True,
        "process_images": True,
        "process_audio": False,
        "ignore_users": [],
        "allowed_channels": [],
        "blocked_channels": [],
    }
    bot._blacklist = set()
    bot._message_snapshots = {}
    bot._message_update_state = {}
    bot._inflight_context = {}
    bot._media_context = {}
    bot._recent_users = {}
    bot.memory = _Memory()
    bot._is_admin = lambda _user_id: False
    bot._update_recent_users = lambda *_args: None
    bot.config = SimpleNamespace(MAXWELL_DEV_MODE=False)

    async def add_message_to_memory(channel_id, row, _message=None):
        await bot.memory.add_to_channel_memory(channel_id, row)

    bot.add_message_to_memory = add_message_to_memory
    bot._cache_media_context = MaxwellBot._cache_media_context.__get__(bot)
    return bot


def test_self_and_opt_out_edits_do_not_keep_a_trail():
    bot = _bot()
    own = _message(3, "draft", author_id=1, bot=True)
    revised = _message(3, "final", author_id=1, bot=True)
    asyncio.run(MaxwellBot.on_message_edit(bot, own, revised))
    stored = bot.memory.rows[-1][1]
    assert "final" in stored["content"]
    assert "prior_texts" not in stored
    assert revision_overlay_for(bot, "22", "3", "7") is None

    class _Off:
        def get(self, _uid):
            return {"defaults": {"tracking": "off"}}

    bot = _bot()
    asyncio.run(MaxwellBot.on_message_edit(bot, _message(4, "keep"), _message(4, "kept")))
    assert bot.memory.rows[-1][1]["prior_texts"] == ["keep"]
    bot._user_preferences = _Off()
    asyncio.run(MaxwellBot.on_message_edit(bot, _message(4, "kept"), _message(4, "hidden")))
    assert "prior_texts" not in bot.memory.rows[-1][1]
    assert revision_overlay_for(bot, "22", "4", "7") is None


def test_other_bot_text_edits_are_recorded():
    bot = _bot()
    asyncio.run(MaxwellBot.on_message_edit(
        bot,
        _message(6, "status: working", author_id=55, bot=True),
        _message(6, "status: done", author_id=55, bot=True),
    ))
    assert bot.memory.rows[-1][1]["prior_texts"] == ["status: working"]


def test_multi_edit_and_uncached_raw_updates_stay_compact():
    bot = _bot()
    current = "v1"
    for nxt in ("v2", "v3", "v4"):
        asyncio.run(MaxwellBot.on_message_edit(
            bot, _message(8, current), _message(8, nxt)
        ))
        current = nxt
    stored = bot.memory.rows[-1][1]
    assert stored["edit_count"] == 3
    assert stored["prior_texts"] == ["v1", "v3"]
    assert "v2" not in stored["prior_texts"]
    assert "v1" not in stored["content"]

    bot._message_snapshots.pop("8", None)
    bot._message_update_state.pop("8", None)
    payload = SimpleNamespace(
        cached_message=None,
        message_id=8,
        channel_id=22,
        guild_id=7,
        data={
            "id": "8", "channel_id": "22", "content": "v5",
            "author": {"id": "11", "username": "Alice"},
        },
    )
    asyncio.run(MaxwellBot.on_raw_message_edit(bot, payload))
    raw_row = bot.memory.rows[-1][1]
    assert "v5" in raw_row["content"]
    assert raw_row["prior_texts"][0] == "v1"
    assert raw_row["prior_texts"][-1] == "v4"
    assert len(raw_row["prior_texts"]) == 2

    fresh = _bot()
    missing = SimpleNamespace(
        cached_message=None,
        message_id=12,
        channel_id=22,
        guild_id=7,
        data={
            "id": "12", "channel_id": "22", "content": "appeared",
            "author": {"id": "11", "username": "Alice"},
        },
    )
    asyncio.run(MaxwellBot.on_raw_message_edit(fresh, missing))
    uncached = fresh.memory.rows[-1][1]
    assert uncached["prior_unavailable"] is True
    assert "prior_texts" not in uncached or uncached["prior_texts"] == []
    assert "appeared" in uncached["content"]

    unfurl = SimpleNamespace(
        cached_message=None,
        message_id=13,
        channel_id=22,
        guild_id=7,
        data={
            "id": "13",
            "channel_id": "22",
            "embeds": [{"title": "preview", "description": "link card"}],
            "author": {"id": "11", "username": "Alice"},
        },
    )
    asyncio.run(MaxwellBot.on_raw_message_edit(fresh, unfurl))
    assert "edit_count" not in fresh.memory.rows[-1][1]
    assert "prior_unavailable" not in fresh.memory.rows[-1][1]


def test_delete_marks_a_stored_row_and_does_not_copy_an_uncached_body():
    bot = _bot()
    asyncio.run(MaxwellBot.on_message_delete(bot, _message(15, "gone forever")))
    note = revision_overlay_for(bot, "22", "15", "7")
    assert note["deleted"] is True
    assert "gone forever" not in str(note)
    assert bot.memory.rows == []

    asyncio.run(MaxwellBot.on_message_edit(bot, _message(16, "was"), _message(16, "is")))
    asyncio.run(MaxwellBot.on_message_delete(bot, _message(16, "is")))
    deleted = revision_overlay_for(bot, "22", "16", "7")
    assert deleted["deleted"] is True
    assert deleted["prior_texts"] == ["was"]
    assert "is" not in str({key: deleted[key] for key in deleted if key != "current_text"})


def test_preserve_keeps_reactions_and_refuses_other_channels():
    bot = _bot()
    message = _message(21, "now")

    async def get_message_metadata(channel_id, message_id, guild_id=""):
        if str(channel_id) != "22" or str(guild_id) != "7":
            return {}
        return {
            "reactions": [{"emoji": "👍", "user_id": "2", "user_name": "Bea"}],
            "prior_texts": ["then"],
            "edit_count": 1,
        }

    bot.memory.get_message_metadata = get_message_metadata
    item = {"content": "now", "revision_text": "now", "message_id": "21"}
    merged = asyncio.run(MaxwellBot._preserve_transcript_fields(bot, message, item))
    assert merged["reactions"][0]["emoji"] == "👍"
    assert merged["prior_texts"] == ["then"]
    assert merged["revision_text"] == "now"

    owned = dict(item)
    owned["prior_texts"] = ["newer"]
    kept = asyncio.run(MaxwellBot._preserve_transcript_fields(bot, message, owned))
    assert kept["prior_texts"] == ["newer"]

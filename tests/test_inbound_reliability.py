"""Durable Discord admission, recovery and full-turn completion contracts."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import MaxwellBot, _current_inbound
from concurrency_safety import KeyedLocks
from message_pipeline import InboundDedup, ReplyQueue, RequestJournal, Watermarks


USER = SimpleNamespace(id=999, display_name="Maxwell", name="maxwell")


class _DiscordMessage(SimpleNamespace):
    """Test double that rejects the slotted attribute from the production crash."""

    def __setattr__(self, name, value):
        if name == "_same_user_interrupt":
            raise AttributeError(
                "'Message' object has no attribute '_same_user_interrupt'"
            )
        super().__setattr__(name, value)


def _bot(path, *, capacity=2):
    bot = object.__new__(MaxwellBot)
    bot._connection = SimpleNamespace(user=USER)
    bot._control = {
        "store_memory": False,
        "process_images": False,
        "process_audio": False,
        "error_replies": False,
        "inbound_retry_delay_seconds": 0,
    }
    bot.command_prefix = ","
    bot._request_journal = RequestJournal(str(path / "requests.sqlite3"))
    bot._watermarks = Watermarks(str(path / "watermarks.json"))
    bot._recovery_cursors = {}
    bot._recovery_lock = asyncio.Lock()
    bot._inbound_processing = set()
    bot._inbound_dedup = InboundDedup()
    bot._active_requests = {}
    bot._active_request_user = {}
    bot._replying_channels = set()
    bot._inflight_context = {}
    bot._blacklist = set()
    bot._stop_until = {}
    bot._cooldowns = {}
    bot._channel_locks = KeyedLocks()
    bot._load_control = lambda: None
    bot._is_admin = lambda _uid: False
    bot._solo_blocks = lambda _message: False
    bot.clear_message_taint = lambda _message: None
    bot._update_recent_users = lambda *_args: None
    bot._maybe_schedule_context_extraction = lambda _message: None
    bot._ensure_reply_chain_resolved = AsyncMock()
    bot._respect_slowmode = AsyncMock()
    bot._mark_bot_sent = lambda _channel: None
    bot._reply_queue = ReplyQueue(
        max_directed=capacity, on_drop=bot._on_reply_queue_drop
    )
    bot._reply_queue.bind(bot._run_reliable_turn)
    bot._channels_for_test = {}
    bot.get_channel = lambda cid: bot._channels_for_test.get(int(cid))
    bot.fetch_channel = AsyncMock(side_effect=bot.get_channel)

    async def answer(message, _content):
        await bot._send_with_slowmode(message.channel, "answer", reply_to=message)

    bot._handle_message = answer
    setting = bot._inbound_setting
    bot._inbound_setting = lambda key, default, low, high: (
        0 if key == "inbound_retry_delay_seconds" else setting(key, default, low, high)
    )
    return bot


def _message(bot, mid=101, cid=22, *, directed=True, content="question"):
    channel = bot._channels_for_test.get(cid)
    if channel is None:
        channel = SimpleNamespace(id=cid, name="chat", sent=[], messages={})
        channel.permissions_for = lambda _user: SimpleNamespace(
            view_channel=True, read_message_history=True
        )

        async def send(content=None, **_kwargs):
            sent = SimpleNamespace(id=10000 + len(channel.sent), content=content)
            channel.sent.append(sent)
            return sent

        channel.send = send
        channel.fetch_message = AsyncMock(side_effect=lambda mid: channel.messages[mid])
        channel.last_message_id = mid
        bot._channels_for_test[cid] = channel
    message = _DiscordMessage(
        id=mid,
        content=content,
        channel=channel,
        author=SimpleNamespace(id=11, display_name="Alice", bot=False),
        mentions=[USER] if directed else [],
        guild=SimpleNamespace(id=33),
        reference=None,
        attachments=[],
        embeds=[],
        stickers=[],
        components=[],
        poll=None,
        mention_everyone=False,
        role_mentions=[],
        type=SimpleNamespace(name="default"),
    )
    message.reply = channel.send
    channel.messages[mid] = message
    channel.last_message_id = max(int(getattr(channel, "last_message_id", 0) or 0), int(mid))
    return message


async def _drain(bot):
    tasks = [
        state.pump
        for state in list(bot._reply_queue._channels.values())
        if state.pump is not None
    ]
    if tasks:
        await asyncio.gather(*tasks)


def test_receipt_is_durable_before_watermark_and_work(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    message = _message(bot)
    seen = []
    original = bot._watermarks.note

    def note(cid, mid):
        assert bot._request_journal.get(mid)["status"] == "received"
        seen.append(mid)
        original(cid, mid)

    monkeypatch.setattr(bot._watermarks, "note", note)

    async def run():
        await bot.on_message(message)
        await _drain(bot)
        await bot.on_message(message)

    asyncio.run(run())
    assert seen == ["101"]
    row = bot._request_journal.get(message.id)
    assert row["status"] == "delivered"
    assert row["response_id"] == "10000"
    assert row["attempts"] == 1
    assert len(message.channel.sent) == 1


def test_failed_journal_insert_never_advances_watermark(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    message = _message(bot)

    def unavailable(*_args, **_kwargs):
        raise OSError("journal unavailable")

    monkeypatch.setattr(bot._request_journal, "accept", unavailable)
    asyncio.run(bot.on_message(message))
    assert bot._watermarks.get(22) is None
    assert message.channel.sent == []


@pytest.mark.parametrize(
    ("control", "reason"),
    [
        ({"bot_enabled": False}, "bot_disabled"),
        ({"blocked_channels": ["22"]}, "blocked_channel"),
        ({"allowed_channels": ["44"]}, "channel_not_allowed"),
        ({"ignore_users": ["11"]}, "ignored_author"),
        ({"reply_mentions": False}, "mention_replies_disabled"),
        ({"reply_to_bots": False}, "bot_author"),
    ],
)
def test_gate_returns_have_terminal_reason(tmp_path, control, reason):
    bot = _bot(tmp_path)
    bot._control.update(control)
    message = _message(bot)
    if reason == "bot_author":
        message.author.bot = True
    asyncio.run(bot.on_message(message))
    row = bot._request_journal.get(message.id)
    assert (row["status"], row["reason"]) == ("suppressed", reason)



def test_ignored_author_skips_capacity_reply_and_plugins(tmp_path):
    bot = _bot(tmp_path, capacity=1)
    bot._control["error_replies"] = True
    bot._blacklist.add("11")
    occupant = _message(bot, mid=100)
    occupant.user_install = True
    bot._request_journal.accept("100", 22, 22, directed=True)
    bot._interaction_requests = {"100": occupant}
    message = _message(bot, mid=101)
    message.user_install = True
    failures = []
    plugins = []
    impl = []

    async def fail(*args, **kwargs):
        failures.append((args, kwargs))

    async def impl_hook(_message):
        impl.append(1)
        return "should_not_run"

    bot._request_failure = fail
    bot._dispatch_plugin_event = lambda *a, **k: plugins.append(a)
    bot._on_message_impl = impl_hook
    asyncio.run(bot.on_message(message))
    assert failures == []
    assert plugins == []
    assert impl == []
    row = bot._request_journal.get(message.id)
    assert (row["status"], row["reason"]) == ("suppressed", "ignored_author")
    assert message.channel.sent == []


@pytest.mark.parametrize(
    ("control", "reason"),
    [
        ({"bot_enabled": False}, "bot_disabled"),
        ({"blocked_channels": ["22"]}, "blocked_channel"),
        ({"allowed_channels": ["44"]}, "channel_not_allowed"),
    ],
)
def test_retired_prefix_notice_obeys_admission_policy(tmp_path, control, reason):
    bot = _bot(tmp_path)
    bot._control.update(control)
    message = _message(bot, content=",help")

    asyncio.run(bot.on_message(message))

    row = bot._request_journal.get(message.id)
    assert (row["status"], row["reason"]) == ("suppressed", reason)
    assert not row["effects_started"]
    assert message.channel.sent == []


def test_retired_prefix_notice_still_guides_allowed_requests(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot, content=",help")

    asyncio.run(bot.on_message(message))

    assert len(message.channel.sent) == 1
    assert "Text-prefix commands are retired" in message.channel.sent[0].content


@pytest.mark.parametrize(
    ("webhooks", "channels", "webhook_id", "channel_id", "responds"),
    [
        ("", "", 77, 22, False),
        ("77", "", 77, 22, False),
        ("", "22", 77, 22, False),
        ("77", "22", 78, 22, False),
        ("77", "22", None, 22, False),
        ("77", "22", 77, 23, False),
        ("77", "22", 77, 22, True),
    ],
)
def test_live_test_webhook_requires_both_allowlists(
    tmp_path, monkeypatch, webhooks, channels, webhook_id, channel_id, responds
):
    monkeypatch.setenv("LIVE_TEST_WEBHOOK_IDS", webhooks)
    monkeypatch.setenv("LIVE_TEST_CHANNEL_IDS", channels)
    bot = _bot(tmp_path)
    bot._control["reply_to_bots"] = False
    message = _message(bot, cid=channel_id)
    message.author.bot = True
    message.webhook_id = webhook_id

    async def run():
        await bot.on_message(message)
        await _drain(bot)

    asyncio.run(run())
    assert bool(message.channel.sent) is responds


def test_same_user_followup_stops_generation_and_answers_only_latest(tmp_path):
    bot = _bot(tmp_path)
    first, second, third = (_message(bot, mid) for mid in (101, 102, 103))
    other = _message(bot, 201)
    other.author = SimpleNamespace(id=22, display_name="Bob", bot=False)
    handled = []

    async def run():
        started = asyncio.Event()

        async def answer(message, _content):
            handled.append(message.id)
            if message.id == 101:
                started.set()
                await asyncio.Event().wait()
            await bot._send_with_slowmode(message.channel, "answer")

        bot._handle_message = answer
        await bot.on_message(first)
        await started.wait()
        await bot.on_message(other)
        assert bot._request_journal.get(first.id)["status"] == "running"
        await bot.on_message(second)
        await bot.on_message(third)
        await _drain(bot)

    asyncio.run(run())
    assert bot._request_journal.get(first.id)["status"] == "superseded"
    assert bot._request_journal.get(second.id)["status"] == "superseded"
    assert bot._request_journal.get(third.id)["status"] == "delivered"
    assert 101 not in handled[1:]
    assert handled[-1] == 103


def test_explicit_stop_supersedes_active_queued_and_persisted(tmp_path):
    bot = _bot(tmp_path, capacity=1)
    messages = [_message(bot, mid) for mid in range(101, 105)]

    async def run():
        started = asyncio.Event()

        async def work(message, _content):
            await bot._mark_request_effect(message)
            started.set()
            await asyncio.Event().wait()

        bot._handle_message = work
        await bot.on_message(messages[0])
        await started.wait()
        for message in messages[1:]:
            await bot.on_message(message)
        stop = _message(bot, 999, content=",stop")
        await bot.on_message(stop)
        await _drain(bot)
        await bot._retry_pending_inbound()

    asyncio.run(run())
    assert all(bot._request_journal.get(m.id)["status"] == "superseded" for m in messages)


def test_retry_before_effect_is_bounded_and_bypasses_receipt_dedup(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    calls = []

    async def failing(msg, _content):
        calls.append(msg.id)
        raise TimeoutError

    bot._handle_message = failing

    async def run():
        await bot.on_message(message)
        await _drain(bot)
        assert bot._request_journal.get(message.id)["status"] == "deferred"
        await bot._retry_pending_inbound()
        await _drain(bot)
        await bot._retry_pending_inbound()

    asyncio.run(run())
    assert calls == [101, 101]
    assert bot._request_journal.get(message.id)["status"] == "failed"


def test_app_retry_uses_live_interaction_instead_of_fetching_it_as_a_message(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    message.user_install = True
    message.response_visibility = "private"
    message.channel.fetch_message = AsyncMock(side_effect=LookupError("not a message ID"))
    calls = []

    async def answer(msg, _content):
        calls.append(msg)
        if len(calls) == 1:
            raise TimeoutError
        await bot._send_with_slowmode(msg.channel, "answer", reply_to=msg)

    bot._handle_message = answer

    async def run():
        await bot.on_message(message)
        await _drain(bot)
        assert bot._request_journal.get(message.id)["status"] == "deferred"
        await bot._retry_pending_inbound()
        await _drain(bot)

    asyncio.run(run())
    assert calls == [message, message]
    assert bot._request_journal.get(message.id)["status"] == "delivered"
    message.channel.fetch_message.assert_not_awaited()
    assert bot._watermarks.get(message.channel.id) is None


def test_queued_app_rechecks_blacklist(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    message.user_install = True
    bot._blacklist.add(str(message.author.id))
    assert bot._queued_request_policy_reason(message) == "ignored_author"


def test_failure_after_effect_never_replays(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    calls = []

    async def uncertain(msg, _content):
        await bot._mark_request_effect(msg)
        calls.append(msg.id)
        raise TimeoutError

    bot._handle_message = uncertain

    async def run():
        await bot.on_message(message)
        await _drain(bot)
        bot._request_journal.recover()
        await bot._retry_pending_inbound()
        await bot.on_message(message)

    asyncio.run(run())
    assert calls == [101]
    assert bot._request_journal.get(message.id)["status"] == "failed"
    assert (
        bot._request_journal.get(message.id)["reason"] == "uncertain_after_effect:TimeoutError"
    )


def test_empty_output_retries_then_sends_confirmed_fallback(tmp_path):
    bot = _bot(tmp_path)
    bot._control["error_replies"] = True
    message = _message(bot)
    bot._handle_message = AsyncMock()

    async def run():
        await bot.on_message(message)
        await _drain(bot)
        await bot._retry_pending_inbound()
        await _drain(bot)

    asyncio.run(run())
    assert bot._handle_message.await_count == 2
    assert bot._request_journal.get(message.id)["status"] == "delivered"
    assert len(message.channel.sent) == 1
    assert "couldn't finish" in message.channel.sent[0].content


def test_forbidden_send_is_not_delivery_or_replayed(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    message.channel.send = AsyncMock(
        side_effect=discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions"
        )
    )
    message.reply = message.channel.send

    async def run():
        await bot.on_message(message)
        await _drain(bot)
        await bot._retry_pending_inbound()

    asyncio.run(run())
    assert bot._request_journal.get(message.id)["status"] == "failed"
    assert bot._request_journal.get(message.id)["response_id"] is None
    # reply() forbidden, then a one-shot channel.send fallback. Not retried.
    assert message.channel.send.await_count == 2


def test_deadline_covers_preparation_and_cleans_typing_context(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    bot._inbound_setting = lambda key, default, low, high: (
        0.02 if key == "live_turn_timeout_seconds" else default
    )
    typing = SimpleNamespace(release=AsyncMock())

    async def preparation(msg, content):
        state = bot._begin_inflight_context(msg, content)
        state["live_typing"] = typing
        bot._replying_channels.add("22")
        await asyncio.Event().wait()

    bot._handle_message = preparation

    async def run():
        await bot.on_message(message)
        await _drain(bot)
        assert _current_inbound.get() is None

    asyncio.run(run())
    assert bot._request_journal.get(message.id)["status"] == "deferred"
    assert bot._inflight_context == {}
    assert bot._active_requests == {}
    assert bot._replying_channels == set()
    typing.release.assert_awaited_once()


def test_preparation_exception_cleans_up_and_records_failure(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)

    async def preparation(msg, content):
        bot._begin_inflight_context(msg, content)
        bot._replying_channels.add("22")
        raise ValueError("invalid preparation")

    bot._handle_message = preparation

    async def run():
        await bot.on_message(message)
        await _drain(bot)

    asyncio.run(run())
    assert bot._request_journal.get(message.id)["status"] == "failed"
    assert bot._active_requests == {}
    assert bot._inflight_context == {}


def test_new_edited_mention_dispatches_once_and_never_reanswers(tmp_path):
    bot = _bot(tmp_path)
    before = _message(bot, directed=False, content="ambient")
    bot._request_journal.accept(before.id, 22, 11)
    bot._request_journal.update(before.id, "suppressed", reason="not_addressed")
    after = _message(bot, content="<@999> answer me")

    async def run():
        await bot._maybe_reply_to_edited_mention(before, after)
        await bot._maybe_reply_to_edited_mention(before, after)
        await _drain(bot)
        await bot._maybe_reply_to_edited_mention(before, after)

    asyncio.run(run())
    assert len(after.channel.sent) == 1
    assert bot._request_journal.get(after.id)["status"] == "delivered"


def test_edited_mentions_can_be_disabled(tmp_path):
    bot = _bot(tmp_path)
    bot._control["respond_to_edited_mentions"] = False
    before = _message(bot, directed=False)
    after = _message(bot, content="<@999> question")
    asyncio.run(bot._maybe_reply_to_edited_mention(before, after))
    assert bot._request_journal.get(after.id) is None


def test_unresolved_reply_parent_retries_instead_of_becoming_chatter(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot, directed=False)
    message.reference = SimpleNamespace(message_id=55, resolved=None)
    parent = SimpleNamespace(author=USER, id=55, reference=None)
    calls = 0

    async def fetch(mid):
        nonlocal calls
        if mid == 55:
            calls += 1
            if calls == 1:
                raise TimeoutError
            return parent
        return message

    message.channel.fetch_message = fetch

    async def run():
        await bot.on_message(message)
        assert bot._request_journal.get(message.id)["status"] == "deferred"
        await bot._retry_pending_inbound()
        await _drain(bot)

    asyncio.run(run())
    assert bot._request_journal.get(message.id)["status"] == "delivered"
    assert calls == 2


def test_sleep_is_explicit_suppression_not_promised_deferral(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    bot._sleep_notified_at = {}
    bot._is_sleeping = lambda: (True, 120)
    bot._request_journal.accept(message.id, 22, 11, directed=True)
    assert asyncio.run(bot._check_sleep_gate(message)) is False
    assert bot._request_journal.get(message.id)["reason"] == "sleep_policy"
    assert bot._request_journal.get(message.id)["status"] == "suppressed"
    assert "ping me again" in message.channel.sent[0].content


def test_recovery_skips_offline_backlog_without_replying(tmp_path):
    bot = _bot(tmp_path)
    history_calls = []
    for cid in range(22, 26):
        messages = [_message(bot, cid * 100 + i, cid) for i in range(1, 6)]
        channel = messages[0].channel
        bot._watermarks.note(cid, cid * 100)

        async def history(*, limit=1, **_kwargs):
            history_calls.append(True)
            for old in []:
                yield old

        channel.history = history
    channels = dict(bot._channels_for_test)
    bot.fetch_channel = AsyncMock(side_effect=lambda cid: channels[cid])
    bot.get_channel = lambda _cid: None
    bot._capture_recovery_snapshot()

    asyncio.run(bot._recover_missed_messages(settle=False))
    assert bot._recovery_cursors == {}
    assert history_calls == []
    assert all(bot._watermarks.get(cid) == cid * 100 + 5 for cid in channels)
    assert all(ch.sent == [] for ch in channels.values())


def test_disconnect_snapshot_does_not_answer_missed_messages(tmp_path):
    bot = _bot(tmp_path)
    old, missed, live = [_message(bot, mid) for mid in (100, 101, 200)]
    bot._watermarks.note(22, old.id)

    async def run():
        await bot.on_disconnect()
        await bot.on_message(live)
        await _drain(bot)
        await bot._recover_missed_messages(settle=False)
        await _drain(bot)

    asyncio.run(run())
    assert bot._request_journal.get(missed.id) is None
    assert bot._request_journal.get(live.id)["status"] == "delivered"
    assert bot._watermarks.get(22) == 200
    assert len(live.channel.sent) == 1
    assert bot._recovery_cursors == {}


def test_recovery_jump_does_not_need_journal_accept(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    message = _message(bot)
    bot._watermarks.note(22, 100)
    bot._capture_recovery_snapshot()
    monkeypatch.setattr(
        bot._request_journal,
        "accept",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk unavailable")),
    )
    asyncio.run(bot._recover_missed_messages(settle=False))
    assert bot._watermarks.get(22) == message.id
    assert bot._recovery_cursors == {}
    assert message.channel.sent == []


def test_restart_drains_accepted_request_but_not_uncertain_tool(tmp_path):
    original = _bot(tmp_path)
    original._request_journal.accept(101, 22, 11, directed=True)
    original._request_journal.accept(102, 22, 11, directed=True)
    original._request_journal.update(102, "running", effects_started=True)
    restarted = _bot(tmp_path)
    message = _message(restarted, 101)
    uncertain = _message(restarted, 102)
    restarted._request_journal.recover()

    async def run():
        await restarted._retry_pending_inbound()
        await _drain(restarted)

    asyncio.run(run())
    assert restarted._request_journal.get(message.id)["status"] == "delivered"
    assert restarted._request_journal.get(uncertain.id)["status"] == "failed"
    assert len(message.channel.sent) == 1


def test_restart_does_not_reset_exhausted_retry_budget(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    journal = bot._request_journal
    journal.accept(message.id, 22, 11, directed=True)
    journal.begin(message.id)
    journal.begin(message.id)
    journal.recover()
    bot._handle_message = AsyncMock()

    async def run():
        await bot._retry_pending_inbound()
        await _drain(bot)

    asyncio.run(run())
    bot._handle_message.assert_not_awaited()
    assert bot._request_journal.get(message.id)["status"] == "failed"
    assert bot._request_journal.get(message.id)["attempts"] == 2


def test_concurrent_rooms_record_only_their_own_delivery(tmp_path):
    bot = _bot(tmp_path)
    first, second = _message(bot, 101, 22), _message(bot, 102, 23)

    async def run():
        await asyncio.gather(bot.on_message(first), bot.on_message(second))
        await _drain(bot)
        assert _current_inbound.get() is None

    asyncio.run(run())
    assert bot._request_journal.get(first.id)["status"] == "delivered"
    assert bot._request_journal.get(second.id)["status"] == "delivered"
    assert len(first.channel.sent) == len(second.channel.sent) == 1


def test_queued_request_rechecks_disabled_policy(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    bot._request_journal.accept(message.id, 22, 11, directed=True)
    bot._request_journal.update(message.id, "queued")
    bot._control["bot_enabled"] = False
    bot._handle_message = AsyncMock()
    asyncio.run(bot._run_reliable_turn(message, message.content))
    bot._handle_message.assert_not_awaited()
    assert bot._request_journal.get(message.id)["reason"] == "bot_disabled"


def test_overlapping_recovery_scans_are_serialized(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    bot._watermarks.note(22, 100)
    bot._capture_recovery_snapshot()
    calls = []

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        original = bot._fetch_inbound_channel

        async def fetch(channel_id):
            calls.append(channel_id)
            entered.set()
            await release.wait()
            return await original(channel_id)

        bot._fetch_inbound_channel = fetch
        scan = asyncio.create_task(bot._recover_missed_messages(settle=False))
        await entered.wait()
        await bot._recover_missed_messages(settle=False)
        release.set()
        await scan
        await _drain(bot)

    asyncio.run(run())
    assert calls == ["22"]
    assert message.channel.sent == []
    assert bot._recovery_cursors == {}


def test_llm_trace_has_inbound_message_id(tmp_path):
    bot = _bot(tmp_path)
    bot.config = SimpleNamespace(DATA_DIR=str(tmp_path))
    bot._trace_lock = asyncio.Lock()
    message = _message(bot)
    asyncio.run(bot._record_llm_trace(message, {"stage": "test"}))
    traces = json.loads((tmp_path / "llm_traces.json").read_text())
    assert traces[-1]["message_id"] == "101"
    assert traces[-1]["channel_id"] == "22"


def test_trace_append_reads_once_and_retains_only_recent_metadata(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    bot.config = SimpleNamespace(DATA_DIR=str(tmp_path))
    bot._trace_lock = asyncio.Lock()
    path = tmp_path / "llm_traces.json"
    path.write_text(json.dumps([{"id": i} for i in range(300)]))
    read_text = type(path).read_text
    reads = []

    def track_read(file, *args, **kwargs):
        if file == path:
            reads.append(file)
        return read_text(file, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", track_read)
    payload = {"tool": "search", "arguments": "private input"}
    asyncio.run(bot._record_llm_trace(_message(bot), payload))
    assert reads == [path]
    traces = json.loads(read_text(path))
    assert len(traces) == 300
    assert traces[0] == {"id": 1}
    assert traces[-1]["payload"] == {"tool": "search"}
    assert "private input" not in json.dumps(traces)


def test_reliability_logs_have_ids_not_message_contents(tmp_path, caplog):
    bot = _bot(tmp_path)
    message = _message(bot, content="private-inbound-content-sentinel")

    async def run():
        await bot.on_message(message)
        await _drain(bot)

    with caplog.at_level("INFO"):
        asyncio.run(run())
    assert "mid=101" in caplog.text
    assert "stage=delivered" in caplog.text
    assert "private-inbound-content-sentinel" not in caplog.text


def test_delivery_preserves_status_and_records_partial_diagnostic(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    bot._request_journal.accept(message.id, 22, 11, directed=True)
    async def run():
        await bot._mark_request_effect(message)
        await bot._record_delivery(message, SimpleNamespace(id=12345))
        await bot._record_request_outcome(
            message, "suppressed", reason="model_no_response:already_answered"
        )
        assert bot._request_journal.get(message.id)["status"] == "delivered"
        await bot._record_request_outcome(message, "delivered", reason="partial_delivery")

    asyncio.run(run())
    row = bot._request_journal.get(message.id)
    assert row["status"] == "delivered"
    assert row["response_id"] == "12345"
    assert row["reason"] == "partial_delivery"


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        ("deferred", "deferred"),
        ("stale", "suppressed"),
        ("queue full", "suppressed"),
        ("superseded", "suppressed"),
        ("channel cleared", "superseded"),
    ],
)
def test_queue_drop_reasons_preserve_durable_overflow(tmp_path, reason, status):
    bot = _bot(tmp_path)
    message = _message(bot)
    bot._request_journal.accept(message.id, 22, 11, directed=True)
    async def run():
        bot._on_reply_queue_drop("22", SimpleNamespace(message=message), reason)
        await bot._request_journal.drain()

    asyncio.run(run())
    assert bot._request_journal.get(message.id)["status"] == status


def test_explicit_command_is_checkpointed_before_execution(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot, content=",stop")
    sends = []

    async def send(content, **_kwargs):
        assert bot._request_journal.get(message.id)["effects_started"] is True
        sends.append(content)
        return SimpleNamespace(id=12345)

    message.channel.send = send
    asyncio.run(bot.on_message(message))
    assert sends == [
        "Text-prefix commands are retired. Use `/help` to see Maxwell's slash commands."
    ]
    row = bot._request_journal.get(message.id)
    assert row["status"] == "suppressed"
    assert row["reason"] == "command"
    assert row["effects_started"] is True


def test_restart_skips_offline_gap_instead_of_answering_it(tmp_path):
    first = _bot(tmp_path)
    first._watermarks.note(22, 100)
    first._watermarks.save()
    first._capture_recovery_snapshot()
    backlog = [_message(first, mid) for mid in (101, 102, 103, 200)]

    async def before_restart():
        await first.on_message(backlog[-1])
        await _drain(first)
        await first._recover_missed_messages(settle=False)
        await _drain(first)

    asyncio.run(before_restart())
    assert first._watermarks.get(22) == 200
    assert len(backlog[0].channel.sent) == 1

    restarted = _bot(tmp_path)
    restarted._channels_for_test[22] = backlog[0].channel
    restarted._watermarks.load()
    restarted._capture_recovery_snapshot()
    restarted._request_journal.recover()

    async def after_restart():
        await restarted._recover_missed_messages(settle=False)
        await _drain(restarted)

    asyncio.run(after_restart())
    assert restarted._watermarks.get(22) == 200
    assert restarted._request_journal.get(backlog[2].id) is None
    assert len(backlog[0].channel.sent) == 1


def test_offline_journal_rows_are_abandoned_not_answered(tmp_path):
    bot = _bot(tmp_path)
    bot._process_started_at = time.time()
    message = _message(bot)
    bot._request_journal.accept(message.id, 22, 11, directed=True)
    # Pretend the receipt is from the previous process.
    import sqlite3

    path = bot._request_journal.path
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE requests SET created_at = ? WHERE message_id = ?",
            (bot._process_started_at - 60, str(message.id)),
        )
        db.commit()
    bot._request_journal.recover()
    dropped = bot._abandon_offline_inbound()
    assert dropped == 1
    asyncio.run(bot._retry_pending_inbound())
    assert bot._request_journal.get(message.id)["reason"] == "stale_offline"
    assert message.channel.sent == []


def test_pending_sweep_reaches_new_rooms_beyond_busy_first_page(tmp_path):
    bot = _bot(tmp_path)
    journal = bot._request_journal
    for mid in range(1, 1002):
        journal.accept(mid, 22, 11, directed=True)
        bot._inbound_processing.add(str(mid))
    waiting = _message(bot, 1002, 23)
    journal.accept(waiting.id, 23, 11, directed=True)

    async def run():
        await bot._retry_pending_inbound()
        assert bot._request_journal.get(waiting.id)["status"] == "received"
        newer = _message(bot, 1003, 24)
        journal.accept(newer.id, 24, 11, directed=True)
        await bot._retry_pending_inbound()
        await _drain(bot)
        assert bot._request_journal.get(waiting.id)["status"] == "delivered"
        assert bot._request_journal.get(newer.id)["status"] == "received"
        # A fresh, bounded sweep includes the newly arrived room.
        await bot._retry_pending_inbound()
        await bot._retry_pending_inbound()
        await _drain(bot)
        assert bot._request_journal.get(newer.id)["status"] == "delivered"

    asyncio.run(run())


def test_command_exception_after_effect_is_terminal_not_retried(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot, content=",stop")
    message.channel.send = AsyncMock(side_effect=TimeoutError)

    async def run():
        await bot.on_message(message)
        count = message.channel.send.await_count
        await bot._retry_pending_inbound()
        assert message.channel.send.await_count == count

    asyncio.run(run())
    row = bot._request_journal.get(message.id)
    assert row["status"] == "failed"
    assert row["effects_started"] is True


def test_provider_call_receives_request_id_for_local_trace(tmp_path):
    bot = _bot(tmp_path)
    message = _message(bot)
    bot._night_fallback_kwargs = dict
    bot.ai_provider = SimpleNamespace(
        generate_response=AsyncMock(return_value="answer"), model="configured-model"
    )

    async def run():
        token = _current_inbound.set(message)
        try:
            assert await bot._generate_response([]) == "answer"
        finally:
            _current_inbound.reset(token)

    asyncio.run(run())
    bot.ai_provider.generate_response.assert_awaited_once_with([], timeout=3600, request_id="101")


def test_completed_tool_then_empty_output_gets_ack_without_reexecuting(tmp_path):
    bot = _bot(tmp_path)
    bot._control["error_replies"] = True
    message = _message(bot)
    tool = SimpleNamespace(execute=AsyncMock(return_value="read completed"))

    async def handle(msg, _content):
        await bot._invoke_request_tool(msg, "fetch_url", tool, url="https://example.org")

    bot._handle_message = handle

    async def run():
        await bot.on_message(message)
        await _drain(bot)
        await bot._retry_pending_inbound()

    asyncio.run(run())
    tool.execute.assert_awaited_once()
    assert len(message.channel.sent) == 1
    assert "won't repeat those actions" in message.channel.sent[0].content
    assert bot._request_journal.get(message.id)["status"] == "delivered"
    assert bot._request_journal.get(message.id)["attempts"] == 1


def test_completed_tool_then_failed_send_gets_no_second_send(tmp_path):
    bot = _bot(tmp_path)
    bot._control["error_replies"] = True
    message = _message(bot)
    tool = SimpleNamespace(execute=AsyncMock(return_value="read completed"))
    message.channel.send = AsyncMock(side_effect=discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing permissions"
    ))

    async def handle(msg, _content):
        await bot._invoke_request_tool(msg, "fetch_url", tool)
        await bot._send_with_slowmode(msg.channel, "answer")

    bot._handle_message = handle

    async def run():
        await bot.on_message(message)
        await _drain(bot)
        await bot._retry_pending_inbound()

    asyncio.run(run())
    tool.execute.assert_awaited_once()
    message.channel.send.assert_awaited_once()
    assert bot._request_journal.get(message.id)["status"] == "failed"


def test_uncertain_tool_result_does_not_enable_fallback_send(tmp_path):
    bot = _bot(tmp_path)
    bot._control["error_replies"] = True
    message = _message(bot)
    tool = SimpleNamespace(execute=AsyncMock(return_value="Error: outcome unknown"))

    async def handle(msg, _content):
        await bot._invoke_request_tool(msg, "fetch_url", tool)

    bot._handle_message = handle

    async def run():
        await bot.on_message(message)
        await _drain(bot)
        await bot._retry_pending_inbound()

    asyncio.run(run())
    tool.execute.assert_awaited_once()
    assert message.channel.sent == []
    assert bot._request_journal.get(message.id)["status"] == "failed"


@pytest.mark.parametrize("prior_watermark", [None, 100, 200])
def test_failed_receipt_floor_survives_new_live_message_and_restart(
    tmp_path, monkeypatch, prior_watermark
):
    bot = _bot(tmp_path)
    missing, newer = _message(bot, 101), _message(bot, 102)
    if prior_watermark is not None:
        bot._watermarks.note(22, prior_watermark)
        bot._watermarks.save()
    accept = bot._request_journal.accept

    def fail_missing_once(mid, *args, **kwargs):
        if str(mid) == "101":
            raise OSError("receipt unavailable")
        return accept(mid, *args, **kwargs)

    monkeypatch.setattr(bot._request_journal, "accept", fail_missing_once)

    async def before_restart():
        await bot.on_message(missing)
        await bot.on_message(newer)
        await _drain(bot)
        bot._watermarks.save()

    asyncio.run(before_restart())
    assert bot._request_journal.get(missing.id) is None
    assert bot._watermarks.get(22) == prior_watermark
    assert bot._recovery_cursors["22"] == 100

    restarted = _bot(tmp_path)
    restarted._channels_for_test[22] = missing.channel
    restarted._watermarks.load()
    restarted._capture_recovery_snapshot()
    restarted._request_journal.recover()

    async def after_restart():
        await restarted._recover_missed_messages(settle=False)
        await _drain(restarted)

    asyncio.run(after_restart())
    assert restarted._request_journal.get(missing.id) is None
    assert len(missing.channel.sent) == 1
    assert json.loads((tmp_path / "inbound_recovery_floors.json").read_text()) == {}


def test_receipt_failure_during_empty_gap_page_cannot_clear_new_floor(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    message = _message(bot)
    bot._watermarks.note(22, 100)
    bot._capture_recovery_snapshot()

    def failed_accept(*_args, **_kwargs):
        raise OSError("receipt unavailable")

    monkeypatch.setattr(bot._request_journal, "accept", failed_accept)

    async def history(**_kwargs):
        await bot.on_message(message)
        for old in []:
            yield old

    message.channel.history = history
    asyncio.run(bot._recover_missed_messages(settle=False))
    assert bot._recovery_cursors == {}
    floors_path = tmp_path / "inbound_recovery_floors.json"
    assert (not floors_path.exists()) or json.loads(floors_path.read_text()) == {}
    assert message.channel.sent == []


@pytest.mark.parametrize("forbidden", [False, True])
def test_failed_retry_fetch_cannot_fail_concurrent_live_turn(tmp_path, forbidden):
    bot = _bot(tmp_path)
    message = _message(bot)
    bot._request_journal.accept(message.id, 22, 11, directed=True)

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def handle(msg, _content):
            started.set()
            await release.wait()
            await bot._send_with_slowmode(msg.channel, "answer")

        async def fetch(_mid):
            await bot.on_message(message)
            await started.wait()
            if forbidden:
                raise discord.Forbidden(
                    SimpleNamespace(status=403, reason="Forbidden"), "permissions"
                )
            raise TimeoutError

        bot._handle_message = handle
        message.channel.fetch_message = fetch
        await bot._retry_pending_inbound()
        assert bot._request_journal.get(message.id)["status"] == "running"
        assert bot._request_journal.get(message.id)["attempts"] == 1
        release.set()
        await _drain(bot)

    asyncio.run(run())
    assert bot._request_journal.get(message.id)["status"] == "delivered"
    assert len(message.channel.sent) == 1


@pytest.mark.parametrize("change", ["processing", "terminal", "effects", "updated"])
def test_retry_fetch_failure_preserves_newer_receipt_owner(tmp_path, change):
    bot = _bot(tmp_path)
    message = _message(bot)
    journal = bot._request_journal
    journal.accept(message.id, 22, 11, directed=True)
    original = journal.get(message.id)
    if change == "processing":
        bot._inbound_processing.add(str(message.id))
    elif change == "terminal":
        journal.update(message.id, "superseded", reason="explicit_stop")
    elif change == "effects":
        journal.update(message.id, "running", effects_started=True)
    else:
        journal.update(message.id, "deferred", reason="live_retry")
    expected = journal.get(message.id)
    asyncio.run(bot._pending_fetch_failed(original, message, TimeoutError()))
    assert journal.get(message.id) == expected


def test_global_reply_capacity_defers_to_journal_and_retries(tmp_path):
    bot = _bot(tmp_path, capacity=8)
    bot._reply_queue.max_outstanding = 1
    first = _message(bot, mid=101, cid=22)
    second = _message(bot, mid=102, cid=23)
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def answer(message, _content):
        if message.id == first.id:
            first_started.set()
            await release_first.wait()
        await bot._send_with_slowmode(message.channel, "answer", reply_to=message)

    bot._handle_message = answer

    async def run():
        await bot.on_message(first)
        await first_started.wait()
        await bot.on_message(second)
        deferred = bot._request_journal.get(second.id)
        assert deferred["status"] == "deferred"
        assert deferred["reason"] == "global_queue_capacity"
        assert bot._reply_queue.full
        assert bot._reply_queue.stats()["outstanding"] == 1
        assert not bot._reply_queue.contains(second.channel.id, second.id)
        await bot._retry_pending_inbound()
        assert second.channel.fetch_message.await_count == 0

        release_first.set()
        await _drain(bot)
        assert bot._request_journal.get(first.id)["status"] == "delivered"

        # The normal journal recovery loop fetches the deferred Discord
        # message once the process-wide in-memory slot is available.
        await bot._retry_pending_inbound()
        await _drain(bot)
        assert bot._request_journal.get(second.id)["status"] == "delivered"
        assert [entry.content for entry in second.channel.sent] == ["answer"]

    asyncio.run(run())


def test_busy_journal_yields_but_commits_before_discord_send(tmp_path):
    import sqlite3

    bot = _bot(tmp_path)
    message = _message(bot)
    journal = bot._request_journal
    journal.accept(message.id, 22, 11, directed=True)
    blocker = sqlite3.connect(journal.path)
    blocker.execute("BEGIN IMMEDIATE")
    original_send = message.channel.send

    async def send(*args, **kwargs):
        with sqlite3.connect(journal.path) as db:
            assert db.execute(
                "SELECT effects_started FROM requests WHERE message_id=?",
                (str(message.id),),
            ).fetchone()[0] == 1
        return await original_send(*args, **kwargs)

    message.channel.send = send
    message.reply = send

    async def run():
        token = _current_inbound.set(message)
        try:
            delivery = asyncio.create_task(
                bot._send_with_slowmode(message.channel, "answer", reply_to=message))
            await asyncio.sleep(0)
            assert message.channel.sent == []
            blocker.rollback()
            await delivery
        finally:
            _current_inbound.reset(token)

    try:
        asyncio.run(run())
        row = journal.get(message.id)
        assert row["status"] == "delivered" and row["effects_started"]
        assert row["response_id"] == str(message.channel.sent[0].id)
    finally:
        blocker.close()
        journal.close()


def test_same_user_cancel_during_journal_begin_is_durable(tmp_path, monkeypatch):
    import sqlite3
    import threading

    bot = _bot(tmp_path)
    message, replacement = _message(bot, 101), _message(bot, 102)
    journal = bot._request_journal
    journal.accept(message.id, 22, 11, directed=True)
    journal.update(message.id, "queued")
    blocker = sqlite3.connect(journal.path)
    blocker.execute("BEGIN IMMEDIATE")
    entered = threading.Event()
    original_begin = journal.begin

    def begin(mid):
        entered.set()
        original_begin(mid)

    monkeypatch.setattr(journal, "begin", begin)

    async def run():
        turn = asyncio.create_task(bot._run_reliable_turn(message, message.content))
        try:
            assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3)
            bot._interrupt_same_user(replacement)
            blocker.rollback()
            with pytest.raises(asyncio.CancelledError):
                await turn
            await journal.drain()
            assert journal.get(message.id)["status"] == "superseded"
            assert message.channel.sent == []
            assert not bot._active_requests and not bot._active_request_messages
        finally:
            blocker.rollback()
            if not turn.done():
                turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)

    try:
        asyncio.run(run())
    finally:
        blocker.close()
        journal.close()


def _slash_message(bot, mid=101):
    from maxwell.discord.user_install import UserInstallSession

    followup = SimpleNamespace(payloads=[])

    async def send(content=None, **kwargs):
        followup.payloads.append(content)
        return SimpleNamespace(id=20000 + len(followup.payloads), content=content)

    followup.send = send
    interaction = SimpleNamespace(
        id=mid,
        channel_id=22,
        channel=SimpleNamespace(id=22, name="chat"),
        guild=None,
        user=SimpleNamespace(id=11),
        response=SimpleNamespace(is_done=lambda: True),
        followup=followup,
    )
    message = _message(bot, mid)
    message.user_install = True
    message._session = UserInstallSession(interaction, visibility="public")
    bot._request_journal.accept(mid, 22, 11, directed=True)
    bot._request_journal.update(mid, "queued")
    return message, followup


def test_reliable_turn_always_answers_a_slash_interaction_on_error(tmp_path):
    from maxwell.discord.user_install import INTERACTION_FALLBACK_TEXT

    bot = _bot(tmp_path)
    message, followup = _slash_message(bot)
    bot._handle_message = AsyncMock(side_effect=RuntimeError("boom"))
    asyncio.run(bot._run_reliable_turn(message, "question"))
    assert followup.payloads == [INTERACTION_FALLBACK_TEXT]
    assert bot._request_journal.get(message.id)["status"] == "failed"


def test_reliable_turn_answers_a_cancelled_slash_interaction(tmp_path):
    from maxwell.discord.user_install import INTERACTION_STOPPED_TEXT

    bot = _bot(tmp_path)
    message, followup = _slash_message(bot)

    async def run():
        started = asyncio.Event()

        async def hang(_message, _content):
            started.set()
            await asyncio.Event().wait()

        bot._handle_message = hang
        turn = asyncio.create_task(bot._run_reliable_turn(message, "question"))
        await started.wait()
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        await bot._request_journal.drain()

    asyncio.run(run())
    assert followup.payloads == [INTERACTION_STOPPED_TEXT]
    # Answered now, so no later retry may post a second reply.
    assert bot._request_journal.get(message.id)["status"] == "failed"


def test_reliable_turn_adds_no_fallback_after_a_delivered_slash_answer(tmp_path):
    bot = _bot(tmp_path)
    message, followup = _slash_message(bot)

    async def answer(msg, _content):
        sent = await msg._session.send("the answer")
        await bot._record_delivery(msg, sent)

    bot._handle_message = answer
    asyncio.run(bot._run_reliable_turn(message, "question"))
    assert followup.payloads == ["the answer"]


def test_turn_metrics_capture_slash_failure_without_content(tmp_path, monkeypatch):
    from maxwell.usage import metrics as usage_metrics
    from maxwell.diagnostics_safety import log_context

    events = []
    monkeypatch.setattr(usage_metrics, "record_event", lambda *args, **fields: events.append((args, fields)))
    bot = _bot(tmp_path)
    bot.config = SimpleNamespace(DATA_DIR=str(tmp_path))
    message, _ = _slash_message(bot)
    bot._handle_message = AsyncMock(side_effect=RuntimeError("private detail"))
    asyncio.run(bot._run_reliable_turn(message, "private content"))
    args, fields = next(event for event in events if event[0][1] == "turn")
    assert args == (str(tmp_path), "turn")
    assert fields["trigger"] == "interaction"
    assert fields["outcome"] == "failed"
    assert fields["error_type"] == "RuntimeError"
    assert fields["duration_ms"] >= 0
    assert "private" not in repr(fields)
    assert not log_context.get()


def test_model_metrics_capture_usage_and_byok_failure(tmp_path, monkeypatch):
    from maxwell.usage import metrics as usage_metrics
    import bot_parts.ai as ai

    events = []
    monkeypatch.setattr(usage_metrics, "record_event", lambda *args, **fields: events.append((args, fields)))
    monkeypatch.setattr(ai, "typing_resume", AsyncMock())
    bot = _bot(tmp_path)
    bot.config = SimpleNamespace(DATA_DIR=str(tmp_path), AI_MODEL="trusted-model")
    result = SimpleNamespace(usage={"prompt_tokens": 12, "completion_tokens": 3},
                             model="trusted-model", provider="primary")
    bot.ai_provider = SimpleNamespace(generate_response=AsyncMock(return_value=result))

    async def exercise():
        token = _current_inbound.set(_message(bot))
        try:
            assert await bot._generate_response([{"content": "private content"}]) is result
            personal = SimpleNamespace(
                policy=SimpleNamespace(sensitive_credentials=True),
                generate_response=AsyncMock(side_effect=RuntimeError("secret")),
            )
            with pytest.raises(RuntimeError):
                await bot._generate_response([], provider=personal)
        finally:
            _current_inbound.reset(token)

    asyncio.run(exercise())
    success, failure = [fields for args, fields in events if args[1] == "model"]
    assert success["tokens_in"] == 12 and success["tokens_out"] == 3
    assert success["model"] == "trusted-model" and success["success"] is True
    assert failure["error_type"] == "RuntimeError" and failure["success"] is False
    assert (failure["model"], failure["provider"], failure["route"]) == ("byok", "byok", "byok")
    assert "private" not in repr(events) and "secret" not in repr(events)


def test_turn_correlation_is_unique_inherited_and_reset(tmp_path, monkeypatch):
    from maxwell.diagnostics_safety import log_context
    from maxwell.usage import metrics as usage_metrics

    monkeypatch.setattr(usage_metrics, "record_event", lambda *args, **kwargs: None)
    bot = _bot(tmp_path)
    bot.config = SimpleNamespace(DATA_DIR=str(tmp_path))
    seen = []

    async def handle(_message, _content):
        async def child():
            return log_context.get().copy()
        parent = log_context.get().copy()
        inherited = await asyncio.create_task(child())
        assert parent == inherited
        seen.append(parent)

    bot._handle_message = handle

    async def run():
        for mid in (101, 102):
            message, _ = _slash_message(bot, mid)
            await bot._run_reliable_turn(message, "private")
            assert not log_context.get()

    asyncio.run(run())
    assert len({item["correlation_id"] for item in seen}) == 2
    assert all(item["trigger"] == "interaction" and "user_id" not in item for item in seen)


@pytest.mark.parametrize("denial", ["disabled", "private", "schema"])
def test_denied_tool_keeps_effect_checkpoint_clear_and_delivers_fallback(tmp_path, denial):
    bot = _bot(tmp_path)
    bot._control["error_replies"] = True
    message = _message(bot)
    name = "reminder" if denial == "private" else "fetch_url"
    tool = SimpleNamespace(
        tool_name=name,
        execute=AsyncMock(),
        get_parameters=lambda: {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
        },
    )
    arguments = {"value": "invalid"} if denial == "schema" else {}
    if denial == "disabled":
        bot._control["disabled_tools"] = [name]
    elif denial == "private":
        message.response_visibility = "private"

    async def handle(msg, _content):
        with pytest.raises(PermissionError, match="refused:"):
            await bot._invoke_request_tool(msg, name, tool, **arguments)
        assert not bot._request_journal.get(msg.id)["effects_started"]
        raise PermissionError("refused: tool did not run")

    bot._handle_message = handle

    async def run():
        try:
            await bot.on_message(message)
            await _drain(bot)
            await bot._retry_pending_inbound()
            tool.execute.assert_not_awaited()
            assert [sent.content for sent in message.channel.sent] == [
                "I couldn't finish that request. Please try again."
            ]
            assert bot._request_journal.get(message.id)["status"] == "delivered"
        finally:
            await bot._reply_queue.close()
            bot._request_journal.close()

    asyncio.run(run())


def test_delayed_replacement_is_not_superseded_by_another_author(tmp_path):
    bot = _bot(tmp_path, capacity=8)
    blocker, alice_old, bob_old, alice_new, bob_new = (
        _message(bot, mid) for mid in range(100, 105)
    )
    blocker.author = SimpleNamespace(id=33, display_name="Carol", bot=False)
    for message in (bob_old, bob_new):
        message.author = SimpleNamespace(id=22, display_name="Bob", bot=False)
    handled = []

    async def run():
        started, release_turn, paused, release_admission = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )

        async def answer(message, _content):
            handled.append(message.id)
            if message is blocker:
                started.set()
                await release_turn.wait()
            await bot._send_with_slowmode(
                message.channel, f"answer {message.id}", reply_to=message
            )

        async def resolve_chain(message):
            if message is alice_new:
                paused.set()
                await release_admission.wait()

        bot._handle_message = answer
        bot._ensure_reply_chain_resolved = resolve_chain
        admission = None
        try:
            await bot.on_message(blocker)
            await started.wait()
            await bot.on_message(alice_old)
            await bot.on_message(bob_old)
            admission = asyncio.create_task(bot.on_message(alice_new))
            await paused.wait()
            await bot.on_message(bob_new)
            release_admission.set()
            await admission
            release_turn.set()
            await _drain(bot)
            assert handled == [blocker.id, bob_new.id, alice_new.id]
            for message in (alice_old, bob_old):
                assert bot._request_journal.get(message.id)["status"] == "superseded"
            for message in (blocker, alice_new, bob_new):
                assert bot._request_journal.get(message.id)["status"] == "delivered"
        finally:
            release_admission.set()
            release_turn.set()
            if admission is not None:
                await admission
            await bot._reply_queue.close()
            bot._request_journal.close()

    asyncio.run(asyncio.wait_for(run(), timeout=5))

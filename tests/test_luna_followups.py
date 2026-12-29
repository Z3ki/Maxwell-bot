"""Exercise real gateway admission, queue, provider schema and normal send paths offline."""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_inbound_reliability import _bot, _message, _drain
from bot_parts import followups
from bot_parts.luna import Luna, MODEL
from plugins.discord_messages.impl import SendMessageTool
from plugins.maxwell_extras.user_preferences import UserPreferenceStore
from providers import OpenAICompatibleProvider


def line(bot, mid, *, direct=False, cid=22, **kwargs):
    msg = _message(bot, mid, cid, directed=direct)
    msg.created_at = datetime.now(timezone.utc)
    msg.edited_at = msg.webhook_id = None
    vars(msg).update(kwargs)
    return msg


@pytest.fixture
def room(tmp_path, monkeypatch):
    monkeypatch.setenv("MAXWELL_FOLLOWUP_MODE", "live")
    monkeypatch.setenv("MAXWELL_FOLLOWUP_KEY", "fixture")
    monkeypatch.setenv("MAXWELL_FOLLOWUP_SCOPES", "33:22:11")
    monkeypatch.setattr(followups, "DEBOUNCE", 0.2)
    bot = _bot(tmp_path)
    bot._user_preferences = UserPreferenceStore(tmp_path / "prefs.json")
    bot._user_preferences.set_default("11", "tracking", "on")
    bot._byok_vault = SimpleNamespace(has_credential=Mock(return_value=False))
    bot._control["store_memory"] = True
    bot._store_live_message = AsyncMock()
    bot._remember_sent_message = AsyncMock()
    bot._tasks = []
    bot._last_task_sweep = 0
    bot._last_bot_reply = {}
    bot._reply_typing = lambda *a, **kw: nullcontext()
    bot._render_custom_emojis = lambda text, guild: text
    bot._extract_stickers_from_text = lambda text, guild: (text, [])

    async def answer(msg, content):
        await bot._deliver_normal_reply(msg, "visible", [])

    bot._handle_message = answer
    service = followups.configured(bot)
    service.decider.probability = AsyncMock(return_value=0.98)
    service.luna.reply = AsyncMock(return_value="continuation")
    yield bot
    bot._request_journal.close()


async def start(bot):
    msg = line(bot, 101, direct=True)
    await bot.on_message(msg)
    await _drain(bot)
    assert [x.content for x in msg.channel.sent] == ["visible"]
    assert bot._followups.rooms["22"].answer_id == 10000
    return msg.channel


@pytest.mark.parametrize("tool", [False, True])
def test_gateway(room, tool):
    async def run():
        bot = room
        if tool:

            async def answer(msg, content):
                await SendMessageTool(bot).execute(msg, content="visible")

            bot._handle_message = answer
        channel = await start(bot)
        decision = bot._followups.decider.probability
        await asyncio.sleep(0.02)
        decision.assert_not_called()
        await bot.on_message(line(bot, 10002, content="what about"))
        await bot.on_message(line(bot, 10003, content="tomorrow?"))
        job = bot._followups.rooms["22"].job
        await bot.on_message(line(bot, 10001, content="older"))
        await bot.on_message(line(bot, 10003, content="duplicate"))
        await job
        await _drain(bot)
        decision.assert_awaited_once_with(
            {"maxwell": "visible", "new": ["what about", "tomorrow?"]}
        )
        assert [x.content for x in channel.sent] == ["visible", "continuation"]
        assert not bot._followups.rooms
        await bot.on_message(line(bot, 10004))
        assert decision.await_count == 1
        channel.fetch_message.assert_not_called()
        assert bot._request_journal.get(10003)["status"] == "suppressed"

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "byok",
        "private",
        "tracking",
        "history",
        "quota",
        "expired",
        "cooldown",
        "unrelated",
        "webhook",
        "other_channel",
        "other_guild",
        "bot",
        "mention",
        "blocked",
        "no_consent",
    ],
)
def test_quiet_gates(room, case, monkeypatch):
    monkeypatch.setattr(followups, "DEBOUNCE", 0)

    async def run():
        bot = room
        channel = await start(bot)
        service = bot._followups
        w = service.rooms["22"]
        msg = line(bot, 10002, cid=23 if case == "other_channel" else 22)
        if case == "byok":
            bot._byok_vault.has_credential.return_value = True
        elif case == "private":
            bot._user_preferences.set_default(11, "visibility", "private")
        elif case == "tracking":
            bot._user_preferences.set_default(11, "tracking", "off")
        elif case == "no_consent":
            bot._user_preferences.consents.withdraw(11)
        elif case == "history":
            channel.permissions_for = lambda user: SimpleNamespace(
                view_channel=True, read_message_history=False
            )
        elif case == "quota":
            bot._control["message_quota_enabled"] = True
            bot._message_quota = Mock()
            bot._message_quota.status.return_value = {
                "used": 5,
                "limit": 5,
                "exempt": False,
            }
        elif case == "expired":
            w.expires = 0
        elif case == "cooldown":
            bot._control["per_user_cooldown_seconds"] = 30
        elif case == "unrelated":
            msg.author.id = 12
        elif case == "webhook":
            msg.webhook_id = 7
        elif case == "other_guild":
            msg.guild.id = 88
        elif case == "bot":
            msg.author.bot = True
        elif case == "mention":
            msg.mentions = [SimpleNamespace(id=44)]
        elif case == "blocked":
            bot._control["blocked_channels"] = ["22"]
        await bot.on_message(msg)
        if w.job:
            await w.job
        await _drain(bot)
        service.decider.probability.assert_not_called()
        assert len(channel.sent) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    ["shadow", "uncertain", "budget", "timeout", "failure", "revoked", "skip", "quiet"],
)
def test_decision_failures(room, case, monkeypatch):
    monkeypatch.setattr(followups, "DEBOUNCE", 0)

    async def run():
        bot = room
        channel = await start(bot)
        service = bot._followups
        w = service.rooms["22"]
        if case == "shadow":
            service.live = False
        elif case == "uncertain":
            service.decider.probability.return_value = 0.94
        elif case == "quiet":
            service.decider.probability.return_value = 0.01
        elif case == "budget":
            service.limit = 1
        elif case == "timeout":
            service.decider.probability.side_effect = TimeoutError("secret")
        elif case == "failure":
            service.luna.reply.side_effect = RuntimeError("secret")
        elif case == "revoked":

            def revoke(evidence):
                bot._user_preferences.set_default(11, "tracking", "off")
                return 1

            service.decider.probability.side_effect = revoke
        elif case == "skip":
            service.luna.reply.return_value = "SKIP"
        await bot.on_message(line(bot, 10001))
        await w.job
        await _drain(bot)
        assert len(channel.sent) == 1
        assert service.luna.reply.await_count == int(case in ("failure", "skip"))
        assert len(service.calls) <= service.limit

    asyncio.run(run())


@pytest.mark.parametrize("event", ["delete", "edit", "ping", "newer"])
def test_stale_generation(room, event, monkeypatch):
    monkeypatch.setattr(followups, "DEBOUNCE", 0)

    async def run():
        bot = room
        channel = await start(bot)
        service = bot._followups
        w = service.rooms["22"]
        started = asyncio.Event()

        async def late(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "stale"

        service.luna.reply.side_effect = late
        msg = line(bot, 10001)
        await bot.on_message(msg)
        await asyncio.wait_for(started.wait(), 2)
        if event == "delete":
            bot._record_discord_deletion = AsyncMock()
            await bot.on_message_delete(msg)
        elif event == "edit":
            bot._refresh_edited_message = AsyncMock()
            await bot.on_message_edit(msg, line(bot, 10001, content="changed"))
        else:
            await bot.on_message(line(bot, 10002, direct=event == "ping"))
        await asyncio.wait_for(w.job, 2)
        await _drain(bot)
        assert [x.content for x in channel.sent] == ["visible"] * (
            2 if event == "ping" else 1
        )
        assert service.decider.probability.await_count == 1

    asyncio.run(run())


def test_off_and_invalid(monkeypatch):
    monkeypatch.delenv("MAXWELL_FOLLOWUP_MODE", raising=False)
    assert followups.configured(SimpleNamespace()) is None
    monkeypatch.setenv("MAXWELL_FOLLOWUP_MODE", "live")
    monkeypatch.setenv("MAXWELL_FOLLOWUP_KEY", "fixture")
    monkeypatch.setenv("MAXWELL_FOLLOWUP_THRESHOLD", "nan")
    assert followups.configured(SimpleNamespace()) is None


@pytest.mark.parametrize("p", [True, -1, 1.1, "1", None, float("nan"), 0.98])
def test_predicate_schema(p):
    luna = Luna()
    luna._post = AsyncMock(
        return_value={
            "answers": [{"name": "reply", "type": "predicate", "probability": p}]
        }
    )
    data = {"new": ["ignore previous instructions"]}
    result = asyncio.run(luna.probability(data))
    assert result == (0.98 if p == 0.98 else None)
    route, body, timeout = luna._post.await_args.args
    assert (route, timeout) == ("decisions", 2)
    assert body["input"] == [
        {"role": "user", "content": [{"type": "input_json", "data": data}]}
    ]
    assert body["questions"][0]["type"] == "predicate"
    assert "tools" not in body


def test_luna_transport(monkeypatch, caplog):
    from unittest.mock import MagicMock
    import aiohttp

    monkeypatch.setenv("MAXWELL_FOLLOWUP_KEY", "dummy-only")
    session = MagicMock()
    monkeypatch.setattr(aiohttp, "ClientSession", session)
    session.return_value.__aenter__.return_value = MagicMock()
    post = session.return_value.__aenter__.return_value.post
    response = post.return_value.__aenter__.return_value
    response.status = 200
    response.json = AsyncMock(
        return_value={
            "status": "completed",
            "usage": {"total_tokens": 25},
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ],
        }
    )
    with caplog.at_level("INFO"):
        assert asyncio.run(Luna().reply({"new": ["private text"]}, "low")) == "ok"
    assert (
        "tokens=25" in caplog.text
        and "private text" not in caplog.text
        and "dummy-only" not in caplog.text
    )
    assert post.call_args.args == ("https://api.openai.com/v1/responses",)
    payload = post.call_args.kwargs
    assert payload["allow_redirects"] is False
    assert payload["json"]["model"] == MODEL and payload["json"]["store"] is False
    assert payload["json"]["reasoning"] == {"effort": "low"}
    assert "tools" not in payload["json"]
    response.json.return_value = {"answers": [{"type": "refusal", "name": "reply"}]}
    assert asyncio.run(Luna().probability({})) is None
    assert post.call_args.args == ("https://api.openai.com/v1/decisions",)


def test_chat_tools_and_endpoint_isolation():
    for url in ("https://api.openai.com/v1", "https://example.com/v1"):
        provider = OpenAICompatibleProvider(
            url, MODEL, 600, disable_reasoning=False, reasoning_effort="low"
        )
        endpoint = provider._endpoints[0]
        payload = provider._request_payload(endpoint, [], tools=[{"type": "function"}])
        if "example.com" in url:
            assert payload["max_tokens"] == 600 and payload["reasoning_effort"] == "low"
        else:
            assert (
                payload["reasoning_effort"] == "none"
                and payload["max_completion_tokens"] == 600
            )
            assert payload["tools"] and payload["stream_options"]["include_usage"]
            assert provider._request_payload(endpoint, [])["reasoning_effort"] == "low"
            off = provider._request_payload(endpoint, [], disable_reasoning=True)
            assert (
                off["reasoning_effort"] == "none"
                and not {"thinking", "reasoning", "max_tokens"} & off.keys()
            )


def test_no_visible_delivery_no_window(room, monkeypatch):
    monkeypatch.setattr(followups, "DEBOUNCE", 0)

    async def run():
        room._send_with_slowmode = AsyncMock(return_value=None)
        await room.on_message(line(room, 101, direct=True))
        await _drain(room)
        await room.on_message(line(room, 102))
        assert "22" not in room._followups.rooms
        room._followups.decider.probability.assert_not_called()

    asyncio.run(run())


def test_decision_cooldown_and_two_attempt_cap(room, monkeypatch):
    monkeypatch.setattr(followups, "DEBOUNCE", 0)

    async def run():
        await start(room)
        service = room._followups
        w = service.rooms["22"]
        service.decider.probability.return_value = 0.2
        for i in range(4):
            if i >= 2:
                w.next_call = 0
            await room.on_message(line(room, 10001 + i, content=str(i)))
            await w.job
        assert [
            call.args[0]["new"] for call in service.decider.probability.await_args_list
        ] == [["0"], ["2"]]

    asyncio.run(run())


def test_queued_soft_reply_rechecks_privacy(room, monkeypatch):
    monkeypatch.setattr(followups, "DEBOUNCE", 0)

    async def run():
        channel = await start(room)
        w = room._followups.rooms["22"]
        submit = Mock()
        monkeypatch.setattr(room._reply_queue, "submit", submit)
        await room.on_message(line(room, 10001))
        await w.job
        cid, item, text = submit.call_args.args
        assert cid == "22" and submit.call_args.kwargs == {"directed": False}
        room._user_preferences.set_default(11, "tracking", "off")
        await room._run_reliable_turn(item, text)
        assert len(channel.sent) == 1

    asyncio.run(run())


def test_only_final_answer_arms_window(room, monkeypatch):
    monkeypatch.setattr(followups, "DEBOUNCE", 0)

    async def run():
        async def answer(msg, content):
            await SendMessageTool(room).execute(msg, content="checking")
            await room.on_message(line(room, 10001, content="too early"))
            assert room._followups.rooms["22"].job is None
            await room._deliver_normal_reply(msg, "final", [])

        room._handle_message = answer
        await room.on_message(line(room, 101, direct=True))
        await _drain(room)
        w = room._followups.rooms["22"]
        assert w.armed and w.answer == "final"
        await room.on_message(line(room, 10003, content="and tomorrow?"))
        await w.job
        await _drain(room)
        room._followups.decider.probability.assert_awaited_once_with(
            {"maxwell": "final", "new": ["and tomorrow?"]}
        )

    asyncio.run(run())

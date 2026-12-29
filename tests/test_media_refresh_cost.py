"""Count provider media and prompt builds through a mocked Discord turn."""

import asyncio
import base64
from copy import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import MaxwellBot
from test_inbound_reliability import _bot, _drain, _message


@pytest.mark.parametrize("edits", [0, 1, 2])
def test_direct_reply_reuses_parent_image_and_latest_prompt(tmp_path, edits):
    bot = _bot(tmp_path)
    bot._handle_message = MaxwellBot._handle_message.__get__(bot)
    bot.config = SimpleNamespace(DATA_DIR=tmp_path)
    bot._control.update(
        process_images=True,
        typing_indicator=False,
        tools_enabled=False,
        emoji_context_enabled=False,
        max_tool_iterations=0,
    )
    bot._message_snapshots = {}
    bot._message_update_state = {}
    bot._media_context = {}
    bot.tools = {}
    bot._current_progress_by_channel = {}
    bot._last_bot_reply = {}
    bot._check_sleep_gate = AsyncMock(return_value=True)
    bot._enter_live_typing = AsyncMock(return_value=None)
    bot._progress_enabled = lambda gid: False
    bot._build_openai_tools = lambda *args, **kwargs: []
    bot._select_tool_protocol = lambda tools: (False, None)
    bot._acquire_ai_slot = AsyncMock()
    bot._release_ai_slot = AsyncMock()
    bot._generate_response = AsyncMock(return_value="answer")

    parent = _message(bot, mid=99, directed=False)
    parent.attachments = [SimpleNamespace(filename="photo.png")]
    request = _message(bot, content="question 0")
    request.reference = SimpleNamespace(message_id=99, resolved=parent)
    image = {
        "message_id": 99,
        "filename": "photo.png",
        "mime_type": "image/png",
        "is_image": True,
        "b64": base64.b64encode(b"x" * 65536).decode(),
    }
    bot._cache_media_context(str(request.channel.id), [image])
    bot._extract_media = AsyncMock(
        side_effect=lambda msg: ([], [dict(image)] if msg.id == 99 else [])
    )
    bot._extract_embeds = AsyncMock(return_value=[])
    bot._extract_linked_media = AsyncMock(return_value=[])
    builds = []

    async def build(message, content, *, has_media, media_summary):
        builds.append((content, has_media, media_summary))
        if len(builds) <= edits:
            updated = copy(message)
            updated.content = f"question {len(builds)}"
            await bot.on_message_edit(message, updated)
        return [{"role": "user", "content": content}]

    bot._build_messages = build

    async def run():
        await bot.on_message(request)
        await _drain(bot)

    try:
        asyncio.run(run())
        assert [text for text, _, _ in builds] == [
            f"question {i}" for i in range(edits + 1)
        ]
        assert all(
            has and summary.count("photo.png") == 1 for _, has, summary in builds
        )
        bot._generate_response.assert_awaited_once()
        call = bot._generate_response.await_args
        assert call.args[0][0]["content"] == f"question {edits}"
        assert call.kwargs["media"] == [image]
        assert [m.content for m in request.channel.sent] == ["answer"]
    finally:
        bot._request_journal.close()

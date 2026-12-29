import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import sys


from maxwell.process_utils import communicate_process
from bot import MaxwellBot
from bot_tools import SendMessageTool


def _message():
    guild = SimpleNamespace(id=1)
    return SimpleNamespace(
        id=10,
        guild=guild,
        author=SimpleNamespace(id=11),
        channel=SimpleNamespace(id=99, guild=guild, send=AsyncMock()),
        reply=AsyncMock(),
    )


def _routing_bot(**kwargs):
    return SimpleNamespace(
        _is_admin=lambda _: True,
        get_channel=lambda _: None,
        fetch_channel=AsyncMock(return_value=None),
        get_user=lambda _: None,
        fetch_user=AsyncMock(return_value=None),
        **kwargs,
    )


@pytest.mark.parametrize("destination", ["invalid_id", "0", "123456789012345678"])
def test_explicit_destination_never_falls_back_to_origin(destination):
    message = _message()
    result = asyncio.run(
        SendMessageTool(_routing_bot()).execute(
            message, content="private destination content", channel_id=destination
        )
    )
    assert result.startswith("Error:")
    message.reply.assert_not_awaited()
    message.channel.send.assert_not_awaited()


def test_destination_mention_uses_parsed_snowflake():
    message = _message()
    target = SimpleNamespace(id=123456789012345678, send=AsyncMock())
    owner = _routing_bot()
    owner.get_channel = lambda cid: target if cid == target.id else None
    result = asyncio.run(
        SendMessageTool(owner).execute(
            message, content="target content", channel_id=f"<#{target.id}>"
        )
    )
    assert result.startswith("__MESSAGE_SENT__")
    target.send.assert_awaited_once_with("target content")
    message.reply.assert_not_awaited()
    message.channel.send.assert_not_awaited()




class _RunningProcess:
    def __init__(self):
        self.returncode = None
        self.started = asyncio.Event()
        self.killed = False
        self.reaped = False

    async def communicate(self):
        if self.killed:
            return b"", b""
        self.started.set()
        await asyncio.Event().wait()

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        self.reaped = True
        return self.returncode


@pytest.mark.parametrize("kind", ["gif", "video", "frames"])
def test_media_subprocess_is_reaped_on_cancellation(monkeypatch, kind):
    async def run():
        proc = _RunningProcess()
        monkeypatch.setattr(
            asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)
        )
        owner = SimpleNamespace(
            _ffmpeg_input_argv=MaxwellBot._ffmpeg_input_argv,
        )
        if kind == "gif":
            operation = MaxwellBot._normalize_gif(owner, b"gif", "test.gif", 1024)
        elif kind == "video":
            operation = MaxwellBot._normalize_video(owner, b"video", "test.mp4", 1024)
        else:
            operation = MaxwellBot._extract_video_derivatives(
                owner, b"video", "test.mp4", 1, 1024, include_frames=True
            )
        task = asyncio.create_task(operation)
        await asyncio.wait_for(proc.started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert proc.killed
        assert proc.reaped

    asyncio.run(run())


def test_process_timeout_reaps_real_child():
    async def run():
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        with pytest.raises(TimeoutError):
            await communicate_process(proc, timeout=0.05)
        assert proc.returncode is not None

    asyncio.run(run())


class _FinishedProcess:
    def __init__(self, writer=None):
        self.returncode = 0
        self.writer = writer

    async def communicate(self):
        if self.writer:
            self.writer()
        return b"", b""

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode


def test_short_gif_falls_back_to_a_still_when_the_tile_writes_nothing(monkeypatch):
    from pathlib import Path

    calls = []

    async def fake_exec(*cmd, **_kwargs):
        calls.append(cmd)
        out = Path(cmd[-1])

        def write():
            joined = " ".join(str(part) for part in cmd)
            if "tile=" not in joined:
                out.write_bytes(b"\xff\xd8\xffstill")

        return _FinishedProcess(writer=write)

    async def run():
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        owner = SimpleNamespace(_ffmpeg_input_argv=MaxwellBot._ffmpeg_input_argv)

        async def jpeg(*args, **kwargs):
            return await MaxwellBot._ffmpeg_jpeg(owner, *args, **kwargs)

        owner._ffmpeg_jpeg = jpeg
        return await MaxwellBot._normalize_gif(owner, b"GIF89a", "short.gif", 1024)

    result = asyncio.run(run())
    assert result is not None
    blob, mime, name = result
    assert blob.startswith(b"\xff\xd8")
    assert mime == "image/jpeg"
    assert name == "short-gif-sheet.jpg"
    assert len(calls) == 2
    assert calls[0][calls[0].index("-i") - 2] == "-stream_loop"
    assert "tile=" in calls[0][calls[0].index("-vf") + 1]
    assert "tile=" not in calls[1][calls[1].index("-vf") + 1]


def test_process_success_preserves_output():
    async def run():
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "print('done')",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert await communicate_process(proc, timeout=10) == (b"done\n", b"")
        assert proc.returncode == 0

    asyncio.run(run())


def test_plugin_fallback_retains_and_releases_task():
    async def run():
        release = asyncio.Event()
        owner = SimpleNamespace(
            plugin_manager=SimpleNamespace(
                _listeners={"ready": [object()]},
                dispatch_event=AsyncMock(side_effect=lambda *_: None),
            )
        )

        async def dispatch(*_):
            await release.wait()

        owner.plugin_manager.dispatch_event = dispatch
        MaxwellBot._dispatch_plugin_event(owner, "ready")
        assert len(owner._detached_tasks) == 1
        task = next(iter(owner._detached_tasks))
        release.set()
        await task
        await asyncio.sleep(0)
        assert not owner._detached_tasks

    asyncio.run(run())


def test_parallel_tool_progress_lasts_for_whole_batch(monkeypatch):
    async def run():
        first_finished = asyncio.Event()
        second_started = asyncio.Event()
        progress = SimpleNamespace(update=AsyncMock(), stop=AsyncMock())
        previous = object()
        owner = SimpleNamespace(
            _control={},
            tools={name: SimpleNamespace(side_effects=False) for name in ("first", "second")},
            _current_progress_by_channel={"99": previous, "other": object()},
        )
        observed = []

        async def execute(self, message, name, *_args, **_kwargs):
            if name == "first":
                await second_started.wait()
            else:
                second_started.set()
                await first_finished.wait()
                observed.append(self._current_progress_by_channel.get("99"))
            return f"Tool {name}: done"

        async def remember(self, message, name, *_args):
            if name == "first":
                first_finished.set()

        monkeypatch.setattr(MaxwellBot, "_execute_tool_by_name", execute)
        monkeypatch.setattr(MaxwellBot, "_remember_tool_call", remember)
        calls = [
            {
                "id": name,
                "type": "function",
                "function": {"name": name, "arguments": "{}"},
            }
            for name in ("first", "second")
        ]
        await MaxwellBot._process_native_tool_calls(
            owner, _message(), "", calls, existing_progress=progress
        )
        assert observed == [progress]
        assert owner._current_progress_by_channel["99"] is previous
        assert "other" in owner._current_progress_by_channel
        progress.stop.assert_awaited_once()

    asyncio.run(run())


def test_parallel_tool_error_survives_history_reconstruction(monkeypatch):
    async def run():
        owner = SimpleNamespace(_control={}, tools={})
        message = _message()
        message.guild = None
        monkeypatch.setattr(
            MaxwellBot,
            "_execute_tool_by_name",
            AsyncMock(side_effect=RuntimeError("broken helper")),
        )
        monkeypatch.setattr(MaxwellBot, "_remember_tool_call", AsyncMock())
        calls = [
            {
                "id": "failed",
                "type": "function",
                "function": {"name": "helper", "arguments": "{}"},
            }
        ]
        _, results = await MaxwellBot._process_native_tool_calls(
            owner, message, "", calls
        )
        assert results == ["Tool helper: Error - internal tool failure (helper)"]
        tool_rows = [
            m for m in owner._last_native_followup_messages if m["role"] == "tool"
        ]
        assert tool_rows[-1]["content"] == results[0]

    asyncio.run(run())



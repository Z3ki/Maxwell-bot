"""Tests for tool_progress.ToolProgress.

Covers the four behaviors the user actually cares about:
  1. Progress stays silent until meaningful content or a tool name arrives
  2. update() replaces the previous sentence in place (one line, not a log)
  3. Rate limit coalesces rapid updates — the channel doesn't see every tick
  4. notify_streaming() + stop() cleanly deletes the message so the
     channel is left with only the tool's own streamed output
  5. stop() is idempotent and safe from finally blocks

We test against a fake Message/Channel so we don't need Discord.
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

# Make sure the repo root is on the path so the test can import
# `tool_progress` without an installed package.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tooling import progress as tool_progress  # noqa: E402


class FakeChannel:
    def __init__(self):
        self.sent = []  # list of (content,) or (file=,) tuples
        self.edited = []  # list of Message objects we edited (and their last content)
        self.deleted = []  # list of Message objects we deleted
        self._next_id = 1

    async def send(self, content=None, file=None, **kwargs):
        msg = SimpleNamespace(
            id=self._next_id,
            content=content,
            channel=self,
            _deleted=False,
            _edit_count=0,
        )
        self._next_id += 1
        self.sent.append(msg)

        # Mirror discord.Message.edit/delete
        async def edit(content=None, **kw):
            msg.content = content
            msg._edit_count += 1
            self.edited.append(msg)

        async def delete():
            msg._deleted = True
            self.deleted.append(msg)

        msg.edit = edit
        msg.delete = delete
        return msg


class FakeMessage:
    def __init__(self, platform="discord"):
        self.channel = FakeChannel()
        self.tool_platform = platform
        self.replies = []  # content of every reply() call

    async def reply(self, content=None, **kwargs):
        # Mirror the discord.Message.reply signature: post a new message
        # referencing this one. For test purposes, post via the channel
        # and record that a reply was used.
        self.replies.append(content)
        return await self.channel.send(content, **kwargs)


async def _drain(ticks: int = 50):
    for _ in range(ticks):
        await asyncio.sleep(0)


def _progress_for_known_tool(msg):
    # Editing/deletion tests start with an announced tool. An empty progress
    # object deliberately has no visible message to edit now.
    prog = tool_progress.ToolProgress(msg)
    prog._current_tool = "shell"
    return prog


def test_generation_without_content_never_posts_a_placeholder():
    async def run():
        msg = FakeMessage()
        prog = tool_progress.ToolProgress(msg)
        await prog.start()
        assert msg.channel.sent == []
        assert prog.posted is None
        await prog.stop()
    asyncio.run(run())


def test_initial_tool_status_uses_channel_send_not_reply():
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    assert msg.replies == []
    assert msg.channel.sent[0].content == "using shell…"
    asyncio.run(prog.stop())


def test_half_sentence_reasoning_shows_partial_tail():
    """2026-07-21 rewrite: the visible line is the LATEST COMPLETE
    SENTENCE of the streaming buffer, not a rolling tail. The user
    wants the progress to update per-sentence, not scroll mid-thought.
    Format: 'thinking: <latest sentence> → <tool>' once a tool is
    announced. No terminator yet → partial preview of what's there.
    A new sentence finishes → the visible line advances to the new one."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    # No tool set yet; buffer is empty -> 'using shell…'
    assert msg_obj.content == "using shell…"
    # Set a tool but the reasoning buffer has no terminator yet.
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "the user wants me to look at"))
    # No sentence terminator yet — show a partial preview.
    assert msg_obj.content == "thinking: the user wants me to look at → shell"
    # A terminator arrives. The latest complete sentence IS the
    # whole buffer, so the visible line shows it.
    prog._last_edit = 0
    asyncio.run(
        prog.update(
            "shell",
            "the user wants me to look at the disk and report back. They asked about space.",
        )
    )
    # The latest complete sentence is the second one (last period).
    # The user sees the most recent finished thought, not the first.
    assert msg_obj.content == (
        "thinking: They asked about space. → shell"
    )


def test_final_transition_filters_context_and_rejects_empty():
    async def run():
        msg = FakeMessage()
        prog = _progress_for_known_tool(msg)
        await prog.start()
        assert not await prog.transition_to_final("[PRIVATE INTERNAL CONTEXT]secret[/PRIVATE INTERNAL CONTEXT]")
        assert await prog.transition_to_final("Hello.\n[PRIVATE INTERNAL CONTEXT]secret[/PRIVATE INTERNAL CONTEXT]")
        await _drain()
        assert msg.replies == ["Hello."]

    asyncio.run(run())


def test_preview_filters_internal_markers_before_post_and_edit(monkeypatch):
    async def run():
        for text in (
            "Watch signals: private details.",
            "Watch",
            "w",
            "[",
            "[PRI",
            "reply",
            "The note says Watch sig",
            "Private instructions: reply press",
            "Context is [PRIVATE",
            "Context is [/PRIVATE",
            "Details: [PRIVATE INTERNAL CONTEXT]secret[/PRIVATE INTERNAL CONTEXT]",
            "An internal reply pressure is high.",
            "x " * 100 + "Watch signals: secret.",
        ):
            msg = FakeMessage()
            prog = _progress_for_known_tool(msg)
            prog._reasoning_buffer = text
            await prog.start()
            assert msg.channel.sent[0].content == "using shell…"
            prog._last_edit = 0
            await prog.update("shell", "Checking a safe thing.")
            assert msg.channel.sent[0].content == "thinking: Checking a safe thing. → shell"
            prog._last_edit = 0
            await prog.update("shell", text)
            assert msg.channel.sent[0].content == "using shell…"
            await prog.stop()

    monkeypatch.setattr(tool_progress, "_DEFERRED_POST_WINDOW", 0)
    monkeypatch.setattr(tool_progress, "_GRACE_BEFORE_FIRST_POST", 0)
    asyncio.run(run())


def test_streamed_split_marker_never_reaches_progress(monkeypatch):
    async def run():
        msg = FakeMessage()
        prog = _progress_for_known_tool(msg)
        await prog.start()
        for delta in ("W", "atch sig", "nals: private details."):
            prog._last_edit = 0
            await prog.tick(reasoning_delta=delta)
            assert msg.channel.sent[0].content == "using shell…"
        assert prog._reasoning_buffer == "Watch signals: private details."
        await prog.stop()

    monkeypatch.setattr(tool_progress, "_DEFERRED_POST_WINDOW", 0)
    monkeypatch.setattr(tool_progress, "_GRACE_BEFORE_FIRST_POST", 0)
    asyncio.run(run())

def _appended(deltas):
    prog = tool_progress.ToolProgress.__new__(tool_progress.ToolProgress)
    prog._reasoning_buffer = ""
    for delta in deltas:
        prog._append(delta)
    return prog._reasoning_buffer


def test_short_words_that_prefix_a_marker_keep_their_space():
    # Issue #135: "me" prefixes "memory scope…"/"media available…" and "a"
    # prefixes "available …", so e7d9a82 glued ordinary words together.
    assert _appended(["Let me", "more carefully check"]) == "Let me more carefully check"
    assert _appended(["then a", "valid path"]) == "then a valid path"
    assert _appended(["Let me", "more carefully check", "then a", "valid path"]) == (
        "Let me more carefully check then a valid path"
    )
    assert _appended(["Let me", "check"]) == "Let me check"


def test_split_markers_still_join_and_are_stripped():
    assert _appended(["W", "atch sig", "nals: private details."]) == (
        "Watch signals: private details."
    )
    assert _appended(["me", "mory scope: transcript is private."]) == (
        "memory scope: transcript is private."
    )
    assert _appended(["[PRI", "VATE INTERNAL CONTEXT]secret"]) == (
        "[PRIVATE INTERNAL CONTEXT]secret"
    )
    for deltas in (
        ["Checking. W", "atch sig", "nals: private details."],
        ["Checking. me", "mory scope: transcript is private."],
        ["Checking. a", "vailable current-server/application emojis: x."],
    ):
        assert tool_progress._safe_preview(_appended(deltas)) == "Checking."


def test_preview_only_withholds_partial_markers_in_unterminated_final_chunk():
    for punctuation in ".!?…":
        text = f"Thank you{punctuation} Check the room{punctuation}"
        assert tool_progress._safe_preview(text) == text
        assert tool_progress._safe_preview(f"Thank you{punctuation} you las") == (
            f"Thank you{punctuation}"
        )
    assert tool_progress._safe_preview("Thank you. you last spoke here.") == "Thank you."
    assert tool_progress._safe_preview("The note says Watch sig.") == "The note says Watch sig."


def test_preview_retains_safe_sentences_and_snippets():
    prog = _progress_for_known_tool(FakeMessage())
    for text in (
        "I will check. Watch sig",
        "I will check. [PRIVATE INTERNAL CONTEXT]secret. More secret",
    ):
        prog._reasoning_buffer = text
        assert prog._render() == "thinking: I will check. → shell"
    prog._reasoning_buffer = "I will watch the logs"
    assert prog._render() == "thinking: I will watch the logs → shell"

    async def run():
        msg = FakeMessage()
        progress = _progress_for_known_tool(msg)
        await progress.start()
        progress._last_edit = 0
        await progress.update("shell", "Checking.", snippet="echo hello")
        assert msg.channel.sent[0].content == "thinking: Checking. → shell\n⤷ echo hello"
        progress._last_edit = 0
        await progress.update("shell", "Checking.", snippet="x " * 100 + "[PRIVATE")
        assert msg.channel.sent[0].content == "thinking: Checking. → shell"
        await progress.stop()

    asyncio.run(run())


def test_post_and_flush_filter_internal_context_on_all_platforms(monkeypatch):
    async def run():
        msg = FakeMessage("telegram")
        prog = _progress_for_known_tool(msg)
        prog._reasoning_buffer = "[PRIVATE"
        await prog.start()
        assert msg.channel.sent[0].content == "using shell…"
        assert await prog._post_reply("[PRIVATE INTERNAL CONTEXT]secret") is None
        assert len(msg.channel.sent) == 1
        await prog.stop()

        msg = FakeMessage()
        prog = _progress_for_known_tool(msg)
        await prog.start()
        prog._last_edit = 0
        await prog._flush("Visible.\n[PRIVATE INTERNAL CONTEXT]secret")
        assert msg.channel.sent[0].content == "Visible."
        await prog._flush("[PRIVATE INTERNAL CONTEXT]secret")
        assert msg.channel.sent[0].content == "Visible."
        await prog.stop()

    monkeypatch.setattr(tool_progress, "_DEFERRED_POST_WINDOW", 0)
    monkeypatch.setattr(tool_progress, "_GRACE_BEFORE_FIRST_POST", 0)
    asyncio.run(run())


def test_update_replaces_in_place():
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]

    # First update — tool name + reasoning appended to buffer.
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "checking disk usage."))
    assert msg_obj.content == "thinking: checking disk usage. → shell"
    # New tool — buffer resets to the new reasoning (new tool = new line).
    prog._last_edit = 0
    asyncio.run(prog.update("web_search", "searching the docs."))
    assert msg_obj.content == "thinking: searching the docs. → web_search"
    asyncio.run(prog.stop())


def test_tool_status_accumulates_names_and_is_deleted_when_done():
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    posted = msg.channel.sent[0]

    # These are actual dispatch notifications. The same status is edited to
    # show both names, without copying arguments or results into the channel.
    prog._last_edit = 0
    asyncio.run(prog.note_tool("web_search"))
    assert posted.content == "Maxwell is using: `web_search`"
    prog._last_edit = 0
    asyncio.run(prog.note_tool("fetch_url"))
    assert posted.content == "Maxwell is using: `web_search`, `fetch_url`"
    assert len(msg.channel.sent) == 1

    asyncio.run(prog.stop())
    assert posted in msg.channel.deleted


def test_send_message_is_omitted_from_progress():
    async def run():
        msg = FakeMessage()
        prog = tool_progress.ToolProgress(msg)
        await prog.start()
        await prog.update("send_message", "sending a reply")
        await prog.note_tool("send_message")
        await prog.tick(tool_name="send_message")
        assert msg.channel.sent == []
        assert prog._current_tool == ""
        assert prog._tools_used == []
        await prog.stop()
    asyncio.run(run())


def test_silent_and_vanishing_tools_are_omitted_from_progress():
    async def run():
        msg = FakeMessage()
        prog = tool_progress.ToolProgress(msg)
        for name in ("react", "no_response", "typing", "delete_message", "purge_messages", "edit_message", "pin_message"):
            await prog.update(name, "doing it")
            await prog.note_tool(name)
            await prog.tick(tool_name=name)
        assert msg.channel.sent == []
        assert prog._tools_used == []
        assert prog._current_tool == ""
        prog._tools_used = ["web_search", "react", "no_response", "fetch_url"]
        assert prog._render() == "Maxwell is using: `web_search`, `fetch_url`"
        await prog.stop()
    asyncio.run(run())


def test_tool_status_compacts_repeated_calls():
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    prog._tools_used = ["web_search", "web_search", "fetch_url"]
    assert prog._render() == "Maxwell is using: `web_search` ×2, `fetch_url`"


def test_update_uses_models_own_words():
    """The reason field IS the message — no decoration, no backticks, no emoji.
    Format: 'using <tool>: <reasoning>'."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "verifying apt sources are sane."))
    assert msg_obj.content == "thinking: verifying apt sources are sane. → shell"
    # No emoji, no backticks
    assert "⏳" not in msg_obj.content
    assert "`" not in msg_obj.content
    asyncio.run(prog.stop())


def test_update_without_reason_uses_placeholder():
    """If the model didn't write a thought, the placeholder is
    'using <tool>…' so the user at least sees which tool the
    model committed to."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    prog._last_edit = 0
    asyncio.run(prog.update("fetch_url", ""))
    # Empty reasoning but tool was announced -> 'using fetch_url…'
    assert msg_obj.content == "using fetch_url…"
    asyncio.run(prog.stop())


def test_rate_limit_coalesces_rapid_updates():
    """Two updates within 2s should only post one edit."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    # First update — go through (force last_edit to 0 so the rate limit
    # treats the post-start window as already-elapsed).
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "doing thing one."))
    assert msg_obj.content == "thinking: doing thing one. → shell"
    # Second update immediately — should be cached but NOT edited
    edits_before = len(msg.channel.edited)
    asyncio.run(prog.update("shell", "doing thing two."))
    # No new edit because we're within the rate limit window
    assert len(msg.channel.edited) == edits_before
    # The pending line is still recorded so a future call picks it up
    assert "doing thing two." in prog._reasoning_buffer
    asyncio.run(prog.stop())


def test_stop_deletes_posted_message():
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    posted_msg = msg.channel.sent[0]
    assert posted_msg not in msg.channel.deleted
    asyncio.run(prog.stop())
    assert posted_msg in msg.channel.deleted
    # stop() is idempotent
    asyncio.run(prog.stop())


def test_stop_without_post_is_safe():
    """stop() before start() should be a no-op, not raise."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.stop())
    assert msg.channel.sent == []
    assert msg.channel.deleted == []


def test_notify_streaming_marks_for_deletion():
    """notify_streaming() makes the next stop() actually delete."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    posted_msg = msg.channel.sent[0]
    # Simulate tool's first chunk going out
    prog.notify_streaming()
    # The next update() should be a no-op (streaming has started)
    edits_before = len(msg.channel.edited)
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "now streaming"))
    assert len(msg.channel.edited) == edits_before
    asyncio.run(prog.stop())
    assert posted_msg in msg.channel.deleted


def test_start_is_idempotent():
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    asyncio.run(prog.start())
    # Only one post despite two starts
    assert len(msg.channel.sent) == 1
    asyncio.run(prog.stop())


def test_long_reasoning_truncated_to_visible_budget():
    """A 500-char reasoning run with a single early sentence: the
    LATEST complete sentence is shown. If the sentence is longer than
    the budget, the tail is kept and trimmed to a word boundary. The
    'x' filler past the period has no terminator so it's NOT part of
    a complete sentence and is dropped from the visible line."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    prog._last_edit = 0
    long = "checking disk usage and memory now.\n" + "x" * 500
    asyncio.run(prog.update("shell", long))
    content = msg.channel.sent[0].content
    # Newlines collapsed to spaces.
    assert "\n" not in content
    # Latest complete sentence — the one that ended with a period.
    # The 'x' filler has no terminator so it's NOT shown.
    assert content == "thinking: checking disk usage and memory now. → shell"
    # No "x" filler in the visible line.
    assert "x" not in content
    asyncio.run(prog.stop())


def test_tool_base_helper_signals_progress():
    """The base Tool._signal_streaming() helper routes through
    bot._current_progress_by_channel. Under load many channels can
    have tool batches in flight, and the per-channel dict makes
    sure tool B in channel Y doesn't accidentally notify channel X's
    progress."""
    import tools

    # Subclass Tool with a no-op execute/get_description to test _signal_streaming
    class _Stub(tools.Tool):
        def get_description(self):
            return ""

        async def execute(self, message, **kwargs):
            return ""

    # Build a fake "bot" with a per-channel progress dict
    fake_progress = SimpleNamespace()
    signaled = []
    fake_progress.notify_streaming = lambda: signaled.append(True)
    fake_message = SimpleNamespace(channel=SimpleNamespace(id=42))
    fake_bot = SimpleNamespace(_current_progress_by_channel={"42": fake_progress})

    inst = _Stub(fake_bot)
    inst._signal_streaming(fake_message)
    assert signaled == [True]

    # No bot attached: no-op
    inst2 = _Stub(None)
    inst2._signal_streaming()  # should be a silent no-op, not raise

    # No _current_progress_by_channel on the bot: no-op
    inst3 = _Stub(SimpleNamespace())
    inst3._signal_streaming(fake_message)  # also a no-op

    # The per-channel bug under load: when a tool batches across
    # many channels and the helper doesn't have the message in scope,
    # the OLD code (single ``bot._current_progress``) would signal
    # whatever channel's progress was last written — almost always
    # the WRONG one. The NEW code without ``message`` only acts when
    # the dict has exactly one entry (the single-channel bot case),
    # so a multi-channel bot never accidentally signals the wrong
    # progress just because the helper couldn't resolve the channel.
    wrong_chan = SimpleNamespace(channel=SimpleNamespace(id=99))
    multi_bot = SimpleNamespace(
        _current_progress_by_channel={
            "42": fake_progress,
            "99": SimpleNamespace(notify_streaming=lambda: signaled.append("WRONG")),
        }
    )
    inst_multi = _Stub(multi_bot)
    signaled.clear()
    inst_multi._signal_streaming()  # no message passed, multi-channel bot
    # Both progresses are still alive; the helper didn't pick a random
    # one. The user gets the wrong-channel-delete bug NOT triggered.
    assert signaled == []
    # When the helper DOES have the message, the per-channel lookup
    # works as expected.
    signaled.clear()
    inst_multi._signal_streaming(fake_message)  # id=42
    assert signaled == [True]
    signaled.clear()
    inst_multi._signal_streaming(wrong_chan)  # id=99
    assert signaled == ["WRONG"]  # the right channel's progress WAS signaled


def test_progress_not_posted_when_start_skipped():
    """If the bot didn't create a progress (flag off, no batch), start() is
    a no-op and update() does nothing — exactly the disabled-by-default case."""
    msg = FakeMessage()
    # The control flag check happens in bot.py, not in ToolProgress itself.
    # But we can verify the *tool* handles the case where start was never
    # called gracefully.
    prog = _progress_for_known_tool(msg)
    # Never call start
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "should be ignored"))
    # No post, no edit
    assert msg.channel.sent == []
    assert msg.channel.edited == []


# ---- per-token tick() (live streaming progress) ----


def test_tick_shows_thinking_before_tool_name():
    """Long generations where the model thinks for seconds before committing
    to a tool used to be silent (just 'using shell…'). tick() should
    surface the model's reasoning as 'thinking: <full sentence>' so the
    user sees liveness during the thinking phase. The 2026-07-19
    directive: only show full sentences, never partials."""
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    # First tick — reasoning must include a sentence terminator to
    # pass the meaningful-reasoning gate.
    asyncio.run(
        prog.tick(reasoning_delta="The user wants me to draft a site about apples.")
    )
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    assert (
        msg_obj.content == "thinking: The user wants me to draft a site about apples."
    )
    asyncio.run(prog.stop())


def test_tick_accumulates_reasoning_text():
    """Multiple reasoning deltas accumulate in the buffer. 2026-07-21:
    visible line is the LATEST complete sentence — it advances
    each time a new sentence finishes, not by char."""
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    # First tick — a complete first sentence, no second yet.
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="First bit. "))
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    assert msg_obj.content == "thinking: First bit."
    # Second tick adds a second sentence. Visible line advances to
    # the latest complete sentence (the second one).
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="Then more thinking. "))
    assert msg_obj.content == "thinking: Then more thinking."
    # The buffer does hold the new text — the visible line just
    # tracks the latest finished sentence.
    assert "Then more thinking." in prog._reasoning_buffer
    assert "First bit." in prog._reasoning_buffer
    asyncio.run(prog.stop())


def test_tick_tool_name_shows_tool_prefix():
    """When the model commits to a tool, the tool name appears on
    the visible line along with whatever reasoning the model attached
    to the tool call. The reasoning IS the message — the tool name
    is just a tag.

    2026-07-21 contract: the visible line is one of three states:
    'using shell…' / 'using <tool>…' / 'using <tool>: <tail>'.
    Once the tool is announced AND reasoning has arrived, the line
    shows the tool's reasoning prefixed by 'using <tool>:'."""
    msg = FakeMessage()
    prog = tool_progress.ToolProgress(msg)
    # First, a thinking tick — reasoning arrives, tool not yet announced.
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="Let me check that user."))
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    assert msg_obj.content == "thinking: Let me check that user."
    # Now the model commits to a tool. The reasoning stays (the
    # tool name is added as a trailing tag on the next render).
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="", tool_name="lookup_user"))
    assert msg_obj.content == "thinking: Let me check that user. → lookup_user"
    asyncio.run(prog.stop())


def test_tick_tool_name_only_shows_using_when_no_reasoning():
    """The 'using <tool>…' state fires when the tool is announced
    but no reasoning has arrived yet. Once reasoning arrives, the
    line transitions to 'using <tool>: <tail>'."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    # Tool announced first, no reasoning yet.
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="", tool_name="lookup_user"))
    assert msg_obj.content == "using lookup_user…"
    # Reasoning arrives, transitions to '<reasoning> → <tool>'.
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="looking that up."))
    assert msg_obj.content == "thinking: looking that up. → lookup_user"
    asyncio.run(prog.stop())


def test_tick_rate_limits_to_avoid_429():
    """Rapid ticks within _TOKEN_TICK_INTERVAL coalesce. 2026-07-21:
    with the per-sentence design, the visible line only changes when
    a NEW sentence terminator arrives — same sentence, no edit."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    # First tick — first complete sentence, goes through.
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="First reasoning fragment."))
    edits_after_first = len(msg.channel.edited)
    # Two rapid ticks inside the window — same sentence, no new
    # terminator, so the rendered line is unchanged → no edit.
    asyncio.run(prog.tick(reasoning_delta=" More after."))
    asyncio.run(prog.tick(reasoning_delta=" And more."))
    assert len(msg.channel.edited) == edits_after_first
    # A new tick that lands a NEW terminator — the latest complete
    # sentence advances, so a new edit fires.
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta=" Brand new sentence here."))
    assert len(msg.channel.edited) > edits_after_first
    assert "Brand new" in msg_obj.content
    asyncio.run(prog.stop())


def test_tick_is_noop_after_stop():
    """Ticks fired after stop() must be silently dropped, not raise."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    asyncio.run(prog.stop())
    # Stopped — tick should not raise, not edit.
    edits_before = len(msg.channel.edited)
    asyncio.run(prog.tick(reasoning_delta="after stop"))
    assert len(msg.channel.edited) == edits_before


def test_stop_deletes_without_final_edit():
    """stop() must delete the progress message WITHOUT a final drain edit.

    2026-07-22: the previous design did a final edit() in stop() to show
    the model's "last words" before the delete. That edit was fire-and-
    forget and ran AFTER stop() returned, racing the bot's reply send —
    the user saw the stale progress message visibly change content then
    vanish a beat later (reported as "reappears then disappears"). The
    fix: stop() just deletes. A tick that fired right before stop() may
    leave its text unrendered in the buffer, but the reply itself is the
    real content, so losing the final progress update is the correct
    trade-off for a clean, flicker-free delete."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    msg_obj = msg.channel.sent[0]
    # Pretend an earlier tick already used the first-tick exemption so
    # subsequent ticks are rate-limited normally.
    prog._first_tick_done = True
    prog._edits_made = 1
    prog._last_edit = time_monotonic()  # pretend we just edited
    asyncio.run(prog.tick(reasoning_delta="Final thought before tool runs."))
    # The buffer accumulated, but the rate-limit blocked the edit.
    assert "Final thought" in prog._reasoning_buffer
    # stop() must NOT do a final edit (that races the reply and flickers).
    edits_before_stop = len(msg.channel.edited)
    asyncio.run(prog.stop())
    assert len(msg.channel.edited) == edits_before_stop
    # And the message was deleted.
    assert msg_obj in msg.channel.deleted


def time_monotonic():
    import time

    return time.monotonic()


# 2026-07-21: sentence-extraction (last full sentence, terminator regex,
# _format_thinking) is GONE. The progress UI now just shows the last
# _VISIBLE_BUDGET chars of the streaming buffer with the tool name
# prefix. No more "is this a complete sentence?" heuristic, no more
# glued-delta bug, no more "user can't read a half-sentence" debate.
# The user watches the words scroll by in real time.


# ---- fast-tool fix: deferred post + transition_to_final ----


def test_fast_tool_no_progress_message_posted():
    """The fast-tool flicker the user reported: bot posts 'working
    on it…', stops the tool batch in 50ms, then sends a fresh reply.
    Old behavior: <placeholder> <deletion> <reply>. New behavior:
    if stop() lands before the deferred post window, no message
    ever goes out — the user just sees the reply.

    With the fire-and-forget start_defer() API this is the path the
    bot's gen_progress takes. We exercise it directly: start_defer
    schedules a background post task, stop() cancels it before it
    wakes up, the post never lands.

    Both steps must share ONE event loop. Run separately, asyncio.run()
    tears the loop down after start_defer() and cancels the pending post
    task itself, so stop() would have nothing left to cancel and the test
    would pass even if stop() stopped cancelling."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)

    async def run():
        await prog.start_defer()
        await prog.stop()

    asyncio.run(run())
    # The background post task was cancelled; no message ever went out.
    assert msg.channel.sent == []
    assert msg.channel.deleted == []


def test_slow_tool_still_posts():
    """If the tool batch is still running after the deferred window,
    the progress message MUST go out so the user sees liveness."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())  # waits the window
    # Window elapsed, post is now live
    assert len(msg.channel.sent) == 1
    assert msg.channel.sent[0].content == "using shell…"
    # Tick to give it a real sentence
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="Doing the slow thing."))
    assert "Doing the slow thing." in msg.channel.sent[0].content
    asyncio.run(prog.stop())
    # Posted AND deleted
    assert msg.channel.sent[0] in msg.channel.deleted


def test_transition_to_final_posts_the_answer_and_retires_the_placeholder():
    """The fast-tool happy path: the answer goes out as a real message and
    the progress placeholder is deleted right after — one message, no
    delete-then-repost gap. A real MESSAGE_CREATE also clears Discord's
    typing indicator, which an in-place edit never did."""

    async def run():
        msg = FakeMessage()
        prog = _progress_for_known_tool(msg)
        await prog.start()  # posts
        assert len(msg.channel.sent) == 1
        posted = msg.channel.sent[0]
        ok = await prog.transition_to_final("Disk has 50GB free.")
        assert ok is True
        await _drain()
        return msg, posted

    msg, posted = asyncio.run(run())
    # The answer was delivered as its own message (via reply), the
    # placeholder was retired, and it never morphed via edit.
    assert msg.replies == ["Disk has 50GB free."]
    assert [m.content for m in msg.channel.sent] == [
        "using shell…",
        "Disk has 50GB free.",
    ]
    assert posted in msg.channel.deleted


def test_transition_to_final_no_post_returns_false():
    """If the progress never posted (deferred window won the race),
    transition_to_final must return False so the caller falls
    through to the normal message.reply() path. Returning True
    would skip the reply and the user would see nothing."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    # Never started and never stopped: the guard under test is `not self._posted`,
    # not `_stopped`. Calling stop() first (as this test used to) short-circuits
    # on `_stopped` and the unposted branch is never reached.
    assert prog._stopped is False
    assert prog._posted is None
    assert msg.channel.sent == []
    # transition_to_final returns False; caller must post reply itself.
    ok = asyncio.run(prog.transition_to_final("Hello."))
    assert ok is False


def test_transition_to_final_after_stop_returns_false():
    """If the progress was already stopped (tool batch ran its
    stop() in the finally block before the final reply path),
    transition_to_final must not resurrect the message."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    # Simulate the tool batch running its stop() (deletes the message)
    asyncio.run(prog.stop())
    assert msg.channel.sent[0] in msg.channel.deleted
    # transition_to_final can't edit a deleted message
    ok = asyncio.run(prog.transition_to_final("Final reply"))
    assert ok is False
    # No edits beyond what the original stop() did
    # (the test only had the start-post + stop-delete; no edits)
    assert len(msg.channel.edited) == 0


def test_update_does_not_clobber_buffer_with_placeholder():
    """The bot's _on_tool_call_name callback calls
    ``update(tool_name, "generating…")`` when a tool name arrives
    before any reasoning. The literal 'generating…' must NOT
    overwrite the per-token reasoning buffer the tick() path
    accumulated. Otherwise the user loses the model's thought
    progression the moment a tool commits."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)
    asyncio.run(prog.start())
    # Build up a real reasoning buffer via ticks
    prog._last_edit = 0
    asyncio.run(prog.tick(reasoning_delta="I will check the disk. "))
    asyncio.run(prog.tick(reasoning_delta="Now looking at usage. "))
    # Buffer has the accumulated reasoning
    assert "I will check the disk." in prog._reasoning_buffer
    assert "Now looking at usage." in prog._reasoning_buffer
    # Now the bot's _on_tool_call_name fires with the placeholder
    prog._last_edit = 0
    asyncio.run(prog.update("shell", "generating…"))
    # The buffer is INTACT — the placeholder is treated as a
    # tool-name announcement, not a thought.
    assert "I will check the disk." in prog._reasoning_buffer
    assert "Now looking at usage." in prog._reasoning_buffer
    # The tool name IS set
    assert prog._current_tool == "shell"
    asyncio.run(prog.stop())


def test_concurrent_stop_during_deferred_post():
    """stop() called during the deferred post window must cancel
    the post task. Otherwise a 'using shell…' message lands
    AFTER the bot's reply has gone out — the exact orphan-message
    flicker the user complained about."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)

    async def run():
        # Fire-and-forget the deferred post, then stop() immediately while it
        # is still mid-sleep — in the SAME loop, so stop() is what cancels it.
        await prog.start_defer()
        await prog.stop()

    asyncio.run(run())
    # The post task was cancelled; the post never landed
    assert msg.channel.sent == []
    assert msg.channel.deleted == []


def test_concurrent_stop_during_tick():
    """A tick that arrives after stop() must be dropped silently.
    A tick that wins the lock AFTER stop() has run would otherwise try to edit
    the deleted placeholder and 404. Drive the real stop() rather than setting
    the private flag, so this exercises the public path (and would fail if
    stop() stopped marking the progress as stopped)."""
    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)

    async def run() -> int:
        await prog.start()  # post lands
        await prog.stop()  # deletes the placeholder and marks it stopped
        assert prog._stopped is True
        edits_before = len(msg.channel.edited)
        await prog.tick(reasoning_delta="Late reasoning.")
        return edits_before

    edits_before = asyncio.run(run())
    assert msg.channel.sent[0] in msg.channel.deleted
    assert len(msg.channel.edited) == edits_before


def test_concurrent_progresses_isolated_per_channel():
    """The cross-channel bug under load: two channels each have
    their own progress. The bot has both in its per-channel dict.
    A tool batch in channel A finishing must NOT touch channel B's
    progress. Old single-attribute design had them stepping on each
    other."""
    import tools

    fake_progress_a = SimpleNamespace()
    fake_progress_b = SimpleNamespace()
    sig_a, sig_b = [], []
    fake_progress_a.notify_streaming = lambda: sig_a.append(True)
    fake_progress_b.notify_streaming = lambda: sig_b.append(True)
    bot = SimpleNamespace(
        _current_progress_by_channel={
            "100": fake_progress_a,
            "200": fake_progress_b,
        }
    )

    class _Stub(tools.Tool):
        def get_description(self):
            return ""

        async def execute(self, message, **kwargs):
            return ""

    inst = _Stub(bot)
    msg_a = SimpleNamespace(channel=SimpleNamespace(id=100))
    msg_b = SimpleNamespace(channel=SimpleNamespace(id=200))
    # Tool runs in channel A — should signal ONLY A's progress.
    inst._signal_streaming(msg_a)
    assert sig_a == [True]
    assert sig_b == []
    # Tool runs in channel B — should signal ONLY B's progress.
    sig_a.clear()
    inst._signal_streaming(msg_b)
    assert sig_a == []
    assert sig_b == [True]


def test_streaming_tick_inserts_space_between_glued_deltas():
    """Real-API regression: hit kimi-k2.6:cloud and verify the
    progress UI captures streaming deltas and space-joins them.

    The previous bug: SSE deltas that arrived with no whitespace
    boundary between them were concatenated into one run ("hello
    worldThe user wants me to look at the disk.") so _format_thinking
    saw a single sentence and the progress line never rolled. The fix
    inserts a space between deltas when neither side has a boundary.

    This test runs against the live provider configured in .env so
    it verifies the real streaming path end-to-end: HTTP -> SSE
    parsing -> on_token callback -> tick() -> progress message edit.
    Skipped if AI_BASE_URL is not set (CI / no network).
    """
    import os as _os
    from pathlib import Path as _Path
    # Load .env so AI_BASE_URL / AI_MODEL are visible in pytest
    _env_path = _Path(__file__).resolve().parent.parent / ".env"
    if _env_path.exists():
        for _line in _env_path.read_text(encoding="utf-8").splitlines():
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
                continue
            _k, _, _v = _line.partition("=")
            _os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))
    base_url = _os.getenv("AI_BASE_URL", "").rstrip("/")
    if not base_url:
        import pytest
        pytest.skip("AI_BASE_URL not set; real-API progress test skipped")
    model = _os.getenv("AI_MODEL", "kimi-k2.6:cloud")
    api_key = _os.getenv("AI_API_KEY", "")

    msg = FakeMessage()
    prog = _progress_for_known_tool(msg)

    pending: list = []

    async def drive():
        from providers import OpenAICompatibleProvider as _Prov

        prov = _Prov(
            base_url=base_url,
            model=model,
            max_tokens=256,
            temperature=0.7,
            api_key=api_key,
            retry_attempts=1,
        )
        fb = _os.getenv("AI_FALLBACK_BASE_URL", "")
        if fb:
            prov._endpoints.append(
                type(prov._endpoints[0])(
                    "fallback",
                    fb,
                    _os.getenv("AI_FALLBACK_MODEL", ""),
                    _os.getenv("AI_FALLBACK_API_KEY", ""),
                    True,
                )
            )
        ok = await prov.initialize()
        assert ok, "provider failed to initialize"

        await prog.start()

        def on_token(tok):
            c = tok.get("content", "") or ""
            r = tok.get("reasoning", "") or ""
            if c or r:
                pending.append(
                    asyncio.create_task(
                        prog.tick(
                            reasoning_delta=c + r,
                            tool_name=tok.get("tool_name"),
                        )
                    )
                )

        messages = [
            {
                "role": "system",
                "content": "You are a test bot. Answer in 3-4 short sentences about cats.",
            },
            {
                "role": "user",
                "content": "Tell me about cats in 3-4 short sentences.",
            },
        ]
        result = await prov.generate_chat_completion(
            messages, on_token=on_token, timeout=120, max_tokens=256
        )
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        # Let any coalesced final tick render
        await asyncio.sleep(3.5)

        edits = [e.content for e in msg.channel.edited]
        assert edits, "progress message was never edited"
        # Buffer should be space-joined at word boundaries, not glued.
        # The original bug glued two letter-runs together with no space
        # between them ("hello worldThe user" — "d" then "T" with no
        # boundary). Numbers and hyphens around them (e.g. "12-16" from
        # the model itself) are not deltas that need spacing.
        import re as _re2
        buf = prog._reasoning_buffer
        buf_compact = _re2.sub(r"[\s\-\d_]+", "", buf)
        for glued in ["worldThe", "diskThen", "meowingPurring", "catsThey"]:
            if glued in buf_compact:
                raise AssertionError(
                    f"deltas were not space-joined: {glued!r} in {buf!r}"
                )
        # The progress message should show the model's rolling output
        # (the last _VISIBLE_BUDGET chars of the buffer). The buffer
        # must have grown from at least one tick — i.e. the progress
        # message captured the streaming text.
        # At least one edit should reflect the captured text. The
        # new format is just the rolling tail (no "thinking:" or
        # "using X:" prefix), so any edit that captured the model's
        # streaming text is a pass.
        assert edits, f"no progress edits at all: {msg.channel.edited!r}"
        # The buffer must show streaming content.
        assert prog._reasoning_buffer.strip(), (
            f"no streaming text was captured: {prog._reasoning_buffer!r}"
        )
        # Final response should contain the same text as the buffer.
        # ProviderResult is a str subclass, so str(result) IS the content
        # we care about. (The real bot reads the .choices[0].message
        # path; for this test we just want to confirm the stream and
        # the final agree.)
        final = str(result)
        import re as _re
        buf_words = set(_re.findall(r"\w+", buf.lower()))
        final_words = set(_re.findall(r"\w+", final.lower()))
        assert buf_words, f"empty buffer: {buf!r}"
        assert final_words, f"empty final: {final!r}"
        # Most of the words should overlap — kimi streamed them too
        overlap = len(buf_words & final_words)
        assert overlap >= min(5, len(buf_words) // 2), (
            f"buffer and final don't agree: buf={buf_words!r} final={final_words!r}"
        )
        await prog.stop()
        await prov.close()

    asyncio.run(drive())


def test_transition_to_final_falls_back_to_editing_the_placeholder_when_the_send_fails():
    """A failed send must not eat the reply.

    The caller reads True from transition_to_final as "on its way" and skips
    sending the first chunk itself. If the fresh send fails (channel gone,
    permissions changed) the answer falls back to editing the placeholder,
    so the text still lands somewhere instead of vanishing.
    """

    async def run():
        msg = FakeMessage()
        prog = _progress_for_known_tool(msg)
        await prog.start()
        posted = msg.channel.sent[0]

        async def boom(*args, **kwargs):
            raise RuntimeError("channel is gone")

        msg.reply = boom
        msg.channel.send = boom

        ok = await prog.transition_to_final("Disk has 50GB free.")
        assert ok is True
        # Let the detached transition task run.
        await _drain()
        return msg, posted

    msg, posted = asyncio.run(run())
    assert len(msg.channel.sent) == 1
    assert posted.content == "Disk has 50GB free."
    assert posted in msg.channel.edited
    assert posted not in msg.channel.deleted


def test_transition_to_final_delivers_exactly_one_answer():
    async def run():
        msg = FakeMessage()
        prog = _progress_for_known_tool(msg)
        await prog.start()
        ok = await prog.transition_to_final("Disk has 50GB free.")
        assert ok is True
        await _drain()
        return msg

    msg = asyncio.run(run())
    assert [m.content for m in msg.channel.sent[1:]] == ["Disk has 50GB free."]
    assert len(msg.replies) == 1


def test_late_tool_dispatch_starts_progress_after_silent_generation(monkeypatch):
    monkeypatch.setattr(tool_progress, "_DEFERRED_POST_WINDOW", 0)
    monkeypatch.setattr(tool_progress, "_GRACE_BEFORE_FIRST_POST", 0)

    async def run():
        msg = FakeMessage()
        prog = tool_progress.ToolProgress(msg)
        await prog.start()
        assert msg.channel.sent == []
        await prog.note_tool("shell")
        await _drain()
        assert [m.content for m in msg.channel.sent] == ["Maxwell is using: `shell`"]
        await prog.stop()
        await _drain()
        assert msg.channel.sent[0]._deleted
    asyncio.run(run())


def test_repeated_working_acknowledgements_are_never_streamed(monkeypatch):
    monkeypatch.setattr(tool_progress, "_DEFERRED_POST_WINDOW", 0)
    monkeypatch.setattr(tool_progress, "_GRACE_BEFORE_FIRST_POST", 0)

    async def run():
        msg = FakeMessage()
        prog = tool_progress.ToolProgress(msg)
        await prog.start()
        for delta in ["working", " on", " it…", "working on it…", "working on it…"]:
            await prog.tick(reasoning_delta=delta)
            await _drain()
        assert msg.channel.sent == []
        await prog.stop()
    asyncio.run(run())


def test_privacy_buffer_keeps_open_private_blocks_hidden_after_truncation():
    prog = _progress_for_known_tool(FakeMessage())
    prog._append("[PRIVATE INTERNAL CONTEXT]")
    for _ in range(12):
        prog._append("Confidential detail. " * 100)
        assert len(prog._reasoning_buffer) <= tool_progress._HARD_FALLBACK_CHARS
        assert prog._render() == "using shell…"
    prog._append("[/PRIVATE INTERNAL CONTEXT]. Checking files.")
    assert prog._render() == "thinking: Checking files. → shell"


def test_privacy_buffer_keeps_long_context_sentences_hidden_after_truncation():
    prog = _progress_for_known_tool(FakeMessage())
    prog._append("Watch signals: ")
    for _ in range(12):
        prog._append("confidential detail " * 100)
        assert len(prog._reasoning_buffer) <= tool_progress._HARD_FALLBACK_CHARS
        assert prog._render() == "using shell…"
    prog._append("End of private sentence. Checking files.")
    assert prog._render() == "thinking: Checking files. → shell"


def test_privacy_buffer_preserves_closed_private_blocks_crossing_the_cut():
    prog = _progress_for_known_tool(FakeMessage())
    prog._append(
        "[PRIVATE INTERNAL CONTEXT]"
        + "Confidential detail. " * 400
        + "[/PRIVATE INTERNAL CONTEXT]. Checking files."
    )
    assert len(prog._reasoning_buffer) <= tool_progress._HARD_FALLBACK_CHARS
    assert prog._render() == "thinking: Checking files. → shell"


def test_privacy_buffer_filters_long_updates_before_posting(monkeypatch):
    monkeypatch.setattr(tool_progress, "_DEFERRED_POST_WINDOW", 0)
    monkeypatch.setattr(tool_progress, "_GRACE_BEFORE_FIRST_POST", 0)

    async def run():
        msg = FakeMessage()
        prog = _progress_for_known_tool(msg)
        await prog.update(
            "shell",
            "[PRIVATE INTERNAL CONTEXT]" + "Confidential detail. " * 400,
        )
        await prog.start()
        await _drain()
        assert len(prog._reasoning_buffer) <= tool_progress._HARD_FALLBACK_CHARS
        assert [message.content for message in msg.channel.sent] == ["using shell…"]
        for _ in range(3):
            prog._last_edit = 0
            await prog.tick(reasoning_delta="More confidential detail. " * 300)
            assert msg.channel.sent[0].content == "using shell…"
        await prog.stop()
        await _drain()

    asyncio.run(run())


def test_concurrent_starts_own_only_one_progress_message(monkeypatch):
    monkeypatch.setattr(tool_progress, "_DEFERRED_POST_WINDOW", 0)
    monkeypatch.setattr(tool_progress, "_GRACE_BEFORE_FIRST_POST", 0)

    async def run():
        msg = FakeMessage()
        original_send = msg.channel.send

        async def yielding_send(*args, **kwargs):
            # Both starters reach the transport in the same loop iteration
            # unless the progress object owns its first send atomically.
            await asyncio.sleep(0)
            return await original_send(*args, **kwargs)

        msg.channel.send = yielding_send
        prog = _progress_for_known_tool(msg)
        await asyncio.gather(prog.start(), prog.start())
        assert len(msg.channel.sent) == 1
        assert prog.posted is msg.channel.sent[0]
        await prog.stop()
        await _drain()
        assert msg.channel.deleted == msg.channel.sent

    asyncio.run(run())

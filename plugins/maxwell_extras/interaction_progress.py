"""Discord user-install progress behavior for slow/tool-backed commands.

Commands keep Discord's deferred interaction as the answer until a tool is
actually dispatched. Tool-backed commands show the concrete tool names; slow
text-only answers never create a generic acknowledgement message.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any

import discord
from tooling.progress import is_hidden_progress_tool
from maxwell.discord.user_install import (
    USER_INSTALL_MESSAGE_CAP,
    UserInstallSession,
    is_ai_turn_command,
    is_user_install_message,
)

_SLOW_AFTER_SECONDS = 10.0
_STATE_TTL_SECONDS = 15 * 60.0
_STATES: dict[str, "_InteractionProgressState"] = {}
_SESSION_PATCHED = False
_TOOL_PROGRESS_PATCHED = False


def _key(interaction: Any) -> str:
    value = getattr(interaction, "id", None)
    return str(value if value is not None else id(interaction))


def _rewind_upload(file: Any) -> None:
    """Seek a Discord upload back to the start.

    A refused channel send reads the file while building the request.
    Webhook follow-ups do not seek on their first attempt, so the same
    file would be stored as an empty attachment.
    """
    reset = getattr(file, "reset", None)
    if not callable(reset):
        return
    try:
        reset(seek=True)
    except Exception:
        return


def _rewind_uploads(file: Any = None, files: Any = None) -> None:
    if file is not None:
        _rewind_upload(file)
    if isinstance(files, (list, tuple)):
        for item in files:
            _rewind_upload(item)


class _InteractionProgressState:
    def __init__(self, interaction: Any):
        self.interaction = interaction
        self.started = time.monotonic()
        self.escalated = False
        self.status_set = False
        self.status_message: Any | None = None
        self.completed = False
        self.session: Any = None
        self.tool_calls: list[str] = []
        self.tool_status_last_edit = 0.0
        self.tool_status_task: asyncio.Task | None = None
        self.timer: asyncio.Task | None = None
        self.cleanup: asyncio.Task | None = None
        self.lock = asyncio.Lock()


def _state_for_interaction(interaction: Any) -> _InteractionProgressState | None:
    return _STATES.get(_key(interaction))


def _state_for_message(message: Any) -> _InteractionProgressState | None:
    interaction = getattr(message, "interaction", None)
    return _state_for_interaction(interaction) if interaction is not None else None


def _spawn(coro: Any) -> asyncio.Task | None:
    try:
        return asyncio.create_task(coro)
    except RuntimeError:
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return None


def _begin(interaction: Any) -> _InteractionProgressState:
    key = _key(interaction)
    old = _STATES.get(key)
    if old is not None:
        return old
    state = _InteractionProgressState(interaction)
    _STATES[key] = state
    state.timer = _spawn(_slow_timer(state))
    state.cleanup = _spawn(_cleanup_later(key, state))
    return state


async def _cleanup_later(key: str, state: _InteractionProgressState) -> None:
    await asyncio.sleep(_STATE_TTL_SECONDS)
    if _STATES.get(key) is state:
        _STATES.pop(key, None)


def _cancel_timer(state: _InteractionProgressState) -> None:
    task = state.timer
    if task is not None and not task.done() and task is not asyncio.current_task():
        task.cancel()
    state.timer = None


async def _edit_original(
    interaction: Any,
    content: str | None,
    **payload: Any,
) -> Any | None:
    """Edit the deferred response without flattening rich Discord payloads."""

    edit_payload = dict(payload)
    edit_payload["content"] = content
    edit_payload["allowed_mentions"] = discord.AllowedMentions.none()
    edit = getattr(interaction, "edit_original_response", None)
    if callable(edit):
        return await edit(**edit_payload)
    original = getattr(interaction, "original_response", None)
    if callable(original):
        message = await original()
        message_edit = getattr(message, "edit", None)
        if callable(message_edit):
            updated = await message_edit(**edit_payload)
            return updated or message
    return None


async def _mark_working(state: _InteractionProgressState) -> Any | None:
    async with state.lock:
        if state.completed:
            return None
        status = _tool_status_text(state.tool_calls)
        if not status:
            return None
        state.escalated = True
        _cancel_timer(state)
        if state.session is not None:
            # Count the original response so UserInstallSession's documented
            # 1-original + 5-follow-up cap remains true.
            state.session._sent = max(
                int(getattr(state.session, "_sent", 0) or 0), 1
            )
        if state.status_set:
            original = getattr(state.interaction, "original_response", None)
            if callable(original):
                with contextlib.suppress(Exception):
                    state.status_message = await original()
                    return state.status_message
            return state.status_message
        try:
            posted = await _edit_original(state.interaction, status)
        except Exception:
            # A tool can race the initial defer. Keep ``escalated`` true so the
            # answer still becomes a follow-up; the next send retries the status.
            return None
        state.status_message = posted
        state.status_set = posted is not None
        return posted


def _tool_status_text(calls: list[str]) -> str:
    counts: dict[str, int] = {}
    order: list[str] = []
    for value in calls:
        name = str(value or "").strip()
        if not name or is_hidden_progress_tool(name):
            continue
        if name not in counts:
            order.append(name)
            counts[name] = 0
        counts[name] += 1
    visible = [
        f"`{name}`" + (f" ×{counts[name]}" if counts[name] > 1 else "")
        for name in order[:8]
    ]
    if len(order) > 8:
        visible.append(f"+{len(order) - 8} more")
    return "Maxwell is using: " + ", ".join(visible) if visible else ""


async def _flush_tool_status(state: _InteractionProgressState) -> None:
    async with state.lock:
        if state.completed or not state.status_set or not state.tool_calls:
            return
        try:
            await _edit_original(
                state.interaction, _tool_status_text(state.tool_calls)
            )
        except Exception:
            return
        state.tool_status_last_edit = time.monotonic()


async def _flush_tool_status_later(
    state: _InteractionProgressState, delay: float
) -> None:
    try:
        await asyncio.sleep(delay)
        await _flush_tool_status(state)
    except asyncio.CancelledError:
        pass


async def _note_interaction_tool(
    state: _InteractionProgressState, name: str
) -> None:
    if not str(name or "").strip() or is_hidden_progress_tool(name):
        return
    async with state.lock:
        if state.completed:
            return
        state.tool_calls.append(str(name or "").strip())
    await _mark_working(state)
    async with state.lock:
        if state.completed:
            return
        delay = 1.05 - (time.monotonic() - state.tool_status_last_edit)
        if delay <= 0:
            flush_now = True
        else:
            flush_now = False
            if state.tool_status_task is None or state.tool_status_task.done():
                state.tool_status_task = _spawn(
                    _flush_tool_status_later(state, delay)
                )
    if flush_now:
        await _flush_tool_status(state)


def _dismiss_silent_interaction(name: str, result: str) -> bool:
    """True when a reaction or silence is the whole reply.

    The deferred interaction would otherwise stay on screen as
    "Maxwell is using: `react`" or Discord's thinking placeholder.
    """
    text = str(result or "")
    if text.lstrip().lower().startswith("error"):
        return False
    if str(name or "").strip().lower() == "no_response":
        return "__NO_RESPONSE__" in text
    if str(name or "").strip().lower() == "react":
        return "__REACTION_SENT__" in text
    return False


async def _clear_working_status(
    state: _InteractionProgressState,
    *,
    delete: bool = True,
    dismiss_deferred: bool = False,
) -> None:
    """Finish the status; keep it when a slow answer will reply to it."""
    pending = state.tool_status_task
    if pending is not None and not pending.done() and state.tool_calls:
        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(pending), timeout=1.2)
    async with state.lock:
        if state.completed:
            return
        should_delete = delete and (
            (state.escalated and state.status_set) or dismiss_deferred
        )
        state.completed = True
        _cancel_timer(state)
        pending = state.tool_status_task
        state.tool_status_task = None
        if pending is not None and not pending.done():
            pending.cancel()
        if delete:
            state.status_set = False
    if not should_delete:
        return
    delete = getattr(state.interaction, "delete_original_response", None)
    if callable(delete):
        with contextlib.suppress(Exception):
            await delete()
            return
    original = getattr(state.interaction, "original_response", None)
    if callable(original):
        with contextlib.suppress(Exception):
            message = await original()
            delete_message = getattr(message, "delete", None)
            if callable(delete_message):
                await delete_message()


async def _slow_timer(state: _InteractionProgressState) -> None:
    try:
        delay = max(0.0, _SLOW_AFTER_SECONDS - (time.monotonic() - state.started))
        await asyncio.sleep(delay)
        if not state.completed:
            await _mark_working(state)
    except asyncio.CancelledError:
        pass


def _patch_session() -> None:
    global _SESSION_PATCHED
    if _SESSION_PATCHED:
        return

    original_init = UserInstallSession.__init__
    next_send = {"fn": UserInstallSession._send_impl}

    def session_init(self: Any, interaction: Any, *args: Any, **kwargs: Any) -> None:
        original_init(self, interaction, *args, **kwargs)
        state = _state_for_interaction(interaction)
        self._maxwell_progress_state = state
        if state is not None:
            state.session = self
            if state.escalated:
                self._sent = max(int(getattr(self, "_sent", 0) or 0), 1)

    async def session_send(
        self: Any,
        content: str | None = None,
        file: Any = None,
        **kwargs: Any,
    ) -> Any:
        state = getattr(self, "_maxwell_progress_state", None)
        if state is None:
            return await next_send["fn"](self, content=content, file=file, **kwargs)

        await self.ensure_deferred()
        elapsed = time.monotonic() - state.started
        if not state.completed and (
            (not state.escalated and elapsed >= _SLOW_AFTER_SECONDS)
            or (state.escalated and not state.status_set)
        ):
            await _mark_working(state)

        # Keep the rich payload when the final fast answer edits Discord's
        # deferred original response. This matters for /maxwell, whose text is
        # intentionally converted to an embed by the outer transport wrapper.
        fast_payload: dict[str, Any] = {}
        if kwargs.get("embed") is not None:
            fast_payload["embed"] = kwargs["embed"]
        elif kwargs.get("embeds"):
            fast_payload["embeds"] = kwargs["embeds"]
        for key in ("view", "allowed_mentions", "suppress_embeds"):
            if key in kwargs and kwargs[key] is not None:
                fast_payload[key] = kwargs[key]

        extra_files = kwargs.get("files")
        has_file_payload = file is not None or bool(extra_files)
        has_followup_only_payload = kwargs.get("poll") is not None

        # Text answers replace the deferred interaction regardless of latency.
        # Share the tool-status lock so progress cannot overwrite a final answer.
        promote_after_fast_attempt = False
        if (
            not has_file_payload
            and not has_followup_only_payload
            and int(getattr(self, "_sent", 0) or 0) == 0
        ):
            async with state.lock:
                if not state.escalated and not state.completed:
                    text = None if content is None else str(content)
                    if text == "":
                        text = None
                    visible_content = text
                    if visible_content is None and not fast_payload:
                        visible_content = "\u200b"
                    try:
                        sent = await _edit_original(
                            self.interaction,
                            visible_content,
                            **fast_payload,
                        )
                    except Exception:
                        sent = None
                    if sent is not None:
                        state.completed = True
                        _cancel_timer(state)
                        self._sent = 1
                        self._last = sent
                        return sent
                    promote_after_fast_attempt = True

        # If Discord rejected the original-response edit, retain an existing
        # tool status and send the answer as a follow-up.
        if promote_after_fast_attempt:
            await _mark_working(state)

        # Files/polls cannot use the lightweight original-response edit path.
        # Promote to status + follow-up instead.
        if (
            (has_file_payload or has_followup_only_payload)
            and not state.escalated
            and not state.completed
        ):
            await _mark_working(state)

        if state.escalated and not state.completed:
            # Webhook follow-ups cannot carry a message reference. Reply through
            # the channel when possible; preserve privacy and the answer on
            # channels where that is not allowed by editing the original.
            await _clear_working_status(state, delete=False)
            status_message = state.status_message
            flags = getattr(status_message, "flags", None)
            ephemeral = bool(self.ephemeral or getattr(flags, "ephemeral", False) or kwargs.get("ephemeral"))
            channel = getattr(self.interaction, "channel", None)
            send = getattr(channel, "send", None)
            if (
                status_message is not None
                and not ephemeral
                and callable(send)
                and int(getattr(self, "_sent", 0) or 0) < USER_INSTALL_MESSAGE_CAP
            ):
                reply_kwargs = dict(kwargs)
                for key in ("ephemeral", "reference", "mention_author", "stickers"):
                    reply_kwargs.pop(key, None)
                reply_kwargs["allowed_mentions"] = discord.AllowedMentions.none()
                extra_files = reply_kwargs.pop("files", None)
                reply_file = file
                if file is not None and extra_files:
                    reply_kwargs["files"] = [file, *list(extra_files)]
                    reply_file = None
                elif extra_files:
                    reply_kwargs["files"] = list(extra_files)
                try:
                    sent = await send(
                        content,
                        file=reply_file,
                        reference=status_message,
                        mention_author=False,
                        **reply_kwargs,
                    )
                except Exception:
                    sent = None
                if sent is None:
                    _rewind_uploads(reply_file, reply_kwargs.get("files"))
                if sent is not None:
                    self._sent = int(getattr(self, "_sent", 0) or 0) + 1
                    self._last = sent
                    return sent

            if (
                status_message is not None
                and (
                    not ephemeral
                    or bool(getattr(flags, "ephemeral", False))
                )
                and not has_file_payload
                and not has_followup_only_payload
            ):
                text = None if content is None else str(content)
                if text == "":
                    text = None
                visible_content = text
                if visible_content is None and not fast_payload:
                    visible_content = "\u200b"
                try:
                    sent = await _edit_original(
                        self.interaction, visible_content, **fast_payload
                    )
                except Exception:
                    sent = None
                if sent is not None:
                    state.status_set = False
                    state.status_message = None
                    self._sent = max(int(getattr(self, "_sent", 0) or 0), 1)
                    self._last = sent
                    return sent
        return await next_send["fn"](self, content=content, file=file, **kwargs)

    session_init._maxwell_interaction_progress_wrapped = True  # type: ignore[attr-defined]
    session_init._maxwell_original = original_init  # type: ignore[attr-defined]
    session_send._maxwell_interaction_progress_wrapped = True  # type: ignore[attr-defined]
    UserInstallSession.__init__ = session_init

    def progress_factory(original_send):
        next_send["fn"] = original_send
        return session_send

    from maxwell.discord.user_install import wrap_session_send

    wrap_session_send(progress_factory, name="interaction_progress", priority=50)
    _SESSION_PATCHED = True


def _patch_tool_progress() -> None:
    """Keep user-install progress on the original interaction message."""
    global _TOOL_PROGRESS_PATCHED
    if _TOOL_PROGRESS_PATCHED:
        return
    try:
        from tooling.progress import ToolProgress
    except Exception:
        return
    if getattr(ToolProgress._post_reply, "_maxwell_interaction_progress_wrapped", False):
        _TOOL_PROGRESS_PATCHED = True
        return

    original_post = ToolProgress._post_reply
    original_stop = ToolProgress.stop

    async def post_reply(self: Any, content: str) -> Any:
        if str(getattr(self, "_platform", "")) == "user_install":
            state = _state_for_message(getattr(self, "_msg", None))
            if state is not None:
                posted = await _mark_working(state)
                if posted is not None:
                    return posted
        return await original_post(self, content)

    async def stop(self: Any) -> None:
        if str(getattr(self, "_platform", "")) != "user_install":
            await original_stop(self)
            return
        # The original interaction is a persistent status by design; do not
        # delete it when a tool batch finishes.
        self._stopped = True
        for attr in ("_post_task", "_deferred_task"):
            task = getattr(self, attr, None)
            if task is not None and not task.done():
                task.cancel()
            setattr(self, attr, None)
        self._posted = None

    post_reply._maxwell_interaction_progress_wrapped = True  # type: ignore[attr-defined]
    post_reply._maxwell_original = original_post  # type: ignore[attr-defined]
    stop._maxwell_interaction_progress_wrapped = True  # type: ignore[attr-defined]
    stop._maxwell_original = original_stop  # type: ignore[attr-defined]
    ToolProgress._post_reply = post_reply
    ToolProgress.stop = stop
    _TOOL_PROGRESS_PATCHED = True


def install_interaction_progress(bot: Any, ctx: Any = None) -> None:
    """Install concrete tool-status delivery once for this bot."""
    if getattr(bot, "_maxwell_interaction_progress_installed", False):
        return

    _patch_session()
    _patch_tool_progress()

    async def pre_handler(_bot_obj: Any, interaction: Any) -> bool:
        if is_ai_turn_command(interaction):
            _begin(interaction)
        return False

    from maxwell.discord.user_install import register_interaction_handler

    register_interaction_handler(
        # Discovery and settings commands are consumed by higher-level app
        # handlers. Start the slow timer only after those handlers decline,
        # immediately before an AI turn falls through to the default handler.
        pre_handler, priority=1000, name="interaction_progress"
    )

    async def before_tool(payload) -> None:
        from .task_job_store import active_job
        if active_job.get() is not None:
            return
        data = getattr(payload, "data", payload) or {}
        message = data.get("message")
        if message is not None and is_user_install_message(message):
            state = _state_for_message(message)
            if state is not None:
                await _note_interaction_tool(state, str(data.get("name") or ""))

    async def after_tool(payload) -> None:
        from .task_job_store import active_job
        if active_job.get() is not None:
            return
        data = getattr(payload, "data", payload) or {}
        message = data.get("message")
        name = str(data.get("name") or "")
        if (
            message is not None
            and is_user_install_message(message)
            and _dismiss_silent_interaction(name, str(data.get("result") or ""))
        ):
            state = _state_for_message(message)
            if state is not None:
                await _clear_working_status(state, dismiss_deferred=True)

    if ctx is not None and hasattr(ctx, "register_hook"):
        ctx.register_hook("before_tool", before_tool, priority=40)
        ctx.register_hook("after_tool", after_tool, priority=40)
    elif hasattr(bot, "hooks") and bot.hooks is not None:
        bot.hooks.register("maxwell_extras", "before_tool", before_tool, priority=40)
        bot.hooks.register("maxwell_extras", "after_tool", after_tool, priority=40)

    bot._maxwell_interaction_progress_installed = True


async def uninstall_interaction_progress(bot: Any) -> None:
    """Retire timers and class wrappers before the next plugin module loads."""
    global _SESSION_PATCHED, _TOOL_PROGRESS_PATCHED

    tasks = {
        task
        for state in _STATES.values()
        for task in (state.timer, state.cleanup, state.tool_status_task)
        if task is not None and task is not asyncio.current_task()
    }
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _STATES.clear()

    from tooling.progress import ToolProgress

    for cls, name in (
        (UserInstallSession, "__init__"),
        (ToolProgress, "_post_reply"),
        (ToolProgress, "stop"),
    ):
        wrapped = getattr(cls, name)
        original = getattr(wrapped, "_maxwell_original", None)
        if original is not None and getattr(wrapped, "_maxwell_interaction_progress_wrapped", False):
            setattr(cls, name, original)
    bot._maxwell_interaction_progress_installed = False
    _SESSION_PATCHED = False
    _TOOL_PROGRESS_PATCHED = False


__all__ = ["install_interaction_progress", "uninstall_interaction_progress"]

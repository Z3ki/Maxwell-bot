"""Inbound request admission, outcome recording and reply dispatch.

Split out of bot.py; methods keep their original bodies.
"""

from bot_parts import followups
from bot_common import (
    Any,
    BYOK_BUDGET_EXEMPT_TOOLS,
    BYOK_TOOL_CALL_LIMIT,
    MaxwellBot,
    MessageQuotaExceeded,
    OPERATOR_MAILBOX_TOOLS,
    PUBLIC_RUNTIME_BLOCKED_TOOLS,
    RESULT_TOOL_NAMES,
    _REQUEST_TERMINAL,
    _current_byok_tool_budget,
    _current_inbound,
    _current_inbound_effects,
    _current_inbox_notices,
    _current_request_provider,
    aiohttp,
    asyncio,
    begin_generated_files,
    begin_web_references,
    cancel_once,
    contextlib,
    discord,
    guild_capability_for_tool,
    hydration_value,
    is_user_install_message,
    json,
    logger,
    math,
    reset_generated_files,
    reset_web_references,
    resolve_unanswered_interaction,
    time,
)



from utils import actor_is_admin

class RequestPipelineMixin:

    def _get_channel_lock(self, channel_id: str) -> asyncio.Lock:
        return self._channel_locks.get(channel_id)

    def _channel_lock_timeout(self) -> float:
        """How long to wait for the short memory-write critical section.

        This lock no longer spans reply generation, so the wait is bounded by
        a SQLite write rather than by a provider call plus a tool loop. It can
        be short, and a timeout here is now a genuine anomaly instead of the
        routine outcome it used to be.
        """
        raw = (getattr(self, "_control", None) or {}).get(
            "channel_lock_timeout_seconds", 15
        )
        try:
            return max(3.0, min(float(raw), 60.0))
        except (TypeError, ValueError):
            return 15.0

    def _on_reply_queue_drop(self, channel_id: str, entry: Any, why: str) -> None:
        """Record a queue eviction so a drop is never fully silent.

        The queue only evicts stale entries and soft chatter, but a drop is
        still the one outcome worth counting: if this number climbs the room
        is generating turns faster than the bot can answer them, which is a
        capacity problem and not something to discover from user complaints.
        """
        if isinstance(entry.message, followups.Delivery):
            return
        stats = getattr(self, "_reply_drop_counts", None)
        if not isinstance(stats, dict):
            stats = {}
            self._reply_drop_counts = stats
        stats[why] = int(stats.get(why, 0) or 0) + 1
        status = {
            "deferred": "deferred",
            "channel cleared": "superseded",
            "same_user_interrupt": "superseded",
        }.get(why, "suppressed")
        MaxwellBot._record_request_outcome(self, entry.message, status, f"queue_{why}")

    async def _request_state(self, message) -> dict:
        journal = getattr(self, "_request_journal", None)
        mid = str(getattr(message, "id", "") or "")
        return ((await journal.submit(journal.get, mid)) or {}) if journal is not None and mid else {}

    def _record_request_outcome(self, message, status: str, reason: str = "") -> asyncio.Future:
        """Queue callbacks enqueue immediately; async callers await durability."""
        journal = getattr(self, "_request_journal", None)
        mid = str(getattr(message, "id", "") or "")
        if journal is None or not mid:
            future = asyncio.get_running_loop().create_future()
            future.set_result(None)
            return future

        def record():
            row = journal.get(mid)
            if not row or (row["status"] in _REQUEST_TERMINAL and not (
                row["status"] == status == "delivered" and reason == "partial_delivery"
            )):
                return None
            journal.update(mid, status, reason=reason)
            return row

        def completed(future):
            if future.cancelled():
                return
            try:
                row = future.result()
            except Exception as exc:
                logger.error("Journal outcome failed mid=%s status=%s error=%s",
                             mid, status, type(exc).__name__)
                return
            if row is None:
                return
            if status in _REQUEST_TERMINAL:
                (getattr(self, "_interaction_requests", None) or {}).pop(mid, None)
            logger.info(
                "inbound mid=%s cid=%s stage=%s reason=%s attempts=%s effects=%s",
                mid, row["channel_id"], status, reason,
                row["attempts"], row["effects_started"],
            )

        future = journal.submit(record)
        future.add_done_callback(completed)
        return future

    async def _mark_request_effect(self, message) -> None:
        """Commit the checkpoint before HTTP without blocking the Discord loop."""
        from plugins.maxwell_extras.task_job_store import active_job
        worker = active_job.get()
        if worker is not None:
            await worker[0].checkpoint(worker[1])
            return
        journal = getattr(self, "_request_journal", None)
        mid = str(getattr(message, "id", "") or "")
        if journal is None or not mid:
            return

        def checkpoint():
            row = journal.get(mid)
            if row and row["status"] == "superseded":
                raise asyncio.CancelledError
            if row and not row["effects_started"]:
                journal.update(mid, row["status"], effects_started=True)
                return row
            return None

        row = await journal.submit(checkpoint)
        if row:
            logger.info("inbound mid=%s cid=%s stage=effect_started",
                        mid, row["channel_id"])

    async def _record_delivery(self, message, sent) -> None:
        journal = getattr(self, "_request_journal", None)
        mid = str(getattr(message, "id", "") or "")
        if journal is None or not mid or sent is None or not getattr(sent, "id", None):
            return

        def delivered():
            journal.note_response(mid, sent.id)
            row = journal.get(mid)
            if row and row["status"] not in _REQUEST_TERMINAL:
                journal.update(mid, "delivered", effects_started=True, response_id=str(sent.id))
            return row

        row = await journal.submit(delivered)
        if row:
            (getattr(self, "_interaction_requests", None) or {}).pop(mid, None)
            logger.info("inbound mid=%s cid=%s stage=delivered response_id=%s",
                        mid, row["channel_id"], sent.id)

    def _inbound_setting(
        self, key: str, default: float, low: float, high: float
    ) -> float:
        try:
            value = float((getattr(self, "_control", None) or {}).get(key, default))
            return max(low, min(value, high)) if math.isfinite(value) else default
        except (TypeError, ValueError):
            return default

    async def _invoke_request_tool(
        self, inbound_message, tool_identifier: str, handler, /, **tool_args
    ):
        """Track live completion separately from the durable no-replay checkpoint.

        Dispatcher parameters are positional-only and must not share names with
        tool arguments. ``create_site(name=...)`` / ``host_file(name=...)`` used
        to raise ``TypeError: got multiple values for argument 'name'`` because
        the identifier was also called ``name``.
        """
        # Refused calls have not performed an effect and must leave fallback
        # delivery and retry eligibility intact.
        tool_args.pop("message", None)
        tool_args.pop("self", None)
        denied = MaxwellBot._authorize_tool_execution(
            self, inbound_message, tool_identifier, handler, tool_args
        )
        if denied:
            raise PermissionError(denied)
        if tool_identifier not in {"no_response", "more_tools", "reasoning"}:
            await MaxwellBot._mark_request_effect(self, inbound_message)
        state = _current_inbound_effects.get()
        if state and state["message_id"] != str(
            getattr(inbound_message, "id", "") or ""
        ):
            state = None
        if state is not None:
            state["tools_running"] += 1
            if tool_identifier not in RESULT_TOOL_NAMES and tool_identifier not in {
                "no_response", "more_tools", "reasoning"
            }:
                state["uncertain"] = True
            # Legacy tools can send directly, without the slowmode wrapper.
            if tool_identifier in {
                "create_poll",
                "create_thread", "thread_control", "send_message", "send_file", "shell", "send_meme",
                "send_media", "send_gif", "forward_message", "send_rich_message",
            }:
                state["send_attempted"] = True
        try:
            # The durable checkpoint awaits I/O, so policy may have changed
            # since preflight. Recheck immediately before execution.
            denied = MaxwellBot._authorize_tool_execution(
                self, inbound_message, tool_identifier, handler, tool_args
            )
            if denied:
                raise PermissionError(denied)
            if _current_request_provider.get() is not None and not MaxwellBot._byok_budget_exempt(
                tool_identifier, handler
            ):
                budget = _current_byok_tool_budget.get()
                # All parallel calls in a native tool batch share this mutable
                # request budget. Increment synchronously before execute() so
                # sibling tasks cannot race past the provider's call cap.
                if not isinstance(budget, dict) or budget.get("calls", 0) >= BYOK_TOOL_CALL_LIMIT:
                    raise PermissionError("refused: personal provider tool-call limit reached")
                budget["calls"] += 1
            result = await handler.execute(inbound_message, **tool_args)
            if state is not None:
                if str(result or "").lstrip().lower().startswith(
                    ("error", "could not", "failed", "refused")
                ):
                    state["uncertain"] = True
                else:
                    state["tools_completed"] += 1
            return result
        except BaseException:
            if state is not None:
                state["uncertain"] = True
            raise
        finally:
            if state is not None:
                state["tools_running"] -= 1

    @staticmethod
    def _byok_budget_exempt(identifier: str, handler) -> bool:
        """True for the reply tools a personal-key turn may always call."""
        canonical = str(
            getattr(handler, "tool_name", None)
            or getattr(handler, "name", None)
            or identifier
        ).strip()
        return canonical in BYOK_BUDGET_EXEMPT_TOOLS or identifier in BYOK_BUDGET_EXEMPT_TOOLS

    def _authorize_tool_execution(
        self, message, identifier: str, handler, arguments: dict | None = None
    ) -> str | None:
        """Independent authorization check immediately before tool execution.

        Tool catalogs and hooks are presentation/extensibility layers. This
        check runs for native, recovered-text, alias, and internal dispatches.
        """
        canonical = str(
            getattr(handler, "tool_name", None)
            or getattr(handler, "name", None)
            or identifier
        ).strip()
        if not canonical:
            return "refused: tool identity is missing"
        preferences = getattr(self, "_user_preferences", None)
        created = getattr(message, "created_at", None)
        author = getattr(message, "author", None)
        if preferences is not None and created is not None and author is not None:
            if not preferences.request_allowed(author.id, created.timestamp()):
                return "refused: this request predates your privacy deletion or settings are unavailable; send a new request"
        control = getattr(self, "_control", None) or {}
        if not control.get("tools_enabled", True):
            return "refused: tools are disabled"
        from plugins.maxwell_extras.task_workers import GITHUB_ACCOUNT_ACTIONS, _inside_worker
        if _inside_worker.get() and canonical == "github_repo" and ((arguments or {}).get("action") in GITHUB_ACCOUNT_ACTIONS or "token" in (arguments or {})):
            return "refused: workers cannot change accounts or repository permissions"
        if _current_request_provider.get() is not None and not MaxwellBot._byok_budget_exempt(
            identifier, handler
        ):
            budget = _current_byok_tool_budget.get()
            if not isinstance(budget, dict) or budget.get("calls", 0) >= BYOK_TOOL_CALL_LIMIT:
                return "refused: personal provider tool-call limit reached"
        disabled = set(control.get("disabled_tools", []) or [])
        if canonical in disabled or identifier in disabled:
            return "refused: this tool is disabled"
        if (
            canonical == "delegate_task"
            and str(MaxwellBot._message_tool_platform(self, message)).strip()
            != "discord"
        ):
            return "refused: subagents are only available in normal chat and DMs"
        if (getattr(getattr(self, "config", None), "MAXWELL_RESTRICT_PUBLIC_RUNTIME", False)
                and canonical in PUBLIC_RUNTIME_BLOCKED_TOOLS):
            return "refused: this tool is retired from the public runtime"

        author = getattr(message, "author", None)
        user_id = str(getattr(author, "id", "") or "").strip()
        admin = actor_is_admin(self, message)
        if canonical in OPERATOR_MAILBOX_TOOLS and not admin:
            return "refused: the operator mailbox is restricted to Maxwell operators"
        needs_identity = bool(
            getattr(handler, "requires_admin", False)
            or getattr(handler, "required_discord_permissions", ())
            or canonical == "shell"
        )
        if needs_identity and not user_id.isdigit():
            return "refused: authenticated requester identity is unavailable"

        manager = getattr(self, "plugin_manager", None)
        plugin_entry = None
        guild = getattr(message, "guild", None)
        guild_id = str(
            getattr(guild, "id", None)
            or getattr(message, "guild_id", None)
            or ""
        )
        if manager is not None:
            plugin_entry = getattr(manager, "all_plugin_tools", {}).get(canonical)
            if plugin_entry:
                try:
                    allowed = manager.get_available_tools(
                        user_id=user_id,
                        platform=MaxwellBot._message_tool_platform(self, message),
                        guild_id=guild_id,
                    )
                except Exception:
                    logger.exception("Tool availability check failed for %s", canonical)
                    return "refused: tool availability could not be verified"
                if canonical not in allowed:
                    return "refused: this tool is unavailable to this user"


        capability = guild_capability_for_tool(
            canonical, plugin_owned=plugin_entry is not None
        )
        server_disabled = (
            (getattr(self, "_control", None) or {}).get(
                "guild_disabled_capabilities", {}
            ) or {}
        ).get(guild_id, [])
        if guild_id and capability in server_disabled:
            return f"refused: this server has disabled the {capability} capability"

        if bool(getattr(handler, "requires_admin", False)) and not admin:
            return "refused: this tool is restricted to Maxwell operators"

        from maxwell_core.tools.spec import normalize_permission_names

        try:
            required_perms = normalize_permission_names(
                getattr(handler, "required_discord_permissions", ()),
                field_name="required_discord_permissions",
            )
        except TypeError:
            # Unreadable requirement: refuse rather than run unchecked.
            return "refused: this tool declares invalid permission requirements"
        if required_perms:
            guild = getattr(message, "guild", None)
            if guild is None:
                return "refused: this tool requires a server permission context"
            from tooling.helpers import _missing_cap

            for permission in required_perms:
                denial = _missing_cap(
                    guild,
                    permission,
                    message,
                    channel=getattr(message, "channel", None),
                )
                if denial:
                    return denial

        visibility = str(getattr(message, "response_visibility", "public") or "public")
        private_side_effects = {
            "forward_message", "create_poll", "create_thread",
            "react", "create_invite", "leave_server",
            "thread_control", "delete_message", "edit_message", "purge_messages",
            "pin_message", "kick_member", "ban_member", "unban_member",
            "timeout_member", "softban_member", "voice_mod", "set_member_nickname",
            "set_nickname", "create_channel", "edit_channel", "delete_channel",
            "create_category", "edit_category", "delete_category", "set_channel_permissions",
            "move_channel", "clone_channel", "sync_channel", "manage_role",
            "manage_emoji", "manage_invites", "edit_server", "change_avatar",
            "send_media", "send_meme", "send_gif",
            "create_site", "edit_site", "delete_site", "host_file", "site_server",
            "reminder",
        }
        args = arguments or {}
        action = str(args.get("action") or "list").strip().lower()
        site_read = canonical in {"edit_site", "site_server"} and (
            action in {
                "list", "ls", "files", "read", "cat", "get", "status", "info",
                "logs", "log", "tail", "check", "validate", "lint",
            }
            or (canonical == "site_server" and action == "request"
                and str(args.get("method") or "GET").upper() in {"GET", "HEAD", "OPTIONS"})
        )
        if visibility == "private" and canonical in private_side_effects and not site_read:
            return "refused: choose Public visibility before requesting a server-wide side effect"

        args = arguments or {}
        try:
            encoded = json.dumps(args, ensure_ascii=False, default=str).encode("utf-8")
        except Exception:
            return "refused: tool arguments are not valid JSON data"
        if len(encoded) > 256 * 1024 or len(args) > 128:
            return "refused: tool arguments exceed the request size limit"
        try:
            import jsonschema

            schema_getter = getattr(handler, "get_parameters", None)
            schema = schema_getter() if callable(schema_getter) else None
            if isinstance(schema, dict) and schema.get("type") == "object":
                jsonschema.Draft202012Validator(schema).validate(args)
        except ImportError:
            return "refused: argument schema validation is unavailable"
        except Exception as exc:
            return f"refused: invalid arguments ({type(exc).__name__})"
        return None

    async def _request_failure(
        self, message, reason: str, *, retryable=False, normal_completion=False
    ) -> None:
        row = (await self._request_state(message))
        if not row or row["status"] in _REQUEST_TERMINAL:
            return
        attempts = int(self._inbound_setting("inbound_retry_attempts", 2, 1, 5))
        if retryable and not row["effects_started"] and row["attempts"] < attempts:
            await self._record_request_outcome(message, "deferred", reason)
            return
        # A tool/send may have succeeded before its confirmation was lost.
        # Never automatically repeat the operation, including after restart.
        state = _current_inbound_effects.get()
        completed_without_send = (
            normal_completion
            and state is not None
            and state["message_id"] == str(getattr(message, "id", "") or "")
            and state["tools_completed"] > 0
            and state["tools_running"] == 0
            and not state["send_attempted"]
            and not state["uncertain"]
        )
        if row["effects_started"] and not completed_without_send:
            reason = f"uncertain_after_effect:{reason}"
        elif row["directed"] and self._control.get("error_replies", True):
            try:
                await self._mark_request_effect(message)
                sent = await asyncio.wait_for(
                    self._send_with_slowmode(
                        message.channel,
                        (
                            "I couldn't produce a final reply after using tools. "
                            "I won't repeat those actions automatically."
                            if row["effects_started"]
                            else "I couldn't finish that request. Please try again."
                        ),
                        reply_to=message,
                    ),
                    timeout=10,
                )
                await self._record_delivery(message, sent)
                if (await self._request_state(message)).get("status") == "delivered":
                    return
            except Exception as exc:
                reason = f"fallback_failed:{type(exc).__name__}"
        await self._record_request_outcome(message, "failed", reason)

    async def _run_reliable_turn(self, message, content: str | None = None):
        """Own the entire turn, including preparation, cancellation and cleanup."""
        if isinstance(message, followups.Delivery):
            return await self._followups.send(message, content)
        journal = getattr(self, "_request_journal", None)
        max_attempts = int(self._inbound_setting("inbound_retry_attempts", 2, 1, 5))

        def begin_turn():
            row = journal.get(str(getattr(message, "id", "") or ""))
            if row and row["status"] not in _REQUEST_TERMINAL and not row["effects_started"] and row["attempts"] < max_attempts:
                journal.begin(row["message_id"])
            return row or {}

        token = _current_inbound.set(message)
        inbox_token = _current_inbox_notices.set(())
        from premium_access import current_plan, load_plan
        plan_token = current_plan.set(None)
        request_provider_token = _current_request_provider.set(None)
        byok_budget_token = _current_byok_tool_budget.set({"calls": 0})
        web_references_token = begin_web_references()
        generated_files_token = begin_generated_files()
        effects_token = _current_inbound_effects.set({
            "message_id": str(getattr(message, "id", "") or ""),
            "tools_running": 0,
            "tools_completed": 0,
            "send_attempted": False,
            "uncertain": False,
        })
        cid = str(getattr(getattr(message, "channel", None), "id", "") or "")
        current = asyncio.current_task()
        self._active_requests[cid] = current
        self._active_request_user[cid] = str(getattr(message.author, "id", ""))
        active_messages = getattr(self, "_active_request_messages", None)
        if active_messages is None:
            active_messages = self._active_request_messages = {}
        active_messages[cid] = message
        started = time.monotonic()
        request_provider = None
        user_install = is_user_install_message(message)
        from diagnostics_safety import log_context
        from uuid import uuid4
        from usage_metrics import record_event
        trigger = "interaction" if user_install else "message"
        metadata = {
            "trigger": trigger,
            "user_id": str(getattr(getattr(message, "author", None), "id", "") or ""),
            "guild_id": str(getattr(getattr(message, "guild", None), "id", "") or ""),
            "channel_id": cid,
        }
        turn_counts = {"model_calls": 0, "tool_count": 0}
        log_token = log_context.set({
            **{k: v for k, v in metadata.items() if k != "user_id"},
            "correlation_id": uuid4().hex,
            "turn_counts": turn_counts,
        })
        turn_outcome = "completed"
        turn_error = None
        cancelled = False
        try:
            row = await journal.submit(begin_turn) if journal is not None else {}
            if not user_install:
                channel = getattr(message, "channel", None)
                if isinstance(channel, discord.DMChannel):
                    trigger = "dm"
                elif isinstance(channel, discord.GroupChannel):
                    trigger = "group"
                elif row:
                    trigger = "directed" if row.get("directed") else "ambient"
                metadata["trigger"] = trigger
                log_context.set({**(log_context.get() or {}), "trigger": trigger})
            if row and row["status"] in _REQUEST_TERMINAL:
                turn_outcome = row["status"]
                return
            if row and row["effects_started"]:
                turn_outcome = "failed"
                await self._record_request_outcome(message, "failed", "interrupted_after_effect")
                return
            if row and row["attempts"] >= max_attempts:
                turn_outcome = "failed"
                await self._request_failure(message, "retry_budget_exhausted")
                return
            uid = str(getattr(message.author, "id", ""))
            current_plan.set((uid, await load_plan(self, uid)))
            jobs = getattr(self, "_task_jobs", None)
            if jobs is not None:
                await jobs.refresh_user(uid)
            request_provider = await self._personal_provider(message)
            if request_provider is not None:
                _current_request_provider.set(request_provider)
            from provider_limits import request_turn_timeout_seconds
            timeout = request_turn_timeout_seconds(self, request_provider, premium=current_plan.get() == (uid, "premium"))
            async with asyncio.timeout(timeout):
                if row:
                    reason = self._queued_request_policy_reason(message)
                    if reason:
                        turn_outcome = "suppressed"
                        await self._record_request_outcome(message, "suppressed", reason)
                        return
                await self._handle_message(message, content)
            row = (await self._request_state(message))
            turn_outcome = row.get("status") or "completed"
            if row.get("status") == "delivered":
                await self._mark_inbox_announced()
            if row and row["status"] not in _REQUEST_TERMINAL:
                turn_outcome = "failed"
                await self._request_failure(
                    message, "no_visible_output", retryable=True, normal_completion=True
                )
        except asyncio.CancelledError:
            turn_outcome = "cancelled"
            turn_error = "CancelledError"
            cancelled = True
            row = (await self._request_state(message))
            # A /maxwell interaction is answered now (see finally), so it must
            # not also be retried later.
            await self._record_request_outcome(message,
            "failed" if row.get("effects_started") or user_install else "deferred",
            "cancelled_after_effect" if row.get("effects_started") else "cancelled",)
            raise
        except MessageQuotaExceeded as exc:
            turn_outcome = "failed"
            turn_error = type(exc).__name__
            try:
                await self._mark_request_effect(message)
                sent = await self._send_with_slowmode(
                    message.channel, str(exc), reply_to=message
                )
                await self._record_delivery(message, sent)
            except Exception:
                logger.exception("Could not deliver message quota notice")
                await self._record_request_outcome(message, "failed", "quota_notice_failed")
        except Exception as exc:
            turn_outcome = "failed"
            turn_error = type(exc).__name__
            logger.warning(
                "Turn failed",
                extra={"safe_log": True, "error_type": turn_error},
                exc_info=True,
            )
            logger.warning(
                "inbound mid=%s cid=%s stage=turn_error error=%s",
                getattr(message, "id", ""),
                cid,
                type(exc).__name__,
            )
            await self._request_failure(
                message,
                type(exc).__name__,
                retryable=isinstance(
                    exc, (TimeoutError, ConnectionError, aiohttp.ClientError)
                ),
            )
        finally:
            if user_install:
                # Defensive: every exit path must leave the deferred
                # interaction with a final reply, or /maxwell stays stuck.
                try:
                    await resolve_unanswered_interaction(
                        self, message, cancelled=cancelled, turn_finished=True
                    )
                except Exception:
                    logger.exception("user-install interaction fallback failed")
            # _handle_message's historic inner finally starts after preparation.
            # This outer cleanup also covers failures before that point.
            state = (getattr(self, "_inflight_context", None) or {}).get(
                str(getattr(message, "id", "") or "")
            )
            await MaxwellBot._release_turn_context(self, state)
            service = getattr(self, "_followups", None)
            if service:
                with contextlib.suppress(Exception):
                    service.finish(cid, message.id, turn_outcome)
            MaxwellBot._clear_turn_flags(self, cid, current)
            if active_messages.get(cid) is message:
                active_messages.pop(cid, None)
            if request_provider is not None:
                with contextlib.suppress(Exception):
                    await request_provider.close()
            current_plan.reset(plan_token)
            _current_request_provider.reset(request_provider_token)
            _current_byok_tool_budget.reset(byok_budget_token)
            reset_web_references(web_references_token)
            reset_generated_files(generated_files_token)
            _current_inbound.reset(token)
            _current_inbox_notices.reset(inbox_token)
            _current_inbound_effects.reset(effects_token)
            logger.info(
                "inbound mid=%s cid=%s stage=turn_finished duration_ms=%d",
                getattr(message, "id", ""),
                cid,
                (time.monotonic() - started) * 1000,
            )
            logger.info(
                "Turn finished",
                extra={"safe_log": True, "trigger": trigger, "channel_id": cid,
                       "guild_id": metadata["guild_id"], "outcome": turn_outcome,
                       "duration_ms": (time.monotonic() - started) * 1000,
                       **turn_counts},
            )
            data_dir = getattr(getattr(self, "config", None), "DATA_DIR", None)
            if data_dir is not None:
                with contextlib.suppress(Exception):
                    record_event(
                        data_dir, "turn", **metadata,
                        duration_ms=(time.monotonic() - started) * 1000,
                        success=turn_outcome in {"completed", "delivered"},
                        outcome=turn_outcome, error_type=turn_error,
                    )
                    if turn_error and turn_error != "CancelledError":
                        record_event(data_dir, "error", **metadata,
                                     error_type=turn_error, outcome="turn")
            log_context.reset(log_token)

    def _queued_request_policy_reason(self, message) -> str:
        """Policy can change while an accepted request waits in the queue."""
        control = self._control
        cid = str(message.channel.id)
        if not control.get("bot_enabled", True):
            return "bot_disabled"
        author = message.author
        if (
            str(author.id) in (getattr(self, "_blacklist", None) or set())
            or str(author.id) in set(control.get("ignore_users", []) or [])
        ) and not actor_is_admin(self, message):
            return "ignored_author"
        if is_user_install_message(message):
            return ""
        if cid in set(control.get("blocked_channels", []) or []):
            return "blocked_channel"
        allowed = set(control.get("allowed_channels", []) or [])
        if allowed and cid not in allowed:
            return "channel_not_allowed"
        if self._solo_blocks(message):
            return "solo_restriction"
        if isinstance(message.channel, discord.DMChannel):
            if not self._dm_replies_allowed(message):
                return "dm_replies_disabled"
        elif isinstance(message.channel, discord.GroupChannel):
            if not control.get("reply_groups", True):
                return "group_replies_disabled"
        elif message.guild and not control.get("reply_mentions", True):
            return "mention_replies_disabled"
        return ""

    async def _dispatch_reply(self, message, content: str, *, directed: bool) -> str:
        """Hand a message to the per-channel reply queue.

        Replaces the old "take the channel lock or drop the message" contract.
        A turn already running in the room no longer costs the newer message
        its reply — it waits its turn.
        """
        channel_id = str(getattr(getattr(message, "channel", None), "id", "") or "")
        if not channel_id:
            await MaxwellBot._record_request_outcome(self, message, "failed", "missing_channel")
            return "dropped"
        if getattr(self, "_draining", False):
            await MaxwellBot._record_request_outcome(self, message, "suppressed", "draining")
            return "dropped"
        if hydration_value(self, message, "hydration_failed", False):
            await MaxwellBot._record_request_outcome(self, message, "suppressed", "unresolved_pointer")
            return "dropped"
        same_user_check = getattr(self, "_is_same_user_interrupt", None)
        same_user_interrupt = bool(same_user_check(message)) if callable(same_user_check) else False
        if same_user_interrupt:
            if not self._note_same_user_latest(message):
                await self._record_request_outcome(message, "superseded", "same_user_interrupt")
                return "superseded"
            drop_author = getattr(self._reply_queue, "drop_author", None)
            if callable(drop_author):
                for entry in drop_author(
                    channel_id,
                    getattr(message.author, "id", ""),
                    keep=is_user_install_message,
                ):
                    await self._record_request_outcome(entry.message, "superseded", "same_user_interrupt")
        journal = getattr(self, "_request_journal", None)
        if journal is not None:
            await journal.submit(journal.accept, message.id,
            channel_id,
            getattr(message.author, "id", ""),
            directed=directed,)
            row = (await MaxwellBot._request_state(self, message))
            if row.get("status") in _REQUEST_TERMINAL:
                return "duplicate"
            if self._reply_queue.contains(channel_id, message.id):
                return "duplicate"
            await journal.submit(journal.update, message.id, "queued", directed=directed)
        burst: list[Any] = []
        with contextlib.suppress(Exception):
            burst = list(getattr(message, "_watch_burst", None) or [])
        outcome = self._reply_queue.submit(
            channel_id,
            message,
            content,
            directed=directed,
            burst=burst,
        )
        if outcome in {"deferred", "dropped"}:
            await MaxwellBot._record_request_outcome(self,
            message,
            "deferred" if directed else "suppressed",
            f"queue_{outcome}",)
        if outcome == "queued":
            logger.info(
                "Reply queued for %s behind %d turn(s) in %s",
                getattr(message, "id", "?"),
                self._reply_queue.depth(channel_id),
                channel_id,
            )
        return outcome

    def _inflight_reply_user(self, channel_id: Any) -> str:
        """User id of the turn currently being answered in this channel."""
        cid = str(channel_id or "")
        active = (getattr(self, "_active_requests", None) or {}).get(cid)
        if active is not None and not active.done():
            uid = (getattr(self, "_active_request_user", None) or {}).get(cid)
            if uid:
                return str(uid)
        queue = getattr(self, "_reply_queue", None)
        state = (getattr(queue, "_channels", None) or {}).get(cid)
        running = getattr(state, "running", None)
        entry = getattr(state, "running_entry", None)
        if entry is None or running is None or running.done():
            return ""
        author = getattr(getattr(entry.message, "author", None), "id", None)
        return "" if author is None else str(author)

    def _inflight_reply_message(self, channel_id: Any):
        """Message of the turn currently being answered in this channel."""
        cid = str(channel_id or "")
        active = (getattr(self, "_active_requests", None) or {}).get(cid)
        if active is not None and not active.done():
            message = (getattr(self, "_active_request_messages", None) or {}).get(cid)
            if message is not None:
                return message
        queue = getattr(self, "_reply_queue", None)
        state = (getattr(queue, "_channels", None) or {}).get(cid)
        running = getattr(state, "running", None)
        entry = getattr(state, "running_entry", None)
        if entry is None or running is None or running.done():
            return None
        return entry.message

    def _inflight_uninterruptible(self, channel_id: Any, user_id: Any) -> bool:
        """True when this user's in-flight turn came from /maxwell.

        Slash-command runs answer a deferred interaction; cancelling one
        leaves Discord's "thinking..." placeholder unresolved.
        """
        uid = str(user_id or "")
        message = MaxwellBot._inflight_reply_message(self, channel_id)
        if not uid or message is None or not is_user_install_message(message):
            return False
        return str(getattr(getattr(message, "author", None), "id", "") or "") == uid

    def _queued_entries(self, channel_id: Any) -> list:
        state = (getattr(getattr(self, "_reply_queue", None), "_channels", None) or {}).get(
            str(channel_id or "")
        )
        return list(getattr(state, "queue", None) or [])

    def _should_interrupt_inflight(self, message) -> bool:
        """Stop a generation only when the same user addresses Maxwell again.

        A later message that does not mention, ping, or reply to Maxwell
        leaves the in-flight turn running.
        """
        addresses = getattr(self, "_message_addresses_self", None)
        if not callable(addresses) or not addresses(message):
            return False
        author = getattr(message, "author", None)
        if author is None or getattr(author, "bot", False):
            return False
        channel = getattr(message, "channel", None)
        cid = str(getattr(channel, "id", "") or "")
        if not cid:
            return False
        uid = str(getattr(author, "id", "") or "")
        if MaxwellBot._inflight_uninterruptible(self, cid, uid):
            # A /maxwell turn owns a deferred interaction that only it can
            # resolve. The new message waits its turn; it may still replace
            # this user's older queued normal messages, never the slash run.
            return any(
                str(getattr(getattr(entry.message, "author", None), "id", "") or "") == uid
                and not is_user_install_message(entry.message)
                for entry in MaxwellBot._queued_entries(self, cid)
            )
        active_task = (getattr(self, "_active_requests", None) or {}).get(cid)
        active_user = (getattr(self, "_active_request_user", None) or {}).get(cid)
        if active_task is not None and not active_task.done() and active_user:
            if str(active_user) == str(getattr(author, "id", "") or ""):
                active_message = (getattr(self, "_active_request_messages", None) or {}).get(cid)
                if active_message is not None and str(getattr(active_message, "id", "") or "") == str(
                    getattr(message, "id", "") or ""
                ):
                    return False
                return True
            # A different user's turn may be running while this user's
            # replacement waits in the queue. Inspect queued entries below;
            # never interrupt the other user's active turn.
        inflight = MaxwellBot._inflight_reply_user(self, cid)
        queued = None
        if not inflight or inflight != str(getattr(author, "id", "") or ""):
            state = getattr(getattr(self, "_reply_queue", None), "_channels", {}).get(cid)
            queued = getattr(state, "queue", None) if state is not None else None
            if any(
                str(
                    getattr(
                        getattr(getattr(entry, "message", None), "author", None),
                        "id",
                        "",
                    )
                    or ""
                )
                == str(getattr(author, "id", "") or "")
                for entry in (queued or [])
            ):
                return True
        if not inflight:
            return False
        if inflight != str(getattr(author, "id", "") or ""):
            return False
        active_message = (getattr(self, "_active_request_messages", None) or {}).get(cid)
        if active_message is not None and str(getattr(active_message, "id", "") or "") == str(
            getattr(message, "id", "") or ""
        ):
            return False
        return True

    def _note_same_user_latest(self, message) -> bool:
        """True when this message is the newest same-user replacement in the room."""
        cid = str(getattr(getattr(message, "channel", None), "id", "") or "")
        uid = str(getattr(getattr(message, "author", None), "id", "") or "")
        try:
            mid = int(getattr(message, "id", 0) or 0)
        except (TypeError, ValueError):
            mid = 0
        if not cid or not uid or mid <= 0:
            return True
        latest = getattr(self, "_same_user_latest", None)
        if latest is None:
            latest = self._same_user_latest = {}
        key = (cid, uid)
        if mid < int(latest.get(key, 0) or 0):
            return False
        latest[key] = mid
        return True

    def _mark_same_user_interrupt(self, message) -> None:
        """Remember an interrupt without mutating Discord's slotted Message."""
        mid = str(getattr(message, "id", "") or "")
        if not mid:
            return
        interrupted = getattr(self, "_same_user_interrupts", None)
        if interrupted is None:
            interrupted = self._same_user_interrupts = {}
        interrupted[mid] = None
        if len(interrupted) > 4096:
            for stale in list(interrupted)[:2048]:
                interrupted.pop(stale, None)

    def _is_same_user_interrupt(self, message) -> bool:
        mid = str(getattr(message, "id", "") or "")
        return bool(
            mid
            and mid in (getattr(self, "_same_user_interrupts", None) or {})
        )

    def _interrupt_same_user(self, message) -> None:
        """Cancel the in-flight reply for this user. Other users keep their place."""
        channel = getattr(message, "channel", None)
        cid = str(getattr(channel, "id", "") or "")
        uid = str(getattr(getattr(message, "author", None), "id", "") or "")
        if not cid or not uid:
            return
        active_user = MaxwellBot._inflight_reply_user(self, cid)
        active_message = (getattr(self, "_active_request_messages", None) or {}).get(cid)
        if MaxwellBot._inflight_uninterruptible(self, cid, uid):
            # Never supersede or cancel a /maxwell run; only older queued
            # normal messages from this user are replaced below.
            active_user = ""
        if active_user == uid:
            if active_message is not None and str(getattr(active_message, "id", "") or "") != str(
                getattr(message, "id", "") or ""
            ):
                self._record_request_outcome(active_message, "superseded", "same_user_interrupt")
        queue = getattr(self, "_reply_queue", None)
        if queue is not None and hasattr(queue, "drop_author"):
            for entry in queue.drop_author(cid, uid, keep=is_user_install_message):
                self._record_request_outcome(entry.message, "superseded", "same_user_interrupt")
            if active_user == uid:
                queue.cancel_channel(cid, clear_queue=False)
        active = (getattr(self, "_active_requests", None) or {}).get(cid)
        if active_user == uid and active is not None and not active.done():
            cancel_once(active)
        logger.info(
            "Same-user interrupt cid=%s user=%s latest=%s",
            cid,
            uid,
            getattr(message, "id", ""),
        )

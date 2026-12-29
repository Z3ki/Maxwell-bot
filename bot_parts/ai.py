"""AI provider selection, night-fallback, generation and AI-slot limiting.

Split out of bot.py; methods keep their original bodies.
"""

from bot_parts.common import (
    DEFAULT_CONTROL,
    _current_inbound,
    _safe_int,
    asyncio,
    contextlib,
    datetime,
    enforced_message_limit,
    enforced_window_seconds,
    fill_identity,
    identity_values,
    logger,
    os,
    parse_birthday,
    parse_bool,
    re,
    time,
    timezone,
    typing_resume,
)



class AIMixin:

    def _is_in_night_fallback_window(self) -> bool:
        """Return whether local time is inside the nightly fallback window."""
        try:
            control = getattr(self, "_control", None) or {}
            if not parse_bool(control.get("enable_night_fallback"), True):
                return False
            start = max(
                0, min(23, _safe_int(control.get("night_fallback_start_hour"), 22))
            )
            end = max(0, min(23, _safe_int(control.get("night_fallback_end_hour"), 9)))
            hour = time.localtime().tm_hour
            if start == end:
                return False
            if start < end:
                return start <= hour < end
            return hour >= start or hour < end
        except Exception:
            return False

    def _night_fallback_active(self) -> bool:
        """Return whether the configured fallback should serve this request."""
        if not self._is_in_night_fallback_window():
            return False
        config = getattr(self, "config", None)
        return bool(
            str(getattr(config, "AI_FALLBACK_BASE_URL", "") or "").strip()
            and str(getattr(config, "AI_FALLBACK_MODEL", "") or "").strip()
        )

    def _night_fallback_kwargs(self, provider=None) -> dict[str, bool]:
        """Return provider kwargs for the main provider's night routing."""
        main_provider = getattr(self, "ai_provider", None)
        if provider is not None and provider is not main_provider:
            return {}
        return {"prefer_fallback": True} if self._night_fallback_active() else {}

    async def _generate_response(self, messages: list[dict], **kwargs):
        """Generate through the main provider, preferring fallback at night."""
        provider = kwargs.pop("provider", None)
        quota_user_id = kwargs.pop("quota_user_id", None)
        charge_message = bool(kwargs.pop("charge_message", False))
        selected_provider = provider or self.ai_provider
        from maxwell.provider_limits import request_timeout_seconds
        kwargs.setdefault("timeout", request_timeout_seconds(self, selected_provider))
        if provider is None:
            for key, value in self._night_fallback_kwargs().items():
                kwargs.setdefault(key, value)
        else:
            # User-supplied provider calls are isolated and never inherit
            # Maxwell's fallback endpoints or routing preferences.
            kwargs.pop("prefer_fallback", None)
        message = _current_inbound.get()
        if message is not None:
            kwargs.setdefault("request_id", str(getattr(message, "id", "") or ""))
        author = getattr(message, "author", None)
        if quota_user_id is None and author is not None and not getattr(author, "bot", False):
            quota_user_id = getattr(author, "id", None)
        if (
            charge_message
            and quota_user_id is not None
            and self._control.get("message_quota_enabled", False)
        ):
            quotas = getattr(self, "_message_quota", None)
            if quotas is not None:
                guild = getattr(message, "guild", None)
                await asyncio.to_thread(quotas.charge,
                    str(quota_user_id),
                    enforced_message_limit(self._control),
                    enforced_window_seconds(self._control),
                    guild_id=str(getattr(guild, "id", "") or ""),
                )
        if provider is None and not kwargs.get("model"):
            premium_model = str(
                getattr(getattr(self, "config", None), "AI_PREMIUM_MODEL", "") or ""
            ).strip()
            if premium_model:
                from maxwell.premium_access import current_plan, load_plan
                uid = str(quota_user_id or "")
                snapshot = current_plan.get()
                premium = snapshot == (uid, "premium") if snapshot and snapshot[0] == uid else await load_plan(self, uid) == "premium"
                if premium or self._wants_premium_model(uid, message):
                    kwargs["model"] = premium_model
        # This step is working again: any typing that a previous send
        # suspended in this channel comes back only now, so the indicator
        # never trails the last delivered message.
        from plugins.maxwell_extras.task_job_store import active_job
        if active_job.get() is None:
            await typing_resume(self, getattr(message, "channel", None))
        from maxwell.diagnostics_safety import log_context
        from maxwell_core.providers.routing import provider_attempt_observer
        from maxwell.usage.metrics import record_event

        hint = shadow = None
        if charge_message and provider is None and active_job.get() is None and kwargs.get("tools"):
            mode = os.getenv("MAXWELL_TOOL_HINTS_MODE")
            if mode in ("rules", "shadow", "on"):
                from bot_parts.tool_hints import first_round_hint
                if mode == "shadow":
                    shadow = asyncio.create_task(first_round_hint(self, message, kwargs, mode))
                else:
                    hint = await first_round_hint(self, message, kwargs, mode)
                    if hint and hint.schema:
                        # First generation only. The catalog and loaded set are unchanged.
                        kwargs["tools"] = [*kwargs["tools"], hint.schema]

        started = time.monotonic()
        attempts = 0

        def record_attempt(provider_name, model, result, error, duration_ms):
            nonlocal attempts
            attempts += 1
            counts = (log_context.get() or {}).get("turn_counts")
            if counts is not None:
                counts["model_calls"] += 1
            error_type = type(error).__name__ if error is not None else None
            fields = {
                "trigger": (log_context.get() or {}).get("trigger"),
                "user_id": str(getattr(author, "id", "") or ""),
                "guild_id": str(getattr(getattr(message, "guild", None), "id", "") or ""),
                "channel_id": str(getattr(getattr(message, "channel", None), "id", "") or ""),
                "duration_ms": duration_ms,
                "success": error is None,
                "outcome": "success" if error is None else "error",
                "error_type": error_type,
            }
            if getattr(getattr(selected_provider, "policy", None), "sensitive_credentials", False):
                fields.update(model="byok", provider="byok", route="byok")
            else:
                from urllib.parse import urlsplit

                if model is None:
                    model = kwargs.get("model") or getattr(selected_provider, "model", None)
                config = getattr(self, "config", None)
                configured_models = {
                    getattr(config, key, None)
                    for key in (
                        "AI_MODEL", "AI_FALLBACK_MODEL", "AI_VISION_MODEL",
                        "AI_PREMIUM_MODEL", "AI_WORKER_MODEL", "AI_WORKER_FALLBACK_MODEL",
                    )
                }
                fields["model"] = model if isinstance(model, str) and model and model in configured_models else "other"
                routes = ("primary", "fallback", "vision", "worker")
                selected_name = getattr(selected_provider, "name", None)
                route = provider_name if provider_name in routes else selected_name
                # A standalone worker client's internal endpoint may be named primary.
                if selected_name == "worker" and route == "primary":
                    route = "worker"
                if route in routes:
                    fields["route"] = route
                    endpoint = selected_provider
                    if hasattr(selected_provider, "primary"):
                        endpoint = next(
                            (candidate for candidate in selected_provider.providers
                             if candidate.name == route), None
                        )
                    elif provider_name in ("fallback", "vision"):
                        endpoint = next(
                            (candidate for candidate in getattr(selected_provider, "_endpoints", ())
                             if candidate.name == provider_name), endpoint
                        )
                    base_url = getattr(endpoint, "base_url", "") or ""
                    try:
                        host = urlsplit(base_url).hostname
                    except ValueError:
                        host = None
                    fields["provider"] = host.lower() if host else route
            usage = getattr(result, "usage", None) or {}
            if isinstance(usage, dict):
                for source, target in (("prompt_tokens", "tokens_in"), ("completion_tokens", "tokens_out")):
                    count = usage.get(source)
                    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                        fields[target] = count
                for key in ("cached_tokens", "cache_write_tokens"):
                    count = usage.get(key)
                    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                        fields[key] = count
            data_dir = getattr(getattr(self, "config", None), "DATA_DIR", None)
            if data_dir is not None:
                with contextlib.suppress(Exception):
                    record_event(data_dir, "model", **fields)
                    if error is not None and not isinstance(error, asyncio.CancelledError):
                        record_event(data_dir, "error", error_type=error_type, outcome="model",
                                     user_id=fields["user_id"], guild_id=fields["guild_id"],
                                     trigger=fields["trigger"])
            safe_fields = {
                key: fields[key]
                for key in ("provider", "model", "tokens_in", "tokens_out")
                if key in fields
            }
            if error is not None:
                logger.warning(
                    "Model call failed",
                    extra={"safe_log": True, "error_type": error_type,
                           "duration_ms": duration_ms, **safe_fields},
                    exc_info=(type(error), error, error.__traceback__),
                )
            else:
                logger.info(
                    "Model call finished",
                    extra={"safe_log": True, "duration_ms": duration_ms,
                           "outcome": "success", **safe_fields},
                )

        observer_token = provider_attempt_observer.set(record_attempt)
        try:
            result = await selected_provider.generate_response(messages, **kwargs)
            with contextlib.suppress(Exception):
                if shadow and shadow.done() and not shadow.cancelled():
                    hint = shadow.result()
                if hint:
                    hint.observe(result)
            if not attempts:
                record_attempt(getattr(result, "provider", None), getattr(result, "model", None),
                               result, None, (time.monotonic() - started) * 1000)
            return result
        except BaseException as exc:
            if not attempts:
                record_attempt(None, None, None, exc, (time.monotonic() - started) * 1000)
            raise
        finally:
            provider_attempt_observer.reset(observer_token)
            if shadow and not shadow.done():
                # Never hold a direct response for a shadow prediction.
                shadow.cancel()
                await asyncio.gather(shadow, return_exceptions=True)


    def _get_personality(self) -> str:
        """Return Maxwell's code-owned shared personality."""
        base = str(DEFAULT_CONTROL["base_personality"])
        cfg = getattr(self, "config", None)
        values = getattr(self, "_identity", None)
        if not values:
            values = identity_values(cfg)
        if os.getenv("BOT_BIRTHDAY", "").strip():
            birthday = parse_birthday(getattr(cfg, "BOT_BIRTHDAY", None) if cfg else None)
            self._BIRTHDAY = birthday
            age_days = (datetime.now(timezone.utc) - birthday).days
            born = values.get("birthday_long") or (
                f"{birthday.strftime('%B')} {birthday.day}, {birthday.year}"
            )
            age_line = (
                f"\nYou are currently {age_days} days old. You were born on {born}."
            )
            if "You are currently" not in base:
                base += age_line
            else:
                base = re.sub(r"\nYou are currently \d+ days old\..*", age_line, base)
        prompts = getattr(self, "prompts", None)
        if prompts is not None:
            from maxwell_core.prompts.component import PromptRequest

            # Only code-owned core components may extend the shared persona.
            # Plugin instructions belong to their task/tool prompt, never here.
            base = prompts.personality_text(
                PromptRequest(scope="discord"),
                enabled_plugins=("core",),
                base=base,
            )
        from maxwell.privacy import policy_urls
        urls = policy_urls(cfg)
        policy_links = "\n".join(f"{name.title()}: {url}" for name, url in urls.items()) if urls else (
            "This operator has not configured policy URLs. Ask the operator for them; never substitute another deployment's policies."
        )
        # The style-freedom addendum is appended at this final boundary. The
        # plugin-era refactor (ed46283) dropped the old install_style_freedom()
        # call without moving it into the host; append_style_freedom is
        # idempotent, so a wrapped instance still carries it exactly once.
        from plugins.maxwell_extras.style_freedom import append_style_freedom

        return append_style_freedom(fill_identity(base, values) + (
            "\n\n## This deployment's policies\n"
            + policy_links
            + "\nProvide these links when someone asks about terms or privacy. "
            "Do not proactively announce policies or send first-use legal DMs. "
            "Refer to the current pages for policy details; do not invent their contents "
            "or claim a user has received or accepted a notice."
        ))

    async def _personal_provider(self, message):
        """Saved personal model for this sender, including normal chat.

        App commands and mentions share this path. Someone without a saved key
        stays on Maxwell's default model. A saved key that cannot be read fails
        the turn instead of quietly spending the operator's provider.
        """
        author = getattr(message, "author", None)
        if getattr(author, "bot", False):
            return None
        vault = getattr(self, "_byok_vault", None)
        author_id = str(getattr(author, "id", "") or "")
        if vault is None or not author_id.isdigit():
            return None
        try:
            has_credential = await asyncio.to_thread(vault.has_credential, author_id)
            if not has_credential:
                return None
            credential = await asyncio.to_thread(vault.get, author_id)
            if not credential:
                raise RuntimeError("saved personal provider is unavailable")
            from plugins.maxwell_extras.byok import make_request_provider

            return make_request_provider(self, credential)
        except Exception as exc:
            logger.warning(
                "Personal provider setup failed for requester %s (%s)",
                author_id,
                type(exc).__name__,
            )
            raise RuntimeError(
                "saved personal provider configuration is unavailable"
            ) from None

    async def _acquire_ai_slot(
        self, timeout: float, *, priority: str = "background", key: str = ""
    ):
        """Track an active inference call; all calls start without admission waits.

        Keep the call signature shared with optional conversational autonomy.
        The provider and live-turn deadlines still bound execution time.
        """
        task = asyncio.current_task()
        if task is not None:
            self._ai_call_kind[task] = priority

    async def _release_ai_slot(self):
        task = asyncio.current_task()
        if task is not None:
            self._ai_call_kind.pop(task, None)

    def ai_slot_stats(self) -> dict:
        """Active inference calls; zero capacity denotes unlimited admission."""
        return {
            "capacity": 0,
            "active": len(self._ai_call_kind),
            "waiting": 0,
            "waiting_by_priority": {},
            "known_keys": 0,
        }

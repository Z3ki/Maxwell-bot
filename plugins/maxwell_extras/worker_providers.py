"""Independent, request-scoped worker connections. Never route around a saved key."""

from __future__ import annotations

import asyncio

from maxwell.provider_limits import WORKER_TIMEOUT_MAX_SECONDS, worker_timeout_seconds
from .byok import make_request_provider


async def select_worker_provider(bot, user_id, inherited=None):
    """Return (client, owned): dedicated BYOK, chat BYOK, operator, then chat.

    A corrupt/disabled saved credential raises instead of silently spending a
    different account's credit or sending its task to another destination.
    """
    for attribute in ("_worker_byok_vault", "_byok_vault"):
        if attribute == "_byok_vault" and inherited is not None:
            return inherited, False
        vault = getattr(bot, attribute, None)
        if vault is not None and await asyncio.to_thread(vault.has_credential, user_id):
            credential = await asyncio.to_thread(vault.get, user_id)
            if credential:
                return make_request_provider(bot, credential), True
    config = getattr(bot, "config", None)
    model = getattr(config, "AI_WORKER_MODEL", "").strip()
    endpoint = getattr(config, "AI_WORKER_BASE_URL", "").strip()
    # No dedicated worker model (even with a stray worker URL): use the main
    # model, URL and key rather than refusing to start workers.
    if not model:
        return getattr(bot, "ai_provider", None), False
    # A new endpoint must never receive the primary provider's secret implicitly.
    key = getattr(config, "AI_WORKER_API_KEY", None)
    if key is None:
        key = "" if endpoint else getattr(config, "AI_API_KEY", "")
    from maxwell_core.providers.http import normalize_base_url

    worker_url = endpoint or getattr(config, "AI_BASE_URL", "")
    fallback = {}
    fallback_model = (getattr(config, "AI_WORKER_FALLBACK_MODEL", "") or "").strip()
    if fallback_model:
        fallback_url = (
            getattr(config, "AI_WORKER_FALLBACK_BASE_URL", "") or worker_url
        ).strip()
        fallback_key = getattr(config, "AI_WORKER_FALLBACK_API_KEY", None)
        if fallback_key is None:
            if normalize_base_url(fallback_url) != normalize_base_url(worker_url):
                raise ValueError(
                    "AI_WORKER_FALLBACK_API_KEY must be set for a different fallback endpoint"
                )
            fallback_key = key
        if (normalize_base_url(fallback_url), fallback_model) != (
            normalize_base_url(worker_url), model
        ):
            fallback = {
                "fallback_base_url": fallback_url,
                "fallback_model": fallback_model,
                "fallback_api_key": fallback_key,
                "fallback_disable_reasoning": True,
            }
        # An identical fallback is pointless (e.g. after the worker and main
        # models were pointed at the same route): ignore it and let the main
        # model routes below serve as the fallback instead of refusing workers.
    for prefix in ("AI_FALLBACK", "AI"):
        if fallback:
            break
        url = (getattr(config, f"{prefix}_BASE_URL", "") or "").strip()
        alternate_model = (getattr(config, f"{prefix}_MODEL", "") or "").strip()
        alternate_key = (getattr(config, f"{prefix}_API_KEY", "") or "").strip()
        if not (url and alternate_model and alternate_key):
            continue
        if prefix == "AI" and normalize_base_url(url) == normalize_base_url(worker_url):
            continue
        if (normalize_base_url(url), alternate_model) == (
            normalize_base_url(worker_url), model
        ):
            continue
        fallback = {
            "fallback_base_url": url,
            "fallback_model": alternate_model,
            "fallback_api_key": alternate_key,
            "fallback_disable_reasoning": getattr(
                config, f"{prefix}_DISABLE_REASONING", True
            ),
            "fallback_reasoning_effort": getattr(
                config, f"{prefix}_REASONING_EFFORT", ""
            ),
        }
        break

    from maxwell_core.providers.models import ProviderPolicy

    output = getattr(config, "AI_WORKER_MAX_OUTPUT_TOKENS", 8192)
    provider = bot._make_chat_provider(
        name="worker",
        base_url=worker_url,
        api_key=key,
        model=model,
        api_format=getattr(config, "AI_WORKER_API_FORMAT", "auto"),
        fallback_api_format=getattr(config, "AI_WORKER_FALLBACK_API_FORMAT", "auto"),
        max_tokens=output,
        context_window=getattr(config, "AI_WORKER_CONTEXT_WINDOW", 0) or None,
        disable_reasoning=getattr(config, "AI_WORKER_DISABLE_REASONING", True),
        reasoning_effort=getattr(config, "AI_WORKER_REASONING_EFFORT", ""),
        retry_attempts=3,
        empty_response_retries=0,
        policy=ProviderPolicy(
            allow_provider_fallback=bool(fallback),
            max_request_seconds=getattr(
                config, "AI_WORKER_REQUEST_TIMEOUT_SECONDS", 600
            ),
            max_output_tokens=output,
        ),
        **fallback,
    )
    # Informational ceiling for this route. The job deadline itself comes from
    # provider_limits.worker_job_timeout_seconds (default or model-requested).
    provider.turn_timeout_seconds = max(
        worker_timeout_seconds(bot), WORKER_TIMEOUT_MAX_SECONDS
    )
    provider.available = True
    return provider, True

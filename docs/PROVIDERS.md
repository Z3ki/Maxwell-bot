# AI providers and migration

Maxwell's Discord processing uses `ChatProvider` and request-local
`ProviderResult` objects. `OpenAICompatibleProvider` implements the
`/v1/chat/completions` protocol, including streaming, tools, media, reasoning
options, usage, model overrides, cancellation and bounded recovery. Configure a compatible endpoint explicitly; there are no hosted-service presets.

## Configuration

Both templates and installers prefer `AI_*`. Existing `.env` files work without
editing. `AI_BASE_URL` takes precedence over the older `AI_API_URL` and then
`OLLAMA_BASE_URL` (the first non-empty endpoint wins). `AI_MODEL` similarly
uses the first non-empty model. For most credentials, optional routes and
generation controls, a present `AI_*` value wins even when blank. The primary
key is an exception: a blank `AI_API_KEY` clears `OLLAMA_API_KEY` but still
falls back to a nonblank `OPENAI_COMPAT_API_KEY`. Blank optional routes disable
them. Invalid numeric values retain the existing default/clamping behavior.

| Preferred name | Deprecated input |
| --- | --- |
| `AI_BASE_URL` | `AI_API_URL`, `OLLAMA_BASE_URL` |
| `AI_API_KEY` | `OLLAMA_API_KEY`, then `OPENAI_COMPAT_API_KEY` |
| `AI_MODEL` | `OLLAMA_MODEL` |
| `AI_MAX_OUTPUT_TOKENS` | `OLLAMA_MAX_TOKENS` |
| `AI_DISABLE_REASONING` | `OLLAMA_DISABLE_REASONING` |
| `AI_REASONING_EFFORT` | `OLLAMA_REASONING_EFFORT` |
| `AI_RETRY_ATTEMPTS` | `OLLAMA_RETRY_ATTEMPTS` |
| `AI_EMPTY_RESPONSE_RETRIES` | `OLLAMA_EMPTY_RESPONSE_RETRIES` |
| `AI_ENDPOINT_COOLDOWN_SECONDS` | `OLLAMA_ENDPOINT_COOLDOWN_SECONDS` |
| `AI_FALLBACK_*` | Matching `OLLAMA_FALLBACK_*` |
| `AI_VISION_*` | Matching `OLLAMA_VISION_*` |
| `AI_OPENCODE_SESSION` | `OLLAMA_OPENCODE_SESSION`; `OPENCODE_SESSION` still supported |

Fallback suffixes are `BASE_URL`, `MODEL`, `API_KEY`, `DISABLE_REASONING`, and
`REASONING_EFFORT`. Vision suffixes are `BASE_URL`, `MODEL`, `API_KEY`, and
`DISABLE_REASONING`. Blank vision base/key inherit the primary configuration.

Optional migration:

```bash
python3 scripts/migrate_ai_env.py .env
```

The migration keeps deprecated interpolation aliases for older tooling and is
idempotent. Edit the new names afterwards. Deprecated `Config.OLLAMA_*`
attributes remain snapshots for external Python integrations; internal Maxwell
code reads `Config.AI_*`. `OllamaProvider = OpenAICompatibleProvider` remains a
deprecated import alias. No removal date is imposed on existing deployments.

## OpenRouter provider routing

OpenRouter serves one model from many upstream providers at different prices.
Requests to `openrouter.ai` endpoints carry `"provider": {"sort": "price"}`,
which makes OpenRouter prefer the cheapest endpoint for the model while it
still drops endpoints that are unreliable or rate limited. Set
`AI_OPENROUTER_PROVIDER_SORT=throughput` or `latency` to sort by speed instead;
blank or `off` restores OpenRouter's default balanced routing. Other
OpenAI-compatible hosts never receive the field.

## Prompt caching diagnostics

The leading system instructions and history precede volatile turn context.
Guild emojis/stickers and current reaction snapshots live in that later block;
short messages use the configured history window instead of a smaller cap.
Ordinary history eviction removes message chunks, and tool catalogs/schemas are
sorted independently of registration order. Explicit personal-app history
limits remain exact. Edits, deletions and changes in authorized tools still
change the prompt; correctness and permissions take precedence over cache reuse.
Large per-turn context can also reduce history to fit the model budget.

Native chat requests send a stable, sorted core of schemas and a lightweight
catalog of other tools allowed for the request. `load_tools` adds requested
schemas for the rest of that turn; a new turn starts with the core again.
Catalog and dispatch use the same access gates. Workers keep their own full
schemas, and the custom JSON protocol remains available.

`/debug` and the debug tool show provider-reported cached input tokens and their
share of input, plus cache writes when supplied. Request-local `usage` and
`timing` retain `cached_tokens` and `cache_write_tokens`. Compatible nested
`prompt_tokens_details` / `input_tokens_details` and DeepSeek's
`prompt_cache_hit_tokens` are accepted. Missing or inconsistent cache metrics
remain unknown; a reported zero is a measured miss. Cache counts are subsets
of input and are not added again to total usage.
`scripts/stats.py` reports cache reads, writes, and hit ratios overall and by
model, provider, and route (also available with `--json`). A hit ratio is the
sum of reported cache reads divided by input tokens from the same calls with
both values available, not all calls. Missing cache values remain unknown;
sample counts in JSON distinguish unreported values from measured zeros.

Stable prefixes improve reuse opportunities but do not guarantee cache hits.
Provider/model support, routing, retention and any required cache breakpoints
still apply. This Chat Completions client does not inject vendor-specific
cache settings or implement the Responses API. See the official
[OpenAI caching guide](https://developers.openai.com/api/docs/guides/prompt-caching)
and [DeepSeek caching guide](https://api-docs.deepseek.com/guides/kv_cache).

## Architecture and extension points

`maxwell_core/providers/models.py` defines immutable `ProviderConfig`,
`GenerationDefaults`, `ProviderCapabilities`, `ProviderPolicy` and authentication
contracts. Credentials are excluded from configuration representations.
The abstract `ChatProvider` has no API-key requirement or OpenAI wire-format
requirement. The factory maps protocol kind `openai_compat` and the generic
`custom` alias explicitly
to the compatible implementation. Unknown kinds fail with a configuration error.

`ProviderRouter` owns independent primary, fallback and vision clients. Clients
own their sessions, credential sources and learned model constraints. The router
preserves primary retries before fallback, fast/night fallback preferences,
rate-limit cooldowns, media routing and final text-only degradation, and bounded
non-streaming recovery for empty responses. Retry options belong to each request
so concurrent requests never change a client's generation defaults. Model
overrides apply to the primary slot; alternate providers use their own models.
Personal BYOK clients bypass the funded router entirely.

After an independently configured operator worker route is selected, a dedicated
`AI_WORKER_FALLBACK_MODEL` takes precedence as the provider-failure fallback.
Its optional `AI_WORKER_FALLBACK_BASE_URL` inherits the worker endpoint when
omitted. An omitted `AI_WORKER_FALLBACK_API_KEY` inherits the worker key only
if the fallback endpoint is omitted or normalizes to the worker endpoint. For a
different endpoint, provide its own key, or explicitly set it blank for a
keyless endpoint. Without a dedicated fallback, the route may use
`AI_FALLBACK_BASE_URL`, `AI_FALLBACK_MODEL`, and `AI_FALLBACK_API_KEY` when all
three are nonblank and the normalized endpoint/model pair differs from the worker.
If no eligible global fallback is configured, it may use the primary
`AI_BASE_URL`, `AI_MODEL`, and `AI_API_KEY` when all three are nonblank and
the normalized primary endpoint differs from the worker endpoint (even a
different model on the same endpoint is not eligible). Each route uses its
own reasoning settings; credentials are never inherited across endpoints.
Personal worker and personal chat providers never fall back to operator routes.
Without a separate operator worker model, workers use the existing chat provider.

The concrete HTTP client remains in `providers.py`, alongside actively used
stream parsing and model compatibility helpers. Its old multi-endpoint
constructor keywords remain a deprecated compatibility path for external
integrations; new factory/runtime code constructs independent clients instead.
Do not use those keywords in new code. They can be removed when integrations
have migrated without changing the Discord request pipeline.

`ProviderResult` remains string-compatible to preserve existing text consumers,
and carries `content`, `tool_calls`, `usage`, `assistant_message`, `model`,
`provider`, and `timing`. Metadata is copied per result. Legacy completion-message
mappings also carry request-local usage/timing outside their wire keys. Deprecated
`_last_*` snapshots are diagnostics only. Tool dispatch reads the returned
result exclusively; strings or unrecognized results cannot consume old calls.

`errors.py` defines safe authentication, invalid-request, media-unsupported,
rate-limit, quota, unavailable and empty-response failures. Provider-specific
response interpretation stays in the protocol client, while routing handles
exception types. Task cancellation propagates without retries.

Authentication is injected through an async `headers()` contract at request
time. `BearerAuthentication` handles static or personal API keys; custom
implementations can resolve a fresh access credential without changing
`ChatProvider`. No OAuth login, refresh, account storage or Responses API is
implemented. A future native/Responses provider implements `ChatProvider`,
returns `ProviderResult`, classifies failures using the shared exceptions, and
is registered through the factory or plugin service container.

## BYOK policy

BYOK construction supplies an immutable policy before session creation:
public HTTPS only, DNS results checked and pinned, private IP literals rejected,
verified TLS, redirects blocked, provider fallback forbidden, configurable 10–1800 second total
request deadline, 2 MiB response limit, and configurable 16–16384 output-token limit. Each user
request owns a separate client and encrypted API-key record. Sensitive requests
remain non-streaming so credential echoes are scrubbed before progress UI or
the final result receives content. Upstream errors and authentication failures
are sanitized. OAuth credentials must use a separate future storage subsystem.

## Retained compatibility behavior

OpenCode requires `x-opencode-session` on its compatible chat endpoint; this is
a small host-specific header adapter, not a provider kind. Older compatible
servers reject streaming usage options, tool definitions, or output limits. These workarounds remain covered by provider tests. DeepSeek
answer-in-reasoning handling stays restricted to known models to avoid exposing
other models' internal reasoning. Audio/video adaptation and empty streamed
response recovery also remain supported.

Remaining `OLLAMA_*` references are deprecated environment/import migration
paths, compatibility tests, historical release/audit notes, or genuine Ollama
service controls (`OLLAMA_ORIGINS` and the old embedding URL alias).

## Slow models, context and reasoning

Set `AI_REQUEST_TIMEOUT_SECONDS` (default 3600, range 10–14400) for each
operator-provider call and `AI_TURN_TIMEOUT_SECONDS` (0–14400) for the whole
request, including tools. Zero preserves `live_turn_timeout_seconds` (900 by default).
For example, use 600 and 1800 for a slow website-building model. When a fallback
route is configured, `AI_PRIMARY_FIRST_BYTE_TIMEOUT_SECONDS` (default 45, 0
disables) bounds how long a streamed primary call may wait for its first response
bytes before the turn moves to the fallback; an answer that has started streaming
is never cut, and the primary is cooled down like any other unavailable route. A shorter
whole-task deadline still cancels the call. `AI_CONTEXT_WINDOW` sets the model's
context size in tokens (0 retains the normal prompt budget); output tokens and
context size are separate. Prompt budgeting is a conservative character estimate,
not a provider tokenizer guarantee. Fallback routes inherit this context setting;
configure a limit that fits every enabled route.

`AI_DISABLE_REASONING=false` and `AI_REASONING_EFFORT=minimal|low|medium|high|xhigh|max`
configure operator models; fallback has `AI_FALLBACK_DISABLE_REASONING` and
`AI_FALLBACK_REASONING_EFFORT`. Personal connections expose reasoning, effort,
context and both deadlines in `/config → My AI provider → Advanced → Reply limits`
and the dashboard. Unsupported levels remain provider errors; no model is
chosen merely to satisfy a level. No hidden reasoning text is displayed or saved.

See [PREMIUM_TASKS.md](PREMIUM_TASKS.md) for bounded task workers and manual grants.


## Independent subagent provider

Set `AI_WORKER_MODEL` to enable a separate operator-funded worker route. Model-only
configuration reuses `AI_BASE_URL` and, if `AI_WORKER_API_KEY` is unset, its
key. When `AI_WORKER_BASE_URL` is explicit, `AI_WORKER_API_KEY` must be supplied
separately if that endpoint requires one; an omitted key never copies the chat
key to that destination. An explicitly blank
key allows a keyless operator-controlled endpoint. Local HTTP endpoints are allowed
only for operator configuration; user BYOK keeps its public HTTPS restrictions.
A base URL without a model refuses worker execution, leaving ordinary chat usable.

`AI_WORKER_API_FORMAT` selects `auto` (default), `openai`, or `anthropic`.
`auto` detects the `api.anthropic.com` host and otherwise uses OpenAI-compatible
Chat Completions. Set `anthropic` explicitly for an Anthropic-compatible proxy.
The worker fallback has an independent `AI_WORKER_FALLBACK_API_FORMAT` with the
same values and default; this lets an Anthropic worker use an OpenAI-compatible
fallback without sending one provider's credentials to the other.
For Anthropic's API use `https://api.anthropic.com/v1` as the worker base URL;
the client sends requests to `/messages`, streaming by default and using JSON
when non-streaming is requested or during recovery. Configured reasoning effort
is sent as `output_config.effort`; unsupported values remain provider errors.
Disabling reasoning is not currently supported by the Anthropic transport.

Worker defaults: output 8192 tokens (16–131072), unspecified context (0), reasoning
off, blank effort, request timeout 600 seconds (10–14400). Configure independently:
`AI_WORKER_MAX_OUTPUT_TOKENS`, `AI_WORKER_CONTEXT_WINDOW` (0–2000000),
`AI_WORKER_DISABLE_REASONING`, `AI_WORKER_REASONING_EFFORT`,
`AI_WORKER_REQUEST_TIMEOUT_SECONDS`, and `AI_WORKER_TURN_TIMEOUT_SECONDS` (0–14400).
A zero worker turn value uses `task_workers_timeout_seconds` (default 7200, two hours) from
`bot_control.json`; a nonzero env value overrides that operator default. The model may
request up to 14400 seconds (four hours) per job with `delegate_task` `timeout_minutes`.
A personal connection's whole-task (chat turn) deadline does not shorten a subagent job;
its per-request timeout still applies to each model call. Detached jobs own their deadline;
chat retains its normal deadline and can continue while a job runs. Cancellation
and step, context and tool-call limits remain effective.

Initial selection prefers a dedicated user worker connection, then the user's
chat BYOK (including an inherited chat client), then the configured operator
worker route, then the primary provider. This selection order is distinct from
the operator worker's provider-failure fallback described above. Dedicated
worker BYOK has its own model, endpoint, modalities, reasoning/effort,
output/context and request/turn limits in `/config → More options → Subagent AI
provider` and the dashboard. No extra consent/model calls are used for routing.
Corrupt or disabled saved credentials raise instead of falling through to
another account, and failed selected keys never fall back to an operator
account. A new client is closed after its children stop;
a detached job opens its own personal client rather than borrowing the chat
turn's client, so a finished chat cannot close a running worker connection.
Personal routes use the existing OpenAI-compatible Chat Completions protocol;
effort support depends on the provider/model. No claims about provider retention
or training follow from choosing a model or disabling local history.

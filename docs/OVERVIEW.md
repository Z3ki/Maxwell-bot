# Maxwell architecture overview

Maxwell is an official Discord bot powered by an OpenAI-compatible chat API. It accepts Discord text plus images, audio, video, files, embeds, replies, and app-command/context-menu requests, then runs a tool-capable model loop with scoped recent history and owner/admin controls.

Maxwell expects an official bot token from the Discord Developer Portal. Enable the privileged gateway intents **Message Content**, **Server Members**, and **Presence**.

Optional music playback can join Discord voice channels through Lavalink; see [MUSIC.md](MUSIC.md). The `tts` tool generates Discord voice messages via Mistral when configured. Audio attachments are model input; voice-state lookup and moderation of other members are separate server-management features.

## High-level flow

```text
Discord bot / app commands
        │
        ▼
     bot.py (transport + turn loop)
        │
        ▼
 maxwell_core (plugins, tools, prompts, hooks)
        │
        ├── plugins/<feature>/     tools, hooks, prompt slices
        ├── providers.py           OpenAI-compatible adapter
        ├── maxwell/              application services and storage
        └── api/                   authenticated operator and generated-site APIs
```

## Main modules

| Path | Current role |
|---|---|
| `bot.py` | Discord client, message ingestion, multimodal handling, tool-call loop, command handling, delivery/reliability integration. |
| `bot_parts/` | Discord bot mixins and shared turn state. |
| `maxwell/` | Runtime services shared by the bot, API and plugins. The `discord/`, `sites/`, `usage/` and `web/` subpackages group each feature with its dependencies. |
| `maxwell_core/` | Plugin host, tool registry, prompt manager, hook bus, service container. |
| `plugins/` | Feature packages (Discord tools, web, sites, chess, extras, …). |
| `plugin_manager.py` | Compatibility façade over `maxwell_core`. |
| `config.py` | Loads `.env`, validates core settings, resolves optional feature flags. |
| `providers.py` | OpenAI-compatible chat/streaming provider client, endpoint normalization, retries/fallbacks. |
| `bot_tools.py`, `tooling/reasoning.py`, `tooling/schemas.py`, `tools.py` | Compatibility re-exports, reasoning traces, and schema helpers. Implementations live in `plugins/*/impl.py`. |
| `maxwell/conversation_memory.py` | Scoped recent conversation history, queried directly from SQLite without vectors or embedding requests. |
| `maxwell/sites/knowledge_graph.py` | SQLite site/code graph, refreshed when generated sites are created, edited, or deleted (`knowledge_graph_enabled`). No vectors or embedding calls. |
| `maxwell_core/context_budget.py` | Prompt/context budget helpers. |
| `message_pipeline.py` | Message-processing pipeline helpers. |
| `maxwell/discord/user_install.py` | Discord user-install/app-command and context-menu support. |
| `plugins/maxwell_extras/` | Owner control panel, app-command progress, rich `/maxwell` output. |
| `api/api_server.py`, `api/state.py`, `api/storage.py` | Authenticated operator API, generated-site APIs, sanitized controls, persisted admin state. |
| `plugins/user_storage/`, `api/user_content.py` | Premium per-user storage (mounted at `/storage` in the shell sandbox) and the public `/u/<handle>/` folder served from it. |
| `plugins/schedules/` | Premium scheduled prompts (`schedule` tool, repeating cron or one-time `at`) and the runner that wakes Maxwell for them. |
| `plugins/web_dashboard/`, `api/dashboard*.py`, `web/dashboard/` | `/dashboard` sign-in links and the user settings dashboard (preferences, AI connection, files, schedules, servers). |
| `web/` | Static public landing page, guide, contact, terms, privacy, dashboard, and assets; no operator admin frontend. |
| `maxwell/sites/server.py`, `maxwell/sites/backend.py` | Generated-site serving/backend runtime integration. |
| `maxwell/sites/validate.py` | Static checks for generated pages and apps (syntax, missing files, empty entrypoints, unwired controls) and the on-demand `site_guide` playbook. |
| `docker/` | Bot image (`maxwell.Dockerfile`), shell sandbox, and site-runtime images. |
| `docker-compose.yml` | Linux Compose file (host network). `docker-compose.bridge.yml` is the Docker Desktop variant. |
| `maxwell/discord/threads.py` | Discord thread create/control tools and the brief injected into thread turns. |
| `doctor.py` | Installation/configuration report; `--probe` calls the configured endpoints. |
| `requirements.txt` | Core Python packages required to start Maxwell. |
| `requirements-optional.txt` | Optional dependency manifest; the keyless `ddgs` search fallback is in `requirements.txt`. |

Historical host/PM2 files may remain for compatibility/migration, but Docker is the supported deployment model.

## Tool calling

`native_tool_calls` is enabled by default in current runtime controls. When the provider supports OpenAI-style tool calls, Maxwell uses the provider's structured `tool_calls`. A compatibility path remains for models/endpoints that do not produce native calls correctly.

Plugins register tools through `maxwell_core`. Schemas are normalized in `tooling/schemas.py`, and the host dispatches calls through the live registry. Multi-step work runs within the active user request. Premium accounts can also hand work to detached workers with `delegate_task` (`plugins/maxwell_extras/task_jobs.py`); files a worker reports are copied to `/storage/jobs/<id>/` so they outlive the sandbox's idle reset. Plugin timers handle ordinary maintenance such as reminder delivery and Premium schedules.

Tools marked destructive, including `shell`, are blocked when the current turn has been tainted by fetched/web content unless the operator disables the taint gate. A new user turn starts clean; there is no manual confirmation command to override a tainted destructive action. Shell additionally requires the configured per-tenant sandbox.

## Memory

The live `memory` service is `ConversationMemoryManager`. It reads transcript rows authorized for the current guild/channel or DM and applies the existing prompt budget. In addition to recent history, scoped keyword search may recall older matching transcript rows. History remains on disk between restarts without a global in-memory cache, subject to privacy preferences and retention.

When a stored message is edited, the row keeps the current text and a short snippet of the earlier wording. Link previews that do not change the wording are not stored as edits, and Maxwell's own progress edits are not. A message already in the channel transcript is marked deleted when Discord deletes it; Maxwell does not fetch a message only because it was deleted. Those notes stay on the same channel row. Forum tags, the parent topic, and locked or archived state are added to a thread turn when Discord provides them.

Live vector/RAG, entity/graph and shared-context retrieval, embedding generation, and embedding recovery are retired. Legacy `ENABLE_RAG` and saved retrieval controls cannot restore these services. Stored records remain subject to privacy migration, deletion and retention; see [PRIVACY_AUDIT.md](PRIVACY_AUDIT.md). NumPy is a development dependency for archived migration fixtures only.

## Discord app surfaces

Maxwell supports the normal bot conversation path plus Discord app-command/user-install surfaces.

- `/maxwell` is the personal app-command surface when user install is enabled.
- `/config` opens a private settings menu for personal defaults and server settings to authorized server administrators. You can also ask Maxwell to change your personality, language, reply preferences, or authorized server settings. `get_configuration` reads the current options, `configure` saves or resets them, and `open_configuration` opens a requester-bound button for private configuration and AI connection forms.
- `/help` and `/usage` show the command list and the message allowance. Users can also ask Maxwell about their current usage; the `usage` tool reads their own message allowance locally and reports percentages used and remaining, plus when the oldest counted message ages out. Disabled quotas and exempt users are reported as unlimited.
- `/diagnostics` and `/maintenance` are restricted to configured Maxwell developers.
- Images, games, moderation, memory, and reminders are model-driven tools instead of separate commands.
- Message/user context-menu actions are registered through the user-install layer.

The `maxwell_extras` plugin adds the current `/maxwell` presentation behavior: textual slash-command replies use clean branded embeds. Fast responses stay in the original deferred interaction. A tool-backed or >10-second request keeps its working status visible and replies to that message when channel replies are available; otherwise Maxwell edits the status when possible or sends an interaction follow-up.

Maxwell does not run `web_search` before generation. It searches when the user asks for a lookup or the answer needs a live external fact, and it does not append source links unless a result is used. `/maxwell` supports `web=search` to ask for a lookup and `web=off` to disable web tools for that turn. Search results are untrusted evidence.

## Operator controls

Owner/admin identity comes from configured admin IDs such as `MAXWELL_OWNER_IDS` / `CREATOR_ID` and persisted admin state.

`/diagnostics` can show redacted runtime/control data. `/maintenance` can make validated persistent updates to `DATA_DIR/bot_control.json`. Both commands independently check configured Maxwell developer IDs. The operator API uses the same sanitized runtime-control model, authenticated with HTTP Basic credentials from `MAXWELL_ADMIN_USER` and `MAXWELL_ADMIN_PASSWORD`.

## Runtime controls

Defaults live in `maxwell/control_defaults.py`; persisted overrides live in `DATA_DIR/bot_control.json`.

Important groups include:

- Replies/triggers and direct-response policy.
- AI/tool concurrency and timeouts.
- Native tool calls and per-tool disable lists.
- Conversation-history and prompt budgets.
- Night/fallback routing.
- Autofix and developer/runtime switches.

`api.state._sanitize_control` is the authority for accepted persisted values/ranges.

## Inbound reliability

Maxwell journals directed inbound request lifecycle state in `DATA_DIR/inbound_requests.sqlite3`. This supports recovery/diagnosis without storing another full copy of private message content.

A request can move through receipt, queue/deferred, running, failure, and delivery states. Maxwell avoids automatic replay after an external side effect may already have happened, because exactly-once delivery cannot be guaranteed across an uncertain crash boundary.

## Docker runtime

The supported deployment is Docker:

- Linux uses `docker-compose.yml` and host networking.
- Docker Desktop uses `docker-compose.bridge.yml` and `host.docker.internal` rewriting for host-local services.
- The Maxwell container supervises bot/API processes together.
- Shell sandboxes and generated-site backends run as sibling containers.

The main service has access to the host Docker daemon. Treat that as a host-root trust boundary even with dropped Linux capabilities and `no-new-privileges`; see [../SECURITY.md](../SECURITY.md).

## Feature flags

Most optional features use `ENABLE_*` switches with `auto|true|false` semantics:

- `auto`: enable when dependencies/config make the feature usable.
- `true`: force it on.
- `false`: keep it off.

Autonomous background chatter is removed; the only self-started turns are reminders and Premium schedules a user created. `doctor.py` reports resolved feature states.

## Checking an install

Supported Docker install:

```bash
docker compose exec maxwell python3 doctor.py
docker compose exec maxwell python3 doctor.py --probe
```

Local development checkout:

```bash
python3 doctor.py
python3 doctor.py --probe
```

Use [INSTALL.md](INSTALL.md) for deployment and [CONFIGURATION.md](CONFIGURATION.md) for settings/runtime controls.

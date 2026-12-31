# Maxwell

**Your AI companion on Discord. Self-host it, connect your own model, and keep control of your community.**

Maxwell is an open-source Discord bot that uses Discord's official bot API and a configurable AI provider. It connects conversational AI with the tools needed to act on a request: search for sources, inspect attachments, build and share files, and manage Discord servers with permission checks.

- Chat naturally, use `/maxwell`, or ask from a message's context menu.
- Change personal reply preferences and AI connections privately with `/config` or `/dashboard` when configured.
- Choose an OpenAI-compatible hosted or local provider; optional features depend on your configuration.
- Host your own instance using Docker, or explore the [public project website](https://z3ki.dev/).

[Installation](docs/INSTALL.md) · [Configuration](docs/CONFIGURATION.md) · [Dashboard](docs/DASHBOARD.md) · [Security](SECURITY.md) · [Production checklist](docs/PRODUCTION_CHECKLIST.md)

Maxwell is an independent project, not an official Discord product. Public hosting and paid features require separate operator review; passing automated tests is not a guarantee that any particular deployment is ready for public use.

## Install — easiest path

```bash
curl -fsSL https://raw.githubusercontent.com/Z3ki/Maxwell-bot/main/easy-install.sh | bash
```

The easy installer keeps the first setup small. It asks for your Discord bot token, the AI provider/model, and optionally your Discord user ID for owner controls. It generates an operator API password, writes a compact `.env`, and then hands off to the Docker installer.

Self-hosted installs have unlimited messages and no automatic terms/privacy
DM. Owner and Discord permissions still apply. Existing operator settings are
preserved when updating.

Optional tools appear only after setup: set `MAXWELL_PUBLIC_BASE_URL` for
websites and `GEMINI_IMAGE_MODEL` for HD images. Add `--with-shell` for the
shell backend.
Autonomous personality/background activity is removed; user-configured schedules and requested jobs are available. The tts tool speaks with Mistral Voxtral when `MISTRAL_API_KEY` is set. `reference` accepts an attachment or a direct public HTTP(S) audio/video URL; `reference_audio_url` is an explicit URL alias. URLs need not be attached and can be found online. Use permitted voice samples. The full sample is sent without local byte/duration caps, and the provider validates it. References are never saved. REM, context fact extraction, automatic memory summaries and automatic code repair have been removed. Scoped recent conversation history and user-requested subagent jobs remain available. Live RAG, embedding workers, entity/graph retrieval and bot-wide request concurrency caps are removed. Message quotas are disabled by default but can be enabled by an operator.

The default installs an unreleased `main` snapshot, pinned to the commit resolved at installation. For version `0.1.19`, select `--version v0.1.19`; see [versioned installation](docs/INSTALL.md#versioned-installation-and-releases) and [GitHub Releases](https://github.com/Z3ki/Maxwell-bot/releases). Add `--with-shell` on a Linux Docker host that should run the public shell sandbox.

Before running it, create a bot in the Discord Developer Portal and enable the privileged gateway intents **Message Content**, **Server Members**, and **Presence**. The setup machine needs Git, curl, and Python 3. Maxwell itself runs in Docker. On supported Linux systems the installer can install Docker; on macOS/Windows use Docker Desktop.

## Friendly AI settings

The easy install uses provider-neutral names:

| Variable | Purpose |
|---|---|
| `AI_BASE_URL` | OpenAI-compatible API base URL |
| `AI_MODEL` | Main chat model |
| `AI_API_KEY` | API key; blank is normal for local providers that do not require one |
| `DISCORD_BOT_TOKEN` | Official Discord bot token |
| `MAXWELL_OWNER_IDS` | Comma-separated Discord user IDs allowed to use owner/admin controls |
| `MAXWELL_ADMIN_USER` | Operator API username |
| `MAXWELL_ADMIN_PASSWORD` | Operator API password |

Example:

```env
DISCORD_BOT_TOKEN=your-discord-bot-token
AI_BASE_URL=https://api.example.com/v1
AI_MODEL=your-model-id
AI_API_KEY=your-api-key
MAXWELL_OWNER_IDS=123456789012345678
MAXWELL_ADMIN_USER=admin
MAXWELL_ADMIN_PASSWORD=change-me
```

The runtime reads `AI_*` directly. Legacy `OLLAMA_*` variables and `AI_API_URL` remain supported. Friendly endpoint/model settings take precedence; an explicitly blank `AI_API_KEY` clears the legacy Ollama credential, but `OPENAI_COMPAT_API_KEY` is still used if set. Avoid conflicting settings.

For an older `.env`, run:

```bash
python3 scripts/migrate_ai_env.py .env
```

That adds the friendly `AI_BASE_URL`, `AI_MODEL`, and `AI_API_KEY` settings while preserving compatibility aliases.

## Provider examples

See [Luna and optional follow-ups](docs/LUNA_FOLLOWUPS.md) for the OpenAI configuration. [Request efficiency](docs/REQUEST_EFFICIENCY.md) covers the offline benchmarks, tool loading and the separate opt-in Decisions pilot.

### Local Ollama

```env
AI_BASE_URL=http://localhost:11434
AI_MODEL=qwen3:8b
AI_API_KEY=
```

The easy installer can offer to install Ollama on Linux if it is missing.

### Custom API endpoint

```env
AI_BASE_URL=https://api.example.com/v1
AI_MODEL=your-model-id
AI_API_KEY=your-api-key
```

Use the endpoint's actual model ID and key. No hosted provider preset is required.

### LM Studio

```env
AI_BASE_URL=http://localhost:1234/v1
AI_MODEL=local-model
AI_API_KEY=
```

Use the model name LM Studio is actually serving.

## Run and update

The default install location is `~/maxwell`.

```bash
cd ~/maxwell
./run.sh -d
```

Useful commands:

```bash
# Follow logs
docker compose logs -f maxwell

# Check config/dependencies
docker compose exec maxwell python3 doctor.py

# Probe model-list endpoint (reachability, not end-to-end chat)
docker compose exec maxwell python3 doctor.py --probe

# Stop Maxwell
docker compose down

# Rebuild/start again
./run.sh -d --build
```

Authenticated operator API: `http://127.0.0.1:8765`. Administration is available through Discord `/config`. An optional Discord-login dashboard lets users manage personal preferences and their servers; see [dashboard setup](docs/DASHBOARD.md).

To update:

```bash
cd ~/maxwell
bash install.sh --dir "$PWD"
```

The installer preserves `.env`, `data/`, and generated-site files.

For a published release, use `bash install.sh --dir "$PWD" --version vX.Y.Z` instead. Updates use a detached immutable checkout, so `git pull` is not the update mechanism. The installer refuses tracked local changes rather than overwriting them.

## Discord app commands

Maxwell uses Discord slash commands. `/help` browses commands by topic; `/config` opens a private settings menu for personality, language, replies and context, AI connections and privacy. Authorized members can switch to server controls, and configured application owners can access global controls and diagnostics.

The personal-app `/maxwell` command and context-menu actions are available when user install is enabled. `/maxwell` and message actions answer with normal Discord text, briefly by default. Select Balanced or Deep when you want more explanation. Message → Apps → **Ask Maxwell** responds directly to the selected message without opening a form. **Rewrite / Translate** opens a form for your prompt, action, detail, visibility, and language; Summarize, Explain, and Fact-check remain quick actions. All entry points use your saved preferences. In DMs, the app includes observed participants, selected-message reply chains, attachments, buttons, embeds, forwarded messages, and live history when Discord permits access. Private DM requests can use this same-chat history; other DMs and server history are not borrowed. Fast app-command responses stay in the deferred interaction; if a command uses a tool or is still running after about 10 seconds, Maxwell leaves a stable `working on it…` status and sends the final answer as a follow-up.
Private `/maxwell` replies, when selected, are sent only as ephemeral interaction follow-ups; `send_message` can answer privately, but cannot target another chat from a private request.
`/maxwell` replies are public by default. Choose `visibility: Private` for one request, or open `/config` → **Reply visibility** → **Private** to save that choice. Explicit command options override saved preferences. Channel context offers 0, 10, 25, 50, 100, 250, 500, or 1,000 recent messages through the `context` option on `/maxwell` and `/config` → **More options** → **Channel context**. Maxwell must be able to read the channel, and very long histories are trimmed to fit the model. Your saved personality and language apply to your replies across channels, servers, and DMs, including ordinary messages, mentions, slash commands, and context-menu requests. They are isolated by Discord user ID and do not change Maxwell's shared identity or permissions. `/config` always opens privately, with a compact embed, marked current choices, reset controls, and a Close button.

Other Discord bots are answered the same way people are: a direct @mention, a reply to Maxwell, or a DM. Maxwell does not answer his own messages, and a bot message that does not address him does not start a turn. Bot and webhook accounts are never treated as application owners. Set `reply_to_bots` to false to ignore other bots again. `bot_ping_cooldown_seconds`, `bot_ping_max_per_bot` within `bot_ping_window_seconds`, and `bot_ping_allowed_guilds` bound how often Maxwell answers other bots; see [configuration](docs/CONFIGURATION.md#live-webhook-testing).

The public website includes `/install/`, `/guide/`, `/contact/`, `/terms/`, and `/privacy/` with shared styles and the Maxwell cat icon under `/assets/`. Copy the full `web/` contents when updating the website and update the public route allowlist as shown in `examples/Caddyfile.example`. The API serves `/dashboard/` and its own allowlisted assets. Use a private Discord link or a dedicated OAuth hostname as described in [docs/DASHBOARD.md](docs/DASHBOARD.md). Keep generated sites, user settings and the authenticated operator API on separate origins; remove any previously deployed `admin/` static files.

Developer access is determined by configured Maxwell owner IDs. Diagnostics redact secret-like values, and maintenance refuses to edit secret controls.

Operational logs and usage metrics are described in [configuration](docs/CONFIGURATION.md#diagnostic-logging) and the [privacy audit](docs/PRIVACY_AUDIT.md). Configured application owners can use `/stats`; operators can run `python scripts/stats.py --days 7` or add `--json` from the container. Metrics are best-effort aggregates, not a message-content archive.

Native tool calls start with a compact set and an authorized catalog. Maxwell can
load additional tool schemas during a turn; permissions and plugin availability
still apply. Worker jobs retain their own full tool schemas. Normal conversation
history defaults to 50 messages and may be shortened in chunks to fit the budget.
Cache statistics distinguish missing provider reports from measured cache misses.

Maxwell can inspect its running revision, changelog, recent public GitHub commits, and changed-file summaries through `get_maxwell_updates`. The running revision is captured at startup; newer commits on `main` are not assumed to be deployed. GitHub failures fall back to the local snapshot.

The model decides when to search for current information. Web search uses
configured SearXNG and Tavily providers; the keyless ddgs scraper fallback is
disabled by default. See [web search configuration](docs/WEB_SEARCH.md) for
provider setup, bounded concurrency, freshness controls and verification.

User-requested subagent jobs can use a separate worker model or personal
connection; see [worker routing](docs/PROVIDERS.md#independent-subagent-provider).
Conversation watch is off by default; operators can enable it for eligible
follow-ups without another mention. See [runtime controls](docs/CONFIGURATION.md#runtime-controls).

## Advanced install

For the full configuration wizard:

```bash
curl -fsSL https://raw.githubusercontent.com/Z3ki/Maxwell-bot/main/install.sh | bash
```

Both environment templates use provider-neutral `AI_*` names. Legacy `OLLAMA_*` variables and `AI_API_URL` remain deprecated input aliases. Ollama remains fully supported through its OpenAI-compatible endpoint. See [provider architecture and migration](docs/PROVIDERS.md).

Manual Docker setup:

```bash
git clone https://github.com/Z3ki/Maxwell-bot.git maxwell
cd maxwell
cp .env.simple.example .env
nano .env
bash install.sh --local
```

See [`docs/INSTALL.md`](docs/INSTALL.md) for Docker Desktop, reverse-proxy, OAuth, migration, and unattended-install details.

### Custom site backends

Generated sites support real custom Python backends through `site_server`: API routes, authentication, WebSockets, external services, and server-side secrets. `create_site(backend=true)` still enables only the built-in KV API; use `site_server` for application logic. `site_guide` is the on-demand playbook for a responsive, interactive page or mini-app. `edit_site` can patch several files at once and `action=check` reports broken syntax, missing local files, an empty entrypoint, and controls that do nothing before anyone is told the site works. `site_test` then loads the published URL in a browser when one is available. New applications use one shared Python 3.12 + FastAPI/Uvicorn image, one worker with no reload, and SQLite at `/data/app.db`. Frontend requests use relative `api/...` URLs. Put credentials in backend environment variables, never in public HTML/JavaScript. Backend source, logs, environment, and lifecycle are restricted to the site owner or an application admin.

Before deploying backends, run `sudo bash scripts/setup_site_host.sh` on the Docker host and apply the Compose configuration that mounts `/etc/maxwell-sites` read-only at `/run/maxwell-sites-policy`. The dedicated site pool is limited to **2 CPUs / 4 GiB** in aggregate; each site has a **256 MiB / 0.5 CPU** limit, with at most **64** backend sites. Host setup is required: backend deployment fails closed without the resource policy. Existing Flask applications and `/data` databases remain supported and are not rewritten or deleted; existing containers need an operator-managed restart into the pool.


## Main features

- Discord text, images, audio, video, attachments, embeds, replies, reactions, and message context. Edits show the current text plus a short earlier snippet. A deleted message already in that channel is marked deleted.
- OpenAI-compatible provider support with retry/fallback routing and optional separate background/vision providers.
- Native OpenAI-style tool calls when supported, with a compatibility fallback path.
- Plugin-driven tools and extras: bundled features live under `plugins/`, loaded by `maxwell_core`.
- Tools for web/search, files/media, Discord management, moderation, polls, generated sites, image generation, shell sandboxing, repository work, and more.
- Generated and edited images go to the model for inspection, not straight to Discord. Maxwell chooses whether to send them with `send_media`, use their permanent URLs or local files in a site, regenerate them, or answer normally.
- Fail-closed handling for destructive tools after fetched/web content has tainted the current turn.
- Personal, server, and restricted application-owner settings through `/config`.
- Scoped recent conversation history in SQLite, without embeddings, vector search, or local inference workers. Edit snippets and deleted-message marks stay on that channel's row and are not copied to another channel or server.
- User-initiated tools with explicit permissions.
- Generated static sites and custom FastAPI/SQLite backend containers with server-side secrets and aggregate resource limits.

- Docker-first runtime so host Python/package versions do not fight the bot.

## Project layout

```text
bot.py                  Discord bot entry point
bot_parts/              Bot event handlers and turn coordination
maxwell/                Runtime controls, privacy and conversation storage
maxwell/discord/        Discord context, threads, media and app commands
maxwell/sites/          Generated site storage, serving and validation
maxwell/usage/          Quotas, usage metrics and commands
maxwell/web/            Search, page extraction and references
maxwell_core/           Plugin host, tool registry, prompts and hooks
plugins/                Feature plugins (tools, jobs, prompt slices)
tooling/                Shared tool helpers, schemas and progress
bot_tools.py            Compatibility exports for plugin tools
plugin_manager.py       Compatibility exports for the plugin host
providers.py            OpenAI-compatible provider wrapper
config.py               Environment-backed config
api/api_server.py       Operator and generated-site APIs
web/                    Public landing, guide, contact, and policy pages
doctor.py               Install/config checker
easy-install.sh         Three-step installer
install.sh              Full installer
.env.simple.example     Small human-friendly config
.env.example            Full advanced config
docker-compose.yml      Linux Docker runtime
docs/PLUGINS.md         Plugin development API
```

## Documentation

- [Installation](docs/INSTALL.md)
- [Configuration](docs/CONFIGURATION.md)
- [Architecture overview](docs/OVERVIEW.md)
- [Shared services and quality checks](docs/MAINTAINABILITY.md)
- [Plugin development](docs/PLUGINS.md)
- [Security](SECURITY.md)
- [Discord persona](docs/MAXWELL_PERSONA.md)
- [Audit snapshot](docs/AUDIT.md)
- [Changelog and release status](CHANGELOG.md)
- [GitHub projects](docs/GITHUB_PROJECTS.md)
- [Agent life](docs/LIVING_AGENT.md)

`docs/history/CONTEXT_MEMORY_ANALYSIS.md` and `docs/history/RELIABILITY_RESEARCH.md` are retained as historical/research entry points, but their current-status sections replace obsolete architecture claims and point back to the live implementation/docs.

## Development checks

For a separate Discord Dev bot, use the `dev` worktree at `/root/maxwell-dev`
(Production remains `/root/maxwell` on `main`). See [isolated Dev Docker and
promotion](docs/DEV_DOCKER.md): `make updev`, `make restartdev`, `make statusdev`,
`make logsdev`, `make stopdev`, and `make testdev` (offline ephemeral pytest,
no Discord credentials required). `LOCAL_AI=1` opts into local Ollama;
`WITH_MUSIC=1` opts into isolated audio services. Features move through reviewed
PRs into `dev`, CI and Dev Discord checks, then a reviewed PR into `main`;
publishing a version/tag does not automatically deploy the public bot.

Install the runtime and test dependencies, then run the dependency, lint, shell
syntax, regression, and shared-core coverage checks:

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends git ripgrep
python -m pip install -r requirements.txt -r requirements-dev.txt
make check
```

The standalone repository inspection tests use `/usr/bin/git` and `/usr/bin/rg`
on Linux, matching the GitHub workspace image. A locally installed
`/usr/local/bin/rg` also works if the distro binary is absent. The inspector
never searches the caller's `PATH` for tools.

Use `make check PYTHON=.venv/bin/python` for a virtual environment, or `make test`
for the regression suite without coverage. CI runs on Python 3.11 and 3.12. See
[the maintenance guide](docs/MAINTAINABILITY.md) for the coverage scope and
optional integration tests.

To preview the public pages locally, run `python -m http.server 8000 --bind 127.0.0.1 --directory web`
and open [localhost:8000](http://localhost:8000/). The command finder and examples
run in the browser without a bot token. This static preview does not run the
dashboard API; use [the dashboard setup](docs/DASHBOARD.md) for sign-in.
When updating Caddy, include both `/install` and `/install/*` so the main invite
button works on an existing deployment.

## Security notes

Keep `.env` and `data/` private. They may contain Discord tokens, API keys, credentials, private context, and operational state. Never use a Discord user/self-bot token; Maxwell expects an official bot token from the Developer Portal.

The Maxwell container has access to the host Docker daemon for sandbox/site-container features. Treat that service as host-root trusted even though the main container drops capabilities and uses `no-new-privileges`. Read [`SECURITY.md`](SECURITY.md) before exposing the operator API or enabling powerful tools on a public server.

## Troubleshooting

Run:

```bash
cd ~/maxwell
docker compose exec maxwell python3 doctor.py
docker compose exec maxwell python3 doctor.py --probe
docker compose logs -f maxwell
```

If the Discord token is rejected, regenerate/copy the **bot token from the Discord Developer Portal**. Do not copy an authorization header or user token from a logged-in Discord client.

## AI-controlled music

Maxwell can join your voice channel and play or queue YouTube songs from normal conversation. The AI tools use one permission-checked service per server without posting music panels. Audio is streamed by a separate, authenticated Lavalink node with DAVE support. See [Music setup and verification](docs/MUSIC.md) for deployment, controls, permissions and limitations.

Natural reactions, GIF replies, application emojis and live Discord sticker catalogs: [setup and behavior](docs/DISCORD_EXPRESSIONS.md).

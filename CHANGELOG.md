# Changelog

## Unreleased — limited standby candidate

- Group application modules under `maxwell/`, move tool support into `tooling/` and replace implicit plugin globals with explicit imports. See [plugin import changes](docs/PLUGIN_MIGRATION.md#updating-local-plugins) for locally developed plugins. Existing data and deployment paths are unchanged.
- Remove retired host handlers and duplicate settings. Dashboard trace writes now read the history once per update under the deletion lock.

- Add isolated, manually fenced text-only emergency runtime, immutable no-tool/file boundaries, bounded resources, scoped atomic config snapshots and truthful role context. Automatic failover is opt-in and guarded (see 0.1.16). See `docs/STANDBY.md`.
- Export sparse `bot_control.json` overrides by merging primary defaults, and merge `blacklist.json` into standby `ignore_users`. Missing or malformed blacklist input fails closed.

## 0.1.19 — 2026-12-27

- Fix two provider-layer bugs: a BYOK base URL pasted with `/chat/completions` no longer doubles the path and 404s, and `reasoning_effort: "none"` is retried as `"off"` when a provider rejects it with 400.
- Pin the yt-cipher image by digest in both music compose files so YouTube playback keeps working (`:master` returned `addOnDisposeCallback is not a function` on the current player script); a test guards the pin.
- Scheduled channel posts no longer prepend `⏰ @owner **name**`; a failed run DMs the owner a short note instead of posting worker internals in the channel. Empty successful results say `Nothing to report.` Existing schedule rows need no migration.
- Close dashboard auth review findings: the Basic-auth rate limit is checked before credentials, so an over-limit request returns 429 whatever was guessed; `MAXWELL_TRUSTED_PROXIES` (IPs/CIDRs) gates `X-Forwarded-For` (legacy `MAXWELL_TRUST_PROXY` trusts loopback only); `plugins_enable`/`plugins_disable`/`plugins_install` parse booleans properly; non-ASCII admin passwords authenticate.
- `delegate_task` worker reports now return to the orchestrator's memory by default (`route="orchestrator"`); nothing posts to the channel, and the orchestrator decides how to answer. `route="direct_channel"` keeps the old post-and-attach behavior; schedules still deliver directly. New `DeliveryPhase.REPORTED`; the `route` column migrates in place.
- Bound bot-to-bot replies: `bot_ping_cooldown_seconds` (3), `bot_ping_max_per_bot` (5), `bot_ping_window_seconds` (600), `bot_ping_allowed_guilds` (default all, DMs unaffected). `reply_to_bots` stays the master switch; blocked receipts carry explicit reasons (`bot_cooldown`, `bot_rate_limited`, `bot_guild_not_allowed`).
- Replace the `bot_parts` `globals()` import injection with explicit `bot_common` imports (lint ignores removed for the whole directory), collapse the three copies of the channel/bot gate into one `_channel_gate` helper, and bound per-channel state dicts.
- Pin runtime dependencies in `requirements.lock` (`make lock`), add an `image` CI job that builds the runtime image and exercises its entrypoint on PRs, add `CONTRIBUTING.md`, move the old audit notes into `docs/history/`, and temporarily ignore the unfixed pillow CVE-2026-137940 in `pip-audit`.

## 0.1.18 — 2026-12-18

- Answer other Discord bots and webhooks when they @mention Maxwell, reply to him, or DM him, using the same rules as people. `reply_to_bots` now defaults on; set it false to ignore them again. Maxwell still never replies to his own messages. Bot and webhook authors cannot use owner or admin tools, even if a display name matches an owner or the id is listed as an admin.
- Generated sites get an on-demand `site_guide` playbook, multi-file `edit_site` patches, and a static `check` (syntax, missing local files, empty pages, unwired controls) that runs on publish and edit. `site_test` is registered so a browser pass can follow. The standing site prompt stays short; the craft rules load only when building.
- Reply as soon as the text is ready. The typing indicator still runs while a turn is generating, and the extra 0.35–1.2s pause before `send_message` is gone. A second message in the same burst is no longer held for 0.45s either.
- Spend less time before the model call. Receipts that cannot become a turn (other bots when `reply_to_bots` is off, undirected guild lines) skip reply fetches and pointer hydration; the transcript row and unaddressed media cache still happen. Journal status writes no longer fsync on every admission. The no-replay checkpoint before a send still does. Prompt history loads the aligned window instead of every stored channel row, which was stalling the event loop on busy channels. `Message.interaction` is no longer read, so that deprecation warning is gone.

- Show edited messages as the current text plus a short earlier snippet (`[edited: was "…"]`, or the first and latest prior when it was edited again). Link-preview unfurls that do not change the wording are not treated as edits. Maxwell's own progress edits are omitted. Up to two snippets, 160 characters each, at most 99 counted edits.
- Mark a message that was already in the channel transcript as `[deleted]` when Discord deletes it. Nothing is fetched just to record the deletion, and the note stays on that same channel row.
- Add forum tags, the parent channel topic, and locked/archived state to the thread prompt when they exist.

- Refresh the public site with copyable examples and a searchable command guide. Existing Caddy installations should allow `/install` and `/install/*` as shown in the example. The dashboard now serves its own fonts and icon and clears discarded drafts when switching views.
- Fix the browser checker timing out while waiting for its own network gate. Correct `/help` for message actions, background tasks and configured dashboards. Support a local Linux ripgrep install without searching the caller's PATH.

## 0.1.17 — 2026-12-12

- Turn a short GIF into a JPEG the model can see. The container's ffmpeg 5.1 exits 0 and writes no file when a 4x2 contact sheet is short of 8 frames, which dropped most Discord GIFs. Repeat the clip so the sheet can fill, then fall back to one frame.
- Retry a public image download once when the connection drops, and log the exception type. A timeout no longer shows up as an empty error and a silent miss.
- Accept common flag values for music autoplay.
- Remove conversation watch. After a ping, Maxwell no longer keeps the room live for about a minute so unmentioned follow-ups can become a turn. Hard @ mentions, replies to Maxwell, and DMs still work; undirected messages stay suppressed.
- Drop due reminders with a warning when their channel is now blocked or excluded by the guild channel allowlist. Share channel policy with schedules; DMs remain exempt from the allowlist, and existing owner checks are unchanged.

## 0.1.16 — 2026-11-12

- Remove the per-turn web search limit. `WEB_SEARCH_MAX_PER_TURN` is no longer read and searches are never refused for count; search stays SearXNG-first with the ddgs scraper off by default.
- Fail over to the configured fallback when the primary route sends no first byte within `AI_PRIMARY_FIRST_BYTE_TIMEOUT_SECONDS` (default 45; 0 disables). A streaming answer is never cut, and the stalled route stays out for the rest of the request.
- Guarded automatic standby failover with a primary startup gate: the backup takes over only after sustained heartbeat, port and independent-observer failure, and steps down when the primary returns.
- Save channel history by default when a person has no storage preference. Explicit Off, reset, deletion, and an unreadable preference file still block storage and are not turned back on. Disclosure version is `processing-notice-4`; bump a pinned `MAXWELL_NOTICE_VERSION` so the corrected notice is shown once.
- Bound schedule minimum-gap checks to nearby fires and the next spring-forward instead of walking an 8-year horizon.
- Recheck blacklist, ignore list, and channel restrictions before firing a stored schedule or delivering a reminder.
- Drop blacklisted and ignored authors before capacity replies, queue deferral, and plugin dispatch.
- Exec GitHub workspace commands by captured container ID so a timeout cannot kill a stale ID while the command runs in a replacement.
- Stage GitHub OAuth until the authorizing Discord user confirms a private code. The browser callback no longer publishes the token.
- Do not reuse a site slug's backend store, server, or secrets unless the same owner is replacing that site.
- Keep reply and mention names out of memory when the quoted account opted out or the quoting turn predates their deletion, including after they opt back in.
- Reduce chat prompt overhead with a stable fixed prefix, compact guidance and a
  permission-filtered native tool catalog. Load additional schemas per turn with
  `load_tools`; workers and the custom tool protocol retain their tool access.
  `MAXWELL_LAZY_TOOLS=false` restores full schemas for providers that only cache
  larger prompts. Keep the per-turn block out of the leading system message
  when a chat has no stored history, and keep static plugin guidance in the
  cached prefix.
- Default recent history to 50 messages, migrate saved former defaults, and trim
  ordinary history in chunks to improve cache reuse.
- Aggregate provider-reported cache reads and writes in model/route usage stats;
  distinguish unreported values from measured zero and report cache hit ratios.
- Send configured reasoning effort to Anthropic Messages workers instead of silently ignoring it.
- Report configured provider hostnames separately from routing roles in usage metrics; label personal BYOK calls and unconfigured models without recording their private identities. Correct worker and BYOK timing route labels.

## 0.1.15 — 2026-11-01

- Accept empty streamed Anthropic tool arguments for zero-argument worker tools.
- Fix gated type checking for the Anthropic worker provider.

- Allow deletion of messages authored by Maxwell even when they were not attributed to a request, without changing permissions for other authors.
- Remove music slash commands, public panels, queue embeds and persistent buttons; use conversational music tools for playback and status without automatic Discord music messages.
- Clarify that missing native Discord voice dependencies do not disable Lavalink music or TTS voice-message attachments.

- Add empty-by-default, paired webhook and channel allowlists for isolated live testing without enabling replies to other bots.
- Restore bounded, redacted operational log and exception messages while avoiding direct content logging at INFO and above.

- Add content-free daily usage aggregates, bounded latency histograms and owner-only `/stats` and CLI reporting. Short-lived daily user hashes require explicit storage opt-in and are included in privacy access/deletion.

- Disable the ddgs scraper fallback by default; opt in with `WEB_SEARCH_SCRAPER_FALLBACK=true`. Search uses configured SearXNG and Tavily providers and reports unavailable or empty results without scraping.

- Audit current configuration, search, worker and deployment documentation against the code; distinguish shipped defaults from operator examples.
- Default message-content tracking to off when no preference is saved. Existing explicit opt-ins still permit tracking without a separate history-consent record; explicit opt-outs remain disabled. Missing preferences do not trigger deletion of existing content.
- Recheck current administrator status for bot-identity Git actions, as for GitHub API calls, including before obtaining the token.
- Limit test-image build inputs and mask common environment, backup and credential files throughout the checkout in the disposable test container.

- Bound SearXNG requests with configurable `SEARXNG_TIMEOUT` (default 6 seconds) so failed or timed-out searches can fall back to Tavily or keyless ddgs. Limit web searches per turn with `WEB_SEARCH_MAX_PER_TURN` (default 5; 0 is unlimited), and document the host-network SearXNG URL.

- Reject `wait` before a visible reply in directed requests without delaying or stopping the tool loop. Keep post-reply pacing and ambient waits unchanged.

- Disable conversation watch by default, including when its control setting is missing.
- Mark per-turn prompt context private and strip distinctive internal hints from Discord-bound model output. Progress previews retain safe reasoning and snippets while suppressing sentences containing internal markers and unterminated trailing marker prefixes.
- Route operator subagents to a separately configured fallback after provider failures; keep personal credentials isolated. Report authentication, availability and empty-response failures without exposing provider details.
- Retry empty subagent model responses twice after provider retries, including checkpoint requests, without repeating completed tools; stop on cancellation or revoked access.
- Reject bot chess opponents and unresolved opponent IDs before starting a game, rather than creating a match the requester cannot play.

- Open background subagents to every account for now. `subagents_require_premium` defaults off; schedules, storage and the public folder stay on an operator-granted Premium plan. Set the control key back to true to restore the gate.
- Fix mixed JSON/string tool parameters by declaring explicit schema alternatives with array items scoped to arrays. Gemini-compatible gateways now accept the native tool catalog instead of rejecting it and forcing tool-less replies; retain file maps/lists, image lists, poll options and arbitrary JSON request bodies.
- Compact subagent context into bounded working-memory checkpoints and continue the same task instead of stopping when tool history fills the window. Preserve original instructions and recent complete tool batches; carry completed actions, paths, sources and next steps forward without running tools during compaction. Raise the default and maximum worker tool rounds from 100 to 200.
- Give subagents a visible round budget (`Round X of N; Y rounds remain`, with a final-rounds warning), always keep the newest tool batch raw before summarization, and cancel/await both workers when one is revoked. Fixes #134.
- Show other users' running public worker jobs in a channel context, status-only, so a chat turn does not assume the job died or launch a duplicate.
- Refuse a rich-message button click from anyone except the user who created the card; the stored prompt no longer runs with the clicker's permissions. Make `sleep` operator-only and taint-blocked.
- `search_messages` now checks private-thread membership; `list_admin_servers` and `create_invite` only expose the requester's own servers; the shared GitHub bot token is admin-only on every call.
- Site deletion scrubs registry secrets first and removes site-owned data as the site uid; concurrent `create_site` calls are serialized per slug and never delete the winner's files. Proxy redirects stay on the public origin, and site state walks skip site-owned 0700 directories.
- Repair zero-byte storage keys, keep the per-user lock file across wipes, retry handle collisions, re-check storage quota under the lock, and make quota/schedule races less lossy.
- Reject truncated native tool calls at `finish_reason="length"`, make the custom-call scanner linear, keep fenced code balanced across `send_message` chunks, accept line-wrapped base64 in `send_file`, and preserve the configured worker output cap through `ProviderRouter`.
- Installer fixes: no implicit `--local` dependency skip, `--with-shell` uses sudo, empty `#` values no longer become search-provider settings, the catch-all API key is honored, and `${...}` values are refused by the env writer. Raise the CI test timeout for slow apt mirrors.
- Keep subagent output: files a job reports from `/workspace` are copied to the requester's `/storage/jobs/<id>/` and attached when it finishes, and the sandbox stays pinned while a job runs. Fixes the lost `.mcaddon` after the 10-minute idle wipe.
- Add Premium persistent storage (`user_storage` plugin): 100 MB per account at `/storage` in the shell, restored after every idle wipe, with a `storage` tool, signed private links and a public folder served at `/u/<handle>/`.
- Add Premium schedules (`schedules` plugin): cron or one-time wake-ups that run a saved prompt as a background job and post the result. Maxwell can create them through the `schedule` tool.
- Add `/dashboard` one-time sign-in links and new dashboard views: Overview, Files (upload, edit, rename, delete, links, handle), Schedules and a redesigned layout that works on phones.
- Premium shell commands get a longer per-command limit (`MAXWELL_SHELL_PREMIUM_TIMEOUT`).
- `get_configuration` returns resolved shell, storage, schedule, site backend and KV limits through a `limits_for` tool hook.
- Site backends that fail to boot now report the whole last traceback. The KV API guidance says plainly that anyone can write to it.
- Rebuild the public website and guide for current features; fix the privacy and terms pages that still described saved history as off by default.
- Fix `deep_test_harness.py` crashing on startup (#126) and stale documentation (#127).

- Preserve Maxwell mentions used as sentence subjects or command targets in model input as `@Maxwell (you)`; remove addressing edge pings without dropping other users' named mentions or misclassifying them as pointer-only turns.
- Notify the original message author on ordinary and detached worker replies while keeping everyone and role mentions disabled; interaction follow-ups remain mention-suppressed.
- Return short, tool-provided publication links from completed website workers instead of truncating model-written descriptions that can omit the URL.
- Do not post a "Maxwell is using" line for reactions, silence, typing, waits, or message edits, deletes, and pins. Those actions are the response, and the status line only appears and disappears.
- Remove generic working acknowledgements during streaming and app commands, and the persistent shell status that repeated once per command. Keep concrete tool progress and final answers.

- Offer chess and checkers move, state, and resign tools only while that channel has a live game, and attach them on the next step after start.
- Hide bot status, activity, avatar, and nickname tools from anyone who is not an operator. Only a site's owner can edit or overwrite it.
- Stop sending a sampling temperature. Remove the env knob, the personal-connection creativity field, and the provider retry that rewrote temperature.
- Tell each turn which chat model is answering, including a personal connection's model id, and return that id from get_configuration. Keys and endpoints stay hidden.
- Document how a server's disabled chess plugin hides its tools despite successful startup registration, and how to restore it without changing other server settings.
- Keep a schedule's next fire strictly in the future during the autumn DST repeated hour, so a create, edit, resume, or finished run in that hour cannot refire every tick. Fixes #128.
- Treat a storage path that steps through a file as missing. Reads and public `/u/` requests 404, and writes say the name is a file, not a folder. Fixes #129.
- Document the message quota window default as 18000 seconds (five hours). Fixes #130.

- Support Anthropic Messages for independently configured operator workers, including an OpenAI-compatible fallback with its own credentials; personal provider routes remain isolated.
- Detach Premium workers from chat turns: launch returns a job ID immediately, Maxwell can keep chatting in the same channel, and jobs own their provider/deadline, lifecycle and completion delivery. Add conversational status/cancel and private `/tasks`; preserve visibility after token expiry, avoid duplicate notifications, include jobs in deletion/drain/shutdown and never replay interrupted jobs. Persist metadata only; reports remain in bounded RAM.
- Make Premium substantial work coordinator-led: delegate sites, code, shell, research, repository work and scoped analysis to bounded workers, with independent `AI_WORKER_*` defaults and separate encrypted user worker BYOK/settings in Discord and the dashboard. Preserve live permissions, shared tool budgets, cancellation and honest deletion across both credential stores.
- Add configurable LLM/whole-task deadlines, context budgets and reasoning effort controls, plus owner-granted Premium background task workers, custom profiles and model-selected tool permissions within caller authorization.

- Remove hosted-provider presets and vendor-specific key links; use explicit endpoint/model/key connections, migrating encrypted historical records safely.
- Optional conversation storage now requires an affirmative choice. Historical defaults do not imply consent; resets preserve privacy opt-outs.
- Versioned optional consent and one-time private interaction disclosures; no legal DMs, public consent messages or blanket agreement gate.
- Privacy controls now review/withdraw choices, authorize an exact voice reference, request private operator support, and report deletion failures and manual/external limitations accurately. Discord and dashboard share settings.
- History, trace, usage and authentication retention cleanup; retired facts and legacy reasoning payloads are removed. Automatic error reports no longer copy the requesting message.
- Restrict server listings and voice presence to authorized context; close site metadata/KV ownership gaps; fix private backend reads, subpath KV guides and production GitHub workspace names. Fixes #74, #75, #76, #79, #80, #81.
- Integrate the modular bot split (#82), restore its missing core module, and preserve dev quota behavior. Remove the unused autonomous activity engine, routing and operator endpoints.
- Rewrite Terms, Privacy and Contact without invented jurisdiction/operator facts or blanket compliance claims. Publication is gated by `release-readiness.json` and reviewed deployment evidence. Premium sales remain subject to operator review.

## 0.1.14 — 2026-10-14

Install with `--version v0.1.14`. Release assets include source, installers, checksums and the versioned container image digest.

- Match custom site API roots and arbitrarily nested routes before Caddy's static handler, including Dev routes; prevent working backend endpoints from returning public static-file 404s.
- Bake pinned python-chess into the trusted shared site runtime and advertise legal-rule support without permitting generated package installs. Existing site containers remain unchanged until explicitly restarted.
- Add owner/admin-only `site_server(action=request)` for bounded public API verification with fixed HTTP methods and JSON bodies, no redirects or path escapes, and private mutation restrictions; avoid blocked shell HTTP calls.
- Include the configured public-root prefix in site contracts and frontend guidance so Dev sites target `/dev/bot/.../api/` instead of Main's 404 endpoints.
- Preserve sticker-bearing final replies after tool progress by using the normal sticker delivery path instead of the text-only placeholder transition (GitHub #73); keep numeric sticker directives intact during transcript-mention cleanup.
- Fix elapsed playing/watching/listening/competing activities to serialize Discord timestamps in milliseconds instead of calling an unavailable SDK constructor.
- Resolve animated reactions and message emojis by live Discord ID, preserving renamed emojis and application assets with colliding server names. Accept reaction IDs/API notation, expose animation/sticker formats, support sticker ID markers and verify PNG/APNG/GIF/Lottie native dispatch. Clarify bot animation capabilities without Nitro and use compatible WebP emoji previews.
- Keep chess model context text-only: FEN, last move and legal moves with tactical notes. Show board PNGs only in Discord, render them once per update, and avoid image payloads, duplicate text boards and growing full move histories in tool results.
- Only explicit `[STICKER (name)]` markers become stickers. Ordinary brackets such as `[Help]`, `[OK]`, and `[100]` stay in the text.
- Privacy Off also deletes Maxwell's replies to that account, quoted text stored on those replies, and tool records from that account's turns. Another person's own message stays, without that quote.
- Send GIF replies as the GIF file alone. Reaction phrases use the keyless nekos.best catalog. Other phrases still use Giphy when `GIPHY_API_KEY` is set.
- Add a `/config` Privacy choice for message-content storage. Off stops saving that account's messages and deletes stored messages and facts for that Discord user. A live request is still answered and still sent to the AI provider.
- Add optional Giphy GIF replies, reaction-only completion and read-only-channel ping acknowledgements without forced text or retry loops.
- Refresh application emojis and official Discord sticker packs every five minutes; handle live server emoji/sticker updates, animated expressions, joins and removals while preserving server isolation.
- Keep a pointer such as "this" when the same message already has an attachment, embed, or sticker. Drop it only when there is no media and no earlier message to resolve.
- Keep qualified Last.fm plays when the provider returns error 8, an HTTP 5xx response, or an operator key error (10, 13, or 26). Retry those with the existing backoff. Remove a play only for a real per-track rejection.
- Lower the default free message allowance from 300 to 200 messages per five hours. An operator-granted premium plan uses 2,000 messages in that window and `AI_PREMIUM_MODEL` when it is set. Billing, prices, and checkout stay off. A fresh install still leaves the quota disabled.

- Remove automatic first-use Terms/Privacy DMs and their per-user records/locks from the runtime. Keep operator-specific policy links in shared model context even with tools disabled; offer them when asked, never invent another instance's policies. Preserve existing notice/consent data without reading or rewriting it.
- Add guarded isolated Dev lifecycle and offline ephemeral pytest commands, optional local-model/music services, and a reviewed dev-to-main promotion workflow without automatic public deployment.
- Stamp Dev images with their checkout revision and document draining the bind-mounted public bot before updating source, so restart/promotion diagnostics identify the applied revision without mixed live code.
- Wait for the lazy Lavalink connection's ready handshake on the first music request instead of returning a false node-outage error. Bound readiness waits, share startup across callers and wake pending waits on shutdown.
- Replace unattended YouTube device polling with explicit operator authorization that handles HTTP 400 pending/slow-down responses, expires cleanly and saves refresh credentials only to a private env. Keep OAuth enabled without polling on node startup.
- Recreate Dev's cipher in the current Lavalink network namespace when applying audio changes, rather than retaining a namespace belonging to the replaced node.
- Move conversation-history reads, writes and cleanup onto one FIFO SQLite worker. Add a covering cleanup index and an atomic stale-channel sweep; preserve scoped retention, archived rows and the 12-hour inactivity policy without stalling Discord.
- Run request receipts, transitions, retries and effect/delivery checkpoints on a FIFO SQLite worker with WAL and FULL durability. Await irreversible-effect checkpoints and retain cancellation ownership during journal waits; drain journal work on shutdown.
- Give the cipher sidecar 512 MiB with no swap instead of the pressure-prone 256 MiB budget; deployment is still explicit.
- Recall bounded older transcript passages with requester-scoped FTS5 search, keeping recent history cache-stable and older text reference-only. Maintain the index across upgrades, edits and deletion; preserve archived rows and shed optional recall first when budgets shrink.
- Add private opt-in Last.fm linking through `/lastfm` and the `lastfm_account` AI tool, with browser approval and explicit finish rather than a callback server. Encrypt owner-bound tokens/session keys and isolate Dev account data.
- Scrobble each linked, non-deaf human listener's actual unpaused voice listening after Last.fm's threshold, including repeats and eligible autoplay. Persist qualified plays off-loop, retry provider outages without holding music locks, and remove pending work on unlink/relink. Disconnected bot voice state cannot reactivate stale listeners; late-linked listeners use their own listening-start timestamp.
- Keep Last.fm browser approval tokens out of self-DM transcript/component context. Expire unused approvals in bounded off-loop batches and release idle owner locks, completed-upload counters and obsolete consent fences.
- Drain in-flight turns on SIGINT and SIGTERM before closing the gateway. New messages stop immediately. `DRAIN_TIMEOUT_SECONDS` defaults to 30. The process supervisor and Docker stop grace wait longer than that drain.
- Shard the Discord gateway automatically. `SHARD_COUNT` and `SHARD_IDS` select a manual cluster. Shard ready and resume resync that shard without starting a second set of workers.
- Hydrate `^`, `^^`, `this`, `that`, and Discord reply references into the live prompt. An unresolved pointer is not sent to the model alone.
- Run Discord tools, including music, from `/maxwell` in the server where the command was used. Private replies still go only to the requester and cannot be posted to another channel.
- Send `/maxwell` rich replies through the interaction webhook even when the source channel denies view, send, or embed permissions. Server tools still see those real channel permissions.
- Play YouTube again after the login wall. The September 2026 source plugin, a burner-account TV token in `.env`, and a local `yt-cipher` sidecar decode streams that plugin 1.18.2 refused. Title search falls back to YouTube Music when YouTube search returns nothing.
- Keep permission-checked music controls available after web research so identifying a track does not lock playback for the rest of the turn. Preserve music action serialization, Discord authorization, source restrictions and the destructive-tool taint gate.
- Update one persistent public music player across songs and queue changes, replace deleted/uneditable/moved panels, reject superseded controls, and keep transient Discord errors from spamming replacement embeds. Provide private queue/search/action feedback, public status fallback and ordered multi-song slash batches.
- Add opt-in session autoplay using real YouTube radio recommendations after the requested queue ends. Preserve queue/repeat precedence, avoid recent tracks, stop automatic continuation in empty channels or on source failure, and disable autoplay on Stop.
- Replace the audio image's obsolete Java 18 runtime with digest-pinned Temurin 21.0.12.1 LTS. Correct cgroup v2 CPU/memory detection on newer kernels and retain G1 GC with quota-sized workers instead of oversubscribing the 1.5-CPU audio container. Keep the Lavalink server and YouTube plugin versions unchanged; check JVM resource detection in CI.
- Prepare the next autoplay recommendation while the current song plays, with at most two background preparations across guilds. Keep unrelated source searches out of the playback-state lock so queued successors and Skip do not wait for them; preserve play-request order, recheck authorization/limits at commit, and invalidate stale additions on Stop, Clear or Leave. Preserve explicit queue/repeat precedence and document remaining YouTube stream startup and unmeasured audio capacity.
- Preserve full textual tool results through shell capture, repository inspection, plugin reads/diffs, web reads, backend logs, and follow-up rounds. Retire shell command/output size caps and pass large scripts over stdin. Provider context windows, Discord payload limits, and sandbox resource boundaries still apply.
- Share the site route contract across runtime and tool guidance. Resolve frontend endpoints against the same-origin site API mount so nested pages work; reject literal public mounts in Python route declarations before overwriting source.
- Keep app-action options out of stored user text, apply shared response/search defaults once, and clean legacy prompt wrappers without rewriting stored source material.
- Record every send_message chunk under its real Discord message ID; compact legacy tool/synthetic echoes while retaining intentional repeated sends, failures and cross-channel receipts.
- Deduplicate signed media URLs in generated context, emit one historical timestamp, reference retained reply parents by message ID, and use budgeted speaker mappings after the cacheable transcript.
- Play the video from YouTube watch/Mix links containing list=; keep explicit playlist-only links supported. Make /music status report current playback, pause state, channel, position, volume, repeat and queue length, including idle/offline status.
- Keep the audio bytes on app-command replies when the bot cannot post in that server. A refused channel upload is rewound before the interaction follow-up, and an empty TTS attachment is removed.
- Add a native AI DJ plugin with shared guild music queues, on-demand voice context, permission-checked playback, slash commands and Now Playing buttons.
- Stream YouTube videos, Music links and playlists through pinned DAVE-compatible Lavalink 4.2.2 / Lavalink.py 5.11.0 / YouTube Source 1.18.2. Provide private authenticated Docker audio deployment, reconnect recovery and idle cleanup.
- Accept direct public audio/video reference URLs in TTS without requiring message attachments. Support `reference_audio_url` and URLs in `reference`; preserve SSRF and redirect protections, remove local audio byte/duration caps and send the full reference for provider validation.
- Keep provider model-awareness routing compatible with providers that do not expose a model field.

## 0.1.13 — 2026-10-08

Install with `--version v0.1.13`. Release assets include source, installers, checksums and the versioned container image digest.

- Let Maxwell inspect, change and reset personal and authorized server settings through conversation, sharing storage with Discord /config and the dashboard. Keep global controls limited to configured application owners.
- Add requester-bound buttons for the existing private configuration and AI connection forms; keys never enter conversational tool arguments. Recheck user, server context and permissions on each action and menu click.
- Teach Maxwell to use live settings, tools, usage and running revision data when explaining its own capabilities; confirm changes only after saving.
- Replace the external provider usage URL with a caller-only `usage` tool that reads Maxwell's local message allowance, reports used/remaining percentages and rolling-window recovery, and recognizes unlimited accounts.
- Add a Discord-login web dashboard for personal reply settings, encrypted AI connections, and servers owned or managed by the signed-in user.
- Put language, answer length and visibility directly on the first `/config` screen, with an optional dashboard link.
- Share settings across Discord and the web, recheck server permissions on every dashboard read/save, and keep dashboard sessions separate from operator access.
- Lock scoped settings writes to preserve other users and servers, reload web ticket changes live, and document OAuth / dedicated-host Caddy setup.

## 0.1.12 — 2026-10-08

Install with `--version v0.1.12`. Release assets include source, installers,
checksums, and the versioned container image digest.

- Rebuild `/config` around a button-based home, direct settings screens,
  Back/Close navigation and separate personal, server and bot-owner tabs.
  Reply visibility and detail are editable together; language has presets
  and a custom form. Existing personal preferences survive the upgrade.
- Replace the five-field BYOK form with a guided provider connection using
  an API key and model name, plus a URL only for custom providers. Keep model
  capabilities, reasoning and response limits in Advanced. Show the active
  connection separately from setup selection, preserve saved keys/settings
  during edits, and confirm before removing a connection.
- Explain OpenAI API billing and app-request scope; show actionable, redacted
  connection-test failures. Acknowledge before storage work, cache redacted
  status for immediate form opening, and reject stale or closed forms.
- Make selected server tool groups mean allowed, use Discord's full channel
  picker instead of truncating it to 24 channels, and remove retired message
  allowance controls from the settings UI. Keep current permission checks.
- Add regression journeys for connections, preservation, confirmation,
  permissions, stale forms, provider failures, large servers and Discord
  component limits.

- Recreate the Maxwell container on installer updates even when the image and
  Compose configuration are unchanged, stopping tasks from older imported code.
  Document the separate Dev restart required after updating its checkout.
- Store tool-call, chess, and autonomous-message history under its originating
  guild so future server prompts include the recorded actions (#62).
- Read autonomy history with a channel-scoped requester, only after successfully
  accessing that channel's Discord history (#63).
- Retire finished chess games silently after the idle window, preserving
  cancellation notices for abandoned games and persisting lazy expiry (#61).
- Check existing version tags before the release build or publication, skip
  versions owned by another commit, and serialize release runs so workflow edits
  cannot overwrite a published version's container image (#64).

## 0.1.11 — 2026-10-06

Install with `--version v0.1.11`. This release groups all changes since
0.1.10. Assets include source, installers, checksums, and the container digest.

- Publish validated version bumps on `main` through the release workflow,
  retaining tag-triggered releases and publishing only the current changelog section.

- Remove global live-reply and inference admission caps, provider/shared HTTP
  connection caps, and the shared tool-dispatch budgets. Independent channels
  and servers start concurrently for primary and fallback models. Ignore old
  `ai_concurrency` and `MAX_PENDING_REPLY_REQUESTS` settings, remove per-channel
  admission caps and message quotas, retain conversation ordering and resource-specific
  containment, and track active inference calls.
- Replace live RAG with scoped SQLite conversation history. Remove vector,
  entity/graph and shared-context retrieval, embedding requests/recovery workers,
  and NumPy from runtime dependencies. Preserve the existing database and archived
  records for upgrades/export; old controls cannot restore retrieval.
- Refresh matching PR tracking refs after force pushes/rebases (#57).
- Deliver generated images through request-local attachment handles without
  public hosting or shell access; advertise public URLs only when configured
  and fail hosting tools clearly when no base URL is set (#58).
- Put isolated Git snapshots/clones on disk, share or reflink sanitized existing
  objects, reuse a private disk cache across separate mounts, avoid rewriting
  unchanged packs, and enforce the 4 GiB object limit
  with a clear error instead of exhausting tmpfs memory (#59).
- Keep guild emojis/stickers and reaction snapshots after the transcript,
  use the same history window for short and long requests, and trim oversized
  histories in message chunks. Sort authorized tool catalogs and schemas so
  registry reloads preserve their prefix. Preserve provider-reported cache
  reads/writes in request-local usage, timings and logs; show cache reads and
  the input hit ratio in `/debug`, distinguishing missing metrics from zero.
- Remove REM, context fact extraction, automatic memory summaries, delegated
  background workers, scheduled GitHub maintenance and automatic code repair.
  Remove their API routes, commands, settings and auxiliary model configuration;
  saved settings cannot reactivate them. Keep scoped recent history and the
  separately opt-in conversational autonomy feature.
- Consolidate Discord and tool instructions, keep personality limited to style,
  require authenticated permission context, and distinguish reply drafting from
  external actions. Defer terminal replies until action results have been read,
  return confirmation for state changes, and suppress duplicate replies in a batch.

## 0.1.10 — 2026-10-06

Install with `--version v0.1.10`. Release assets include source, installers,
checksums, and the versioned container image digest.

- Default self-hosted installs to unlimited messages without legal DMs,
  premium discovery, or the public hosted runtime's retired-tool restrictions.
  Existing operator settings and owner/Discord authorization remain respected.
- Hide website, email, HD image, embedding, and shell integrations until they
  are configured. Keep autonomy/REM opt-in and generated sites permanent by
  default. Support `--with-shell` through both installer handoffs.
- Consolidate registration across 16 bundled plugins and lazily import tool
  implementations. Validate plugin manifest versions, honor contained Python
  entrypoints, and check feature/package dependencies before setup.
- Preserve commands registered by other plugins, prevent disabled premium
  commands from being restored, and honor the configured plugin data directory.
- Enable Discord reply-author notifications by default while suppressing
  mentions in generated text. Keep explicit quiet replies and deleted-parent
  delivery fallbacks working.

- Rewind consumed Discord attachments before fallback channel delivery, preserving
  the complete upload when a reply's parent disappears or reply state is missing
  (#54).
- Use `commit_message` for GitHub commits so tool dispatch preserves commit text
  instead of colliding with the Discord message context (#55).
- Isolate credentialed Git in a private metadata snapshot, ignore workspace
  hooks/configuration/helpers, pin GitHub remotes, and pass authentication over
  stdin rather than Docker arguments or environment (#56). Use Git-compatible
  HTTP Basic authentication for checkout, fetch, and push.

## 0.1.9 — 2026-10-04

Install with `--version v0.1.9`. `main` remains a development snapshot. Release assets include source, installers, checksums, and the versioned container image digest.

- Serialize GitHub token logout with OAuth writes across processes. Require
  explicit repository opt-in for custom commands and Git operations that can run
  hooks or filters; built-in inspection uses an isolated read-only snapshot.
- Move prompt construction, output cleanup, provider protocols, and scoped memory
  policy into shared modules with explicit interfaces and compatible imports.
- Preserve async cleanup during repeated cancellation, keep admission bounded,
  and isolate unrelated requests during interruption and shutdown.
- Make plugin setup and reload transactional, retaining core registries and
  removing registrations and resources belonging to failed or retired plugins.
- Deduplicate memory by provenance and migrate stored hashes atomically while
  preserving row IDs, metadata, and embeddings.
- Expand regression coverage for malformed provider streams, lifecycle failures,
  scoped memory, prompt construction, and visible output. Add `make check` and
  an 80% shared-core line/branch coverage gate to CI.

## 0.1.8 — 2026-10-04

Install with `--version v0.1.8`. `main` remains a development snapshot. Release assets include source, installers, checksums, and the versioned container image digest.

- The model still decides when to search. Prompts now cover changing facts, the current date, reading the source, and treating older web memories as historical.
- `web_search` tries SearXNG when `SEARXNG_URL` is set, then Tavily when `TAVILY_API_KEY` is set, then the keyless ddgs fallback. ddgs ships with the core install. A failed or empty provider falls back inside the same deadline, and useful partial results return without filling every slot.
- Identical in-flight queries share one retrieval. Workers, queues, and caches are bounded, and shutdown does not abandon a search that is already running.
- The model can request `freshness` of live, recent (two minutes), or stable (thirty minutes), and a publication `time_range` of day, week, month, or year.
- `fetch_url` keeps the requested HTML section, bounds redirect and fallback time, and strips credentials on cross-origin redirects.
- Optional SearXNG is `docker compose -f docker-compose.search.yml up -d` after `SEARXNG_SECRET` and `SEARXNG_URL` are set. See [web search configuration](docs/WEB_SEARCH.md).
- A link unfurl that replaces the live message no longer drops `reply()`. `send_media`, `send_file`, `send_meme`, and the final text reply post through the channel when reply is missing.

## 0.1.7 — 2026-10-03

Install with `--version v0.1.7`. `main` remains a development snapshot. Release assets include source, installers, checksums, and the versioned container image digest.

- Ask Maxwell responds directly to the selected message without a popup form, using saved reply preferences. Rewrite / Translate retains its request form.
- `image_generator` and `hd_image` return generated media to the model for inspection without posting to Discord. The model decides whether to send it, use it in a site, regenerate, or reply normally; image MIME types and full-resolution reusable files are preserved.
- A same-user interrupt releases its slot in the reply queue, so one busy channel cannot fill the process-wide cap.
- Purge confirmation deletes the selected messages on discord.py 2.7.
- Moderation requires the asker to outrank the target. Role edits and channel overwrites cannot grant permissions the asker lacks. Renaming or archiving a thread requires Manage Threads unless the asker owns that thread.
- AFK timeout must be a Discord-legal value. AFK, system, and voice-move channels must belong to the same server.
- A reminder whose channel is gone, or that keeps failing to send, is retired.
- Automatic mailbox context omits the sender, subject, and snippet until a tool reads the message and marks the turn untrusted.
- `usage` is operator-only and returns quota lines, not the raw upstream body.
- Plugin archives unpack into a fresh directory, so a zip named `...zip` cannot delete `data/`.
- Cookies from a proxied site stay on that site's path and cannot set a shared Domain.
- Public address checks reject multicast, deprecated site-local, and NAT64 addresses.

## 0.1.6 — 2026-10-03

Install with `--version v0.1.6`. `main` remains a development snapshot. Release assets include source, installers, checksums, and the versioned container image digest.

- Recover stale Discord attachment URLs through the source message or bounded channel history; preserve signed URL parameters and resolve accessible Discord message links to their media.
- Preserve JPEG and other image MIME types from media tools through provider follow-ups, and apply checked redirects and size limits to attachment fallback downloads.
- Merge live history chronologically, honor current message edits, preserve all selected history slots, and bound history reads while retaining partial results.
- Retry personal app requests with their live interaction adapter, recheck ignored users before queued execution, and keep interaction IDs out of gateway replay cursors.
- Execute side effects and visible replies in the model's declared order; overlap only adjacent tools explicitly marked read-only.
- Reach all configured provider routes and explain when media could not be delivered to a text-only fallback.
- Restrict the operator mailbox to operators, include automatic mailbox context only in private operator conversations, and track announced notices separately for concurrent requests.

See [the pipeline audit](docs/PIPELINE_AUDIT_2026-10-03.md) for root causes, regression coverage, and verification limits.

## 0.1.5 — 2026-10-03

Install with `--version v0.1.5`. `main` remains a development snapshot. Release assets include source, installers, checksums, and the versioned container image digest.

### Discord and revision history

- `/maxwell` uses normal text and brief replies by default; saved and explicit detail preferences still apply.
- Ask Maxwell opens a prompt form with the same actions, detail, visibility, and language as slash requests. Rewrite / Translate adds another entry point; quick message actions share the request defaults.
- DM app requests include available participants, richer message payloads, reply chains, and permitted history, including private DM requests. Missing history is stated explicitly.
- Maxwell can read its startup revision and changelog, recent GitHub commits, and changed-file summaries without assuming upstream changes are deployed.
- Reply visibility, responsive settings controls, selected-message context, and channel history up to 1,000 messages are supported.

### Generated sites

- Re-enabled `site_server` in the sites plugin and public dispatcher for real custom APIs, authentication, WebSockets, and server-side secrets. The `backend=true` flag remains the simple built-in KV API, not a custom server.
- New apps use the shared Python 3.12 + FastAPI/Uvicorn stack with one worker, no reload, and SQLite under `/data`. Existing Flask applications, source, databases, and secrets are preserved.
- Backend source, logs, environment, and lifecycle are owner/admin-only; private requests cannot mutate a public backend.
- Required host setup: `sudo bash scripts/setup_site_host.sh`, plus the Compose policy mount. The site pool is capped at 2 CPUs / 4 GiB total, each backend at 256 MiB / 0.5 CPU, and 64 backends maximum. Existing containers must be restarted into the protected pool without deleting their persisted data.
- Custom backend code runs as an unprivileged user under gVisor, with read-only source, private persistent data, no capabilities, no swap, bounded temporary storage, and rotated logs. Model calls reuse the trusted runtime image rather than building per-site images.
- The public API proxy limits active work to 32 connections per site and 128 globally, including WebSockets and SSE. Busy requests receive HTTP 503 instead of queuing without bounds.

## 0.1.4 — 2026-10-01

Install with `--version v0.1.4`. `main` remains a development snapshot. Release assets include source, installers, checksums, and the versioned container image digest.

### Search

- Maxwell does not run `web_search` before answering, and it does not append a Search references list. A lookup still happens when you ask for one, or through `/maxwell web=search`. `web=off` still disables web tools.

## 0.1.3 — 2026-10-01

Install with `--version v0.1.3`. `main` remains a development snapshot. Release assets include source, installers, checksums, and the versioned container image digest.

### Shell

- Shell guests resolve names through `1.1.1.1` and `8.8.8.8`. Docker's `127.0.0.11` stub does not answer on the gVisor sandbox network.

## 0.1.2 — 2026-10-01

Install with `--version v0.1.2`. `main` remains a development snapshot. Release assets include source, installers, checksums, and the versioned container image digest.

### Discord

- `send_media` names uploads from the URL path, the response type, and the file bytes. A QR link whose query contains `https://z3ki.dev` is uploaded as `.png`, so Discord renders it.
- An in-flight turn keeps running when the same person sends another message that does not mention, ping, or reply to Maxwell.

### Shell

- `scripts/setup_shell_host.sh` installs gVisor `runsc`, the cgroup, and the egress firewall in one step. `install.sh --with-shell` runs it. The default install still leaves shell disabled.
- The shell bridge is `br-maxwell-sh`. A longer name is rejected by Linux before the network exists.
- When Docker's storage driver cannot enforce a per-container size limit, the script moves only `overlay2` onto XFS with project quotas. Existing containers stay on the default runtime.
- The sandbox image is built from `docker/Dockerfile`.

### Providers and memory

- Gemini tool-call signatures are kept on the follow-up request, so a tool turn stays on the primary model instead of falling over to the backup.
- Recalled embeddings are writable. Search no longer fails with `output array is read-only` and drops long-term memory.
- Reminder delivery backs off for 15 minutes when a channel is gone, instead of fetching it every few seconds.

External Discord, provider, mail, and browser integrations remain dependent on the operator's configuration. Passing local checks is not a claim that every external integration is production-validated.

## 0.1.1 — 2026-10-01

Install with `--version v0.1.1`. `main` remains a development snapshot. Release assets include source, installers, checksums, and the versioned container image digest.

### Providers

- Chat calls go through independent OpenAI-compatible clients and a provider router. `AI_API_URL`, `AI_MODEL`, and `AI_API_KEY` stay the primary settings. Existing `OLLAMA_*` names and the `OllamaProvider` import still work.
- Each result carries its own content, tools, usage, and timing. Tool dispatch no longer reads shared provider leftovers from the previous call.
- Bring-your-own-key requests require verified HTTPS, public addresses, no redirects, isolated credentials, and a total deadline.
- `send_message` no longer posts its own progress line. The reply is the update.

### Discord

- Application-owner diagnostics in `/config` send the redacted embed and JSON export. Those clicks no longer fail with `TypeError`.
- The message-allowance form uses a label Discord accepts.
- Web-search answers keep numbered citations, including clickable links in plaintext and `send_message` replies. Citations stay with the request that produced them.
- Memory no longer stores raw media payloads. Attachments still reach the model on the tool follow-up.

External Discord, provider, mail, and browser integrations remain dependent on the operator's configuration. Passing local checks is not a claim that every external integration is production-validated.

## 0.1.0 — 2026-09-30

Initial versioned release. Install with `--version v0.1.0`; `main` remains a development snapshot. Release assets include source, installers, checksums, and the versioned container image digest.

### Installation and deployment

- Both installers support exact release tags (`--version`) and full commit IDs (`--ref`), resolve the revision once, and hand off to the installer from that same commit.
- Failed or incomplete downloads do not replace an existing installation. Updates refuse tracked local changes and retain configuration, memory, and generated sites.
- Runtime images and detached release checkouts can start without a moving `main` branch. Explicit container commands support diagnostics without starting another bot.
- Matching semantic-version tags run checks, build and smoke the Docker image, and publish source, installers, checksums, and a versioned GHCR image.
- Primary `AI_API_URL`, `AI_MODEL`, and `AI_API_KEY` settings work directly; an explicitly blank friendly key clears a legacy key.
- Local credentials and coding-agent configuration are excluded from Docker build context.

### Reliability and prompt efficiency

- Fragmented provider JSON is accumulated within its size limit. Invalid/error/truncated SSE responses are not accepted as completed answers.
- Learned output limits and required temperatures are isolated by endpoint and effective model; small output caps can be repaired without limiting fallback models.
- Nonfinite usage and cost fields do not corrupt accounting.
- The authenticated status API recognizes live bot children of its Docker supervisor instead of incorrectly reporting Docker deployments offline.
- Prompt budgeting preserves system instructions, live input, and native tool-call records. Complete historical transcript blocks are the expendable tier.
- Conditional tool guidance replaces duplicated always-on instructions, follows the requesting user/server's plugin access, and places reusable instructions before volatile requester context.
- Background-worker briefs follow stable instructions and use a distinct final-text delivery contract.
- REM limits the complete serialized short-term slice to 120,000 characters without dropping event identities; metadata-only overflow fails without consuming the slice.
- Explicit zero memory-tier caps are honored instead of allocating an uncapped transcript.

### Voice removal

- Removed voice-channel joining/listening, DM call answering, speech generation, tools, prompts, admin controls, and dedicated dependencies.
- Audio attachments remain supported as model input. Voice moderation of other members is unchanged.

### Discord request preferences

- `/maxwell` replies are public by default; saved private visibility and channel-context limits are honored unless explicit command options override them.
- `/config` opens privately with an overview, current selections, explanations, immediate-save feedback, reset controls, and Close.
- Preference reads reuse unchanged files while detecting external updates. Unreadable preferences fail closed to private replies without channel context; writes refuse to overwrite corrupt files.

### Public site

- The public site is a product landing page, separate from operator APIs. Hosted premium plans are not available in this release.
- Guide, contact, terms, and privacy pages share responsive styles and the Maxwell icon; the Caddy example explicitly allows these public routes and assets without exposing operator controls.
- Removed the browser admin dashboard, its static proxy routes, and Discord OAuth login/session flow. Discord `/config` and the authenticated Basic operator API remain available.

External Discord, provider, mail, and browser integrations remain dependent on the operator's configuration. Passing local checks is not a claim that every external integration is production-validated.

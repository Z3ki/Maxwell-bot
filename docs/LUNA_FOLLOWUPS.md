# GPT-6 Luna and optional Discord follow-ups

## Main provider

The normal OpenAI-compatible provider supports [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna) independently of optional follow-ups. To select it, set these in the private runtime environment and supply a separate project credential as `AI_API_KEY`.

```dotenv
AI_BASE_URL=https://api.openai.com/v1
AI_MODEL=gpt-6-luna
AI_DISABLE_REASONING=true
AI_REASONING_EFFORT=none
```

For low reasoning on tool-free requests set `AI_DISABLE_REASONING=false` and `AI_REASONING_EFFORT=low`. Maxwell uses Chat Completions here. When functions are supplied, Luna requires `reasoning_effort=none`. Off maps to none. Only the official endpoint and exact model use this payload. Premium routing, BYOK, tool authorization and usage accounting stay on the existing direct request path. Setting a main model or key alone never enables follow-ups.

## Operator pilot

The default mode is off. There is no migration, background worker or dependency on retired watch settings. Keep this off unless the guild administrator and participant have explicitly agreed to the channel, external processing and visibility described below. Shadow mode also sends text to OpenAI and incurs cost.

1. In the [OpenAI API platform](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform), create a dedicated project and project key. Check model access, restrict endpoint permissions to Decisions and, for live mode, Responses. Set project alerts and a small monthly key limit where available. Verify any grant separately. Never put a key in chat, Git or a dashboard field intended for BYOK.
2. Supply that key only as `MAXWELL_FOLLOWUP_KEY` via a secret manager or a private, untracked runtime environment file. No fallback to the main provider, personal keys or other endpoints exists.
3. Set the following variables and restart the bot when ready. Replace the scope placeholder with numeric Discord IDs. For multiple enrollments use comma-separated triples without whitespace. Threads require their own ID instead of the parent channel ID.

```dotenv
MAXWELL_FOLLOWUP_MODE=shadow
MAXWELL_FOLLOWUP_SCOPES=GUILD_ID:CHANNEL_ID:USER_ID
MAXWELL_FOLLOWUP_THRESHOLD=0.95
MAXWELL_FOLLOWUP_HOURLY=30
MAXWELL_FOLLOWUP_EFFORT=none
```

4. Require an explicit saved tracking On choice with current optional history consent, public visibility, context above zero, history permission and enabled memory. Users with a personal provider, exhausted quotas or unavailable settings are excluded. Existing direct and private requests continue as before.
5. Review the content-free `followup` and `optional predicate=reply` logs for requests, tokens and positive decisions. Compare outcomes against consented test examples before allowing posts. The [Decisions predicate](https://developers.openai.com/api/docs/guides/decisions) returns a model estimate. The default threshold is conservative and has no measured accuracy for your guild. Tune within 0.80–1.00. Refusals, invalid probabilities, timeouts and errors stay quiet. The decider interface allows another implementation later. Only OpenAI is implemented.
6. Use `live` only when ready for public replies. Set mode to `off` and restart to disable and clear all windows. Removing an enrollment requires a restart. Withdrawing history consent blocks further evaluation and delivery on the next permission check.

## What runs

A fresh guild ping or resolved reply to Maxwell can start one conversation in that room. Only a successfully delivered direct turn with confirmed normal text or an in-channel `send_message` qualifies. DMs, interactions, bot/webhook messages, failures and tool-only actions cannot start one. A new ping follows normal routing immediately. Another human's line, a reference to someone else, a relevant edit or deletion, or expiry closes the window. No channel polling, additional Discord history reads, durable optional work or global memory are used. Existing gateway journaling and user-selected history retention still apply.

For 60 seconds after confirmed text, only the same participant's fresh, short text can be considered. The payload contains up to 800 characters from the latest visible answer chunk and up to three new lines of at most 500 characters each. No files, user profiles or channel history are added. Inline names, identifiers and other text present in those messages may be included. The bot waits 850 ms for bursts, tries at most two decisions five seconds apart and allows at most one optional reply. Idle rooms make zero calls. Pending direct markers expire after two minutes. At most 128 rooms are retained.

A decision has a two-second timeout. Live generation uses Responses with `store=false`, no tools, 320 output tokens, a six-second timeout and effort `none` (alias `off`) or `low`. API data handling remains subject to the project's provider policies. Delivery uses the soft queue, disables mentions and skips slow or stale sends. Optional sends do not renew the window or retry. A Discord send already in transit cannot be recalled.

The rolling hourly limit (1–300) counts both kinds of API request, including failures. It is per bot process and resets on restart. It is independent of direct requests and provides no dollar guarantee. Optional calls use this operator budget and never debit a user's message quota. The free/premium usage display is unchanged.

Run offline tests with `python -m pytest -W error::RuntimeWarning tests/test_luna_followups.py`.

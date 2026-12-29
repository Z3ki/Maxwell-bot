# Maxwell request efficiency

Start with the default configuration. The transcript, provider snapshot, image, worker, JSON and retry improvements are automatic. Tool hints are a separate experiment and **default to off**. For an enrolled pilot, start with local rules. Use paid classification only when a representative sample justifies its extra latency and cost.

## Where requests go

| Path | What changes | What stays in place |
| --- | --- | --- |
| Discord mention, DM and Ask Maxwell | An edit that arrives during preparation reuses the refreshed prompt. An identical cached image already present in the current turn is omitted. | Current uploads including repeated files, selected history, revision checks, user preferences, quota, delivery and retry policy |
| Conversation history | Flatten rows once and compute speaker costs once per speaker. | Speaker IDs, reaction notes, links, references, chronological trimming and budget. Older scoped recall remains a local text search. No paid ranking. |
| Chat and fallback | Copy plain string rows without recursive traversal. Preserve independent snapshots on every attempt. Luna skips an identical retry when a host rejects effort `none` and retains its output cap. | Provider credentials, model, BYOK isolation, streamed callbacks, cancellation and timeout boundaries. Other hosts can still learn their compatibility settings. |
| Web retrieval | Pack successful JSON results before the existing text cap. The same cap can contain more evidence. | Parsed values, URLs, citations, authorization, malformed input fallback and non-JSON formatting |
| Worker jobs | Skip summarizing an empty prefix when only one oversized tool batch exists. Reclaim unused summary space if the first fit fails. | Tool pairing, truncation markers, output reserve, multi-round checkpoints and permission checks. A real summary or substantive worker answer still needs generation. |
| Tool discovery | Optional first-round schema hint, described below. | The full authorized lazy catalog and regular dispatcher. Loading a schema grants no permissions and executes nothing. |
| Optional channel follow-ups | The same provider-neutral predicate contract, validated probability and rolling counter helper are shared. | [Follow-up enrollment](LUNA_FOLLOWUPS.md), prompt, separate key and independent budget. No channel polling. |

No distinct full-generation classifier turned up in the ordinary message path. Local rules already cover addressing, moderation permissions, eligible tools and workers, quota, return contracts and visible-send guards. A paid decision cannot safely take over any of those checks. Fresh article retrieval, requested media generation, worker results, provider connection tests and answers need their original workflows. No new premium route or stronger model is selected.

The stable identity and protocol, chronological transcript with absolute timestamps, and deterministic tool order stay in place. Volatile requester context stays near the live request. A hint appends one schema to the first request only. This preserves the common tool list but a provider may still cache less after that change. No provider-specific cache control is sent to other hosts. Compare reported cached and written tokens per route. Neither number should be added to total input.

## Offline measurements

These are small synthetic fixtures, not production averages. The gateway test enters through `on_message`, runs the reply queue, normal tool protocol and delivery, and mocks model selection and external actions. One authorized lookup, one quota charge and one visible reply were the same in both paths. A hit assumes the model uses the offered schema immediately. A model can still choose to call `load_tools`.

The round benchmark uses the production prompt builder, selected bundled plugins, two history rows, a non-admin guild member, native schemas and the Luna Chat Completions payload builder. It fixes the time, tool calls, results and final send. Input counts cover compact JSON including the envelope and tools. Output counts cover synthetic assistant tool-call objects. Counts use **o200k_base as a proxy**. Provider tokenization, hidden framing, reasoning, caching and output length can differ.

| Scenario | Chat calls | Chat input | Chat output | Decision calls / input | USD per 1,000 identical requests |
| --- | ---: | ---: | ---: | ---: | ---: |
| List channels, lazy | 3 | 20,651 | 125 | 0 / 0 | 2.1276 |
| List channels, rule hit | 2 | 13,648 | 82 | 0 / 0 | 1.4058 |
| Queue question, lazy | 3 | 20,808 | 126 | 0 / 0 | 2.1438 |
| Queue question, rule hit | 2 | 13,732 | 83 | 0 / 0 | 1.4147 |
| Queue question, positive predicate hit | 2 | 13,732 | 83 | 1 / 89 | 1.4236 |
| Music candidate needing no lookup, baseline | 1 | 6,723 | 43 | 0 / 0 | 0.6938 |
| Same, unused local hint | 1 | 6,946 | 43 | 0 / 0 | 0.7161 |
| Same, correct negative predicate | 1 | 6,723 | 43 | 1 / 89 | 0.7027 |

For the last three rows the script holds the prompt and final message fixed to isolate the price of an unused schema. The queue fixture falls from 98,702 to 65,179 serialized chat input bytes on a hit. A predicate adds 404 bytes. The table assumes standard [Luna pricing](https://developers.openai.com/api/docs/models/gpt-6-luna) of $0.10/M uncached input and $0.50/M output, with [Decisions](https://developers.openai.com/api/docs/guides/decisions) at $0.10/M uncached input and no output charge. Cache reads cost $0.01/M and writes $0.125/M. Regional, long-context and other service premiums, grant credits and external tool costs are excluded.

### When a predicate pays for itself

Use uncached input tokens as the unit and count each output token as five input tokens. In this music fixture a useful hint saves 7,291 units, an unused schema costs 223 and a decision costs 89. Let `f` be the fraction of eligible candidates where offering the schema would save an entire round, `r` the prediction recall on those cases, and `b` the false-positive rate on the rest.

- Local hints beat lazy loading when `7291 f > 223 (1 − f)`, about 3% useful hits.
- Paid hints beat lazy loading when `7291 f r > 89 + 223 (1 − f) b`.
- Paid hints beat local hints only when `223 (1 − f) (1 − b) > 89 + 7291 f (1 − r)`.

For illustration only, at 8% useful candidates, 90% recall and 10% false positives, local hints save about $0.038 per 1,000 candidates and paid hints save $0.042. At 40% useful candidates with the same accuracy, local hints win by about $0.026 per 1,000. If every changed input token were a cache read, avoiding an unused schema would save only 22.3 units, below the 89-unit uncached decision. Losing a cached prefix can erase savings altogether. Shadow mode always adds cost. Do not extrapolate this example to all traffic or treat the threshold as measured accuracy.

### Other fixtures

- A cached 64 KiB image referenced in a Discord reply appeared twice before and once after, reducing base64 characters from 174,768 to 87,384. This is transport size. Image billing depends on the provider. With zero, one and two preparation edits, prompt builds fell from 1/3/4 to 1/2/3. Every case still delivered the latest request once.
- The 20-row UTF-8 JSON fixture in `tests/test_fetch_url.py` fell from 4,421 to 2,833 characters. Its serialized tool row fell from 1,773 to 1,105 proxy tokens, about $0.067 per 1,000 uncached inclusions. A previously clipped source can instead use the extra space for more data.
- A 30,000-character worker budget, 14,000-character command and roughly 20,000-character result took three model calls before and two after, saving about 2,700 serialized message characters and the empty checkpoint's output. No tool was replayed.
- Python 3.12 median transcript CPU across 100 iterations at 50/250/1,000 rows was 0.666/3.180/12.659 ms before and 0.547/2.312/9.747 ms after on one host. All three output hashes matched the base revision. Three copies of a separate 24-row text fixture took about 107 µs before and 28 µs after. Local CPU time excludes network latency.

To reproduce, use the same interpreter and machine and run the following from the repository root. Run the transcript script against both checkouts by copying the script to the base checkout's scripts directory. The round script emits bytes without tokenizer dependencies. For proxy tokens, optionally install `tiktoken` in a separate development environment and point `TIKTOKEN_CACHE_DIR` to a populated o200k_base cache. The report disables network access and clears inherited credentials.

```sh
python scripts/prompt_size_report.py
python scripts/benchmark_tool_rounds.py
python scripts/benchmark_transcript.py --iterations 100
python -m pytest -W error::RuntimeWarning tests/test_tool_hints.py tests/test_luna_followups.py tests/test_media_refresh_cost.py tests/test_worker_compaction.py tests/test_fetch_url.py tests/unit/test_transcript_rendering.py
```

## Optional pilot

1. Keep `MAXWELL_TOOL_HINTS_MODE=off` for unchanged lazy tool selection. The main provider must already use the [official Luna configuration](LUNA_FOLLOWUPS.md) with native lazy tools and no chat fallback. No credential or storage migration is needed to stay off.
2. Obtain explicit agreement from the guild administrator and the participant for the mode and any external processing. Set exact numeric triples, comma-separated with no spaces. Threads need their own ID. Start with the following private runtime settings and restart the bot.

```dotenv
MAXWELL_TOOL_HINTS_MODE=rules
MAXWELL_TOOL_HINTS_SCOPES=GUILD_ID:CHANNEL_ID:USER_ID
MAXWELL_TOOL_HINTS_THRESHOLD=0.95
MAXWELL_TOOL_HINTS_HOURLY=20
```

3. `rules` never contacts Decisions. It can append one already-authorized schema for a short English list request, playback lookup or music candidate. Unrelated requests keep lazy loading. This pilot requires public guild requests with explicit tracking On, current optional history consent, enabled memory, nonzero context and history access. DMs, private or context-menu requests, edits, replies, workers, BYOK, other model routes and attached media are excluded.
4. For paid evaluation only, create a [dedicated OpenAI API project](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform) later. Verify grant eligibility and Luna access, restrict a separate project key to Decisions where available, and configure spending alerts and limits. Store it as `MAXWELL_TOOL_HINTS_KEY` in a secret manager or untracked private runtime environment. Never paste a key into Discord or commit it. There is no inheritance from main, follow-up, worker or personal keys.
5. `shadow` observes the first native tool request without changing schemas. An unfinished prediction is cancelled when the direct generation finishes. Cancellation can still incur cost. In `on`, exact lookups use rules first. Only a remaining music candidate can make a paid call. OpenAI receives the normalized question, up to 18 words from a fixed vocabulary and at most 120 characters after addressing is removed. No conversation, IDs, attachments, tool results or credentials are included in evidence. The predicate has no tools or actions. Only the OpenAI adapter is implemented.
6. Inspect `tool_hint` and `optional predicate=playback` events. The former includes outcomes and whether the first response requested only the predicted schema via `load_tools` or used it directly. A request for the schema is only a proxy for a potentially avoidable round. Compare total chat tokens, cache reads/writes, latency, retries and answer quality across opt-in runs. The latter reports request success, duration and token counts without content. Missing usage is unknown. Keep paid mode disabled if evidence is inconclusive.
7. The probability threshold accepts 0.90–1.00. One paid attempt may run at a time. The rolling hourly cap accepts 1–120 per process and counts failures. The cap resets on restart and is separate from follow-up and user budgets. Optional work times out after 750 ms. Missing keys, skipped, uncertain, invalid, stale, over-budget and failed decisions leave standard lazy loading available. Direct requests are charged once under their existing rules. Switch to `off` and restart to disable the pilot.

No live model quality, paid usage, cache hit rate or Discord deployment was tested by these fixtures.

# Production readiness checklist

This is an operator runbook for a release candidate, not a certification, a
permission to deploy, or a replacement for `release-readiness.json`. A hosted
Maxwell installation needs live configuration and deployment evidence in
addition to the automated tests.

## 1. Candidate and local checks

- Review a pull request against `dev` before promotion to `main`. Confirm which
  commit is running, not just the version string. An existing tag is immutable.
- Run `make check PYTHON=.venv/bin/python` after installing the dependencies in
  the virtual environment. CI also builds the container, tests the audio node,
  and exercises recent history and request admission under synthetic load.
- Run `python scripts/check_release_readiness.py`. If it reports blockers, do
  not publish a release or mark the evidence complete without verification.
- A dependency audit currently has a documented, narrowly scoped Pillow
  exception in CI for CVE-2026-137940. Re-check upstream before shipping; remove
  the exception when a fixed dependency is available. A green audit does not
  imply the absence of vulnerabilities.

## 2. Isolated staging

Follow [DEV_DOCKER.md](DEV_DOCKER.md). Use a different official Discord bot,
restricted test guilds, separate data volumes, and separate provider credentials
with conservative provider-side spending and rate limits. Do not copy the live
bot's token or private data into staging. `make statusdev` and `make logsdev`
show service status; `docker compose exec maxwell python3 doctor.py` checks local
prerequisites in a production checkout, and `--probe` checks model-list endpoint
reachability, not actual model generation. Docker health reports the bot
process's presence, not Discord connection or provider readiness.

Exercise these through the same user-facing entry points that customers use:

| Area | Staging observation needed |
| --- | --- |
| Chat | Send an ordinary prompt in DM and a test guild; check public/private replies and `/cancel`. |
| Context | Ask from a reply/thread and a second user's account; verify the second account cannot retrieve private messages. |
| Search | Ask for a current fact; open a cited result and verify the answer uses it. |
| Provider | Compare primary and fallback; simulate timeout, 429, malformed response and recovery using a local fixture. Test actual configured provider separately with a small bounded request. |
| Quotas | Observe free/manual Premium allowances, cancellation, failures, and privacy deletion without leaking exact personal grants in another user's response. |
| Permissions | Confirm ordinary users cannot run owner tools, edit another guild, or access operator endpoints. |
| Dashboard | Test private `/dashboard`, expired/reused sign-in, save/reopen, logout, and admin vs member access. Configure dedicated HTTPS OAuth origin for public deployment; do not serve untrusted generated pages there. |
| Media and optional plugins | Enable only intended capabilities; exercise each enabled feature and confirm disabled ones fail gracefully. |
| Recovery | With a test request in progress, restart Dev and confirm the interruption is reported without duplicate external actions. |

Use synthetic content and disposable accounts in tests. Record screenshots or
redacted logs, the candidate SHA, time, test procedure, expected and observed
results in an operator-controlled location. Never commit API keys, user content,
private support messages, or other secrets as release evidence.

## 3. Hosted service safeguards

- Confirm public, dashboard, generated-site and operator routes are scoped as
  intended. The operator API should remain on loopback or a dedicated protected
  origin. See [the Caddy example](../examples/Caddyfile.example) and
  [DASHBOARD.md](DASHBOARD.md). The main container has host Docker-daemon access;
  it is host-root trusted, even when mounted `:ro`. Keep optional guest tools
  disabled unless their host isolation policies have been installed and tested.
- Back up configuration, data, and published artifacts securely; test restoration
  in isolation. Ensure backups cannot restore deleted content without applying
  suppression records. Verify retention/rotation of service and proxy logs.
- Set provider-side maximum spending, rate limits and alerts for the actual paid
  endpoints (including media and background-worker providers). Maxwell's
  self-hosted defaults leave message quotas and the subagent Premium gate off.
  Configure the persisted `message_quota_enabled`, `message_quota_limit`,
  `message_quota_window_seconds`, `subagents_require_premium`, and
  `premium_task_workers_enabled` controls according to the service policy. These
  are message/feature controls, not monetary budgets. A single user request can
  involve several model calls, subagents or tools. Check actual cost per request
  and establish a hard ceiling at the provider before accepting paid customers.
  Do not use a subscription's personal ChatGPT login as a public inference API.
- Verify the actual operator identity, support process, providers, privacy
  terms, age eligibility, portal links, deletion and retention as described in
  [PRIVACY_AUDIT.md](PRIVACY_AUDIT.md) and `release-readiness.json`. Do not claim
  these checks passed based only on source inspection. Premium billing,
  cancellation and refund terms are still a separate operator decision.

## 4. Promotion and rollback

Promote the tested candidate through a reviewed PR. Record the old revision,
image and configuration/backup references before scheduling a controlled
production restart. Follow the update instructions in [INSTALL.md](INSTALL.md).
Check Discord connection, a real test-guild response, a provider's actual
response, the settings dashboard and the public site after deployment. Compare
errors, timeouts, response latency and provider spend with the pre-deployment
baseline. If checks fail, stop further rollout and follow the versioned update
and backup recovery process; a code rollback alone does not guarantee data
compatibility. Never reset active customers' privacy or usage state just to make
an upgrade appear successful.

The repository should remain **operator review required** until the live checks
and the required review evidence are available. Source-level fixes and green CI
are necessary but not sufficient for a public production release.

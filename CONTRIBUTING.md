# Contributing to Maxwell

Maxwell runs from a checkout. `pyproject.toml` holds tooling configuration only;
there is no build backend or Python package to install.

## Development setup

CI tests Python 3.11 and 3.12. The repository inspection tests also need `git`,
`ripgrep`, and `ffmpeg` on `PATH`:

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends git ripgrep ffmpeg
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pip check
```

`requirements-dev.txt` provides pytest, pytest-asyncio, coverage, ruff, mypy,
pip-audit, and bandit. Write async tests as `async def test_...()`. Pytest runs
each in its own event loop. Keep `asyncio.run()` for tests of loop lifecycle.
`requirements.lock` is the pinned runtime set generated from `requirements.txt` by
`make lock` (pip-compile, Python 3.12). Refresh it when runtime deps change.

## Checks

For an offline smoke check using just the runtime dependencies, run
`python scripts/deep_test_harness.py`. It uses temporary storage and does
not need a Discord account or provider credentials.

Run the relevant checks before opening or updating a pull request:

```bash
python -m pytest
ruff check .
ruff format --check tests/unit
mypy
python scripts/check_shell_syntax.py
```

`make check` runs the full gate: dependency consistency (`pip check`), lint,
new-unit-test formatting, mypy, shell syntax, coverage, and the dependency and
static-security audits (`pip-audit`, `bandit` with `.bandit-baseline.json`).
The coverage target runs pytest with `-W error::RuntimeWarning` and enforces the
failure thresholds configured in `pyproject.toml`. Ruff formatting is checked
only for `tests/unit`; the legacy tree is not formatted yet.

The GitHub Actions workflow (`.github/workflows/tests.yml`) runs `lint`,
`typecheck`, `audit`, `tests` (3.11 and 3.12, with coverage and benchmarks),
`image` (builds `docker/maxwell.Dockerfile` and checks its imports and
`pip check`), and `music-audio`.

## Pull requests

- Open feature and fix PRs against `dev`; changes reach `main` through a
  reviewed PR after CI and Dev Discord checks. See `README.md` for the
  development and promotion flow. Do not include unrelated refactors or
  generated/runtime files.
- Add or update tests for behavior changes, and keep user-facing docs and the
  `## Unreleased` section of `CHANGELOG.md` current.
- Do not commit `.env` files, credentials, `data/`, logs, or generated sites.
  Report vulnerabilities privately as described in `SECURITY.md`, not in a
  public issue or PR.
- Make sure `make check` passes and describe what changed and how it was
  verified in the PR.

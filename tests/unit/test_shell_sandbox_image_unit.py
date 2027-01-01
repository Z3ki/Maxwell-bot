"""Sandbox image rebuilds and shell failure diagnostics in the bot container."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

from plugins.shell.impl import ShellTool
from plugins.shell.isolation import ShellTenant

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_sandbox_dockerfile_builds_without_buildkit():
    text = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    body = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    assert "FROM debian:bookworm-slim" in body
    assert all("--mount" not in line for line in body)
    assert any("apt-get install" in line for line in body)


def test_shell_failure_logs_underlying_reason(monkeypatch, caplog):
    tenant = ShellTenant("1", "guild:2", "mwsh-" + "a" * 24)
    tool = ShellTool(None)

    async def fail(_command, _tenant, on_progress=None):
        raise RuntimeError("docker build failed: --mount requires BuildKit")

    monkeypatch.setattr("plugins.shell.impl.shell_tenant", lambda _m: tenant)
    monkeypatch.setattr(tool, "_run_shell_command", fail)
    with caplog.at_level("WARNING"):
        result = asyncio.run(tool.execute(SimpleNamespace(), command="echo hi"))
    assert result.startswith("Error: isolated shell is unavailable")
    assert "--mount requires BuildKit" in caplog.text

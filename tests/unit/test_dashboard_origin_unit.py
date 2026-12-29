"""Dashboard config matches browser origins and rejects misconfigured secrets."""

import pytest

from api.dashboard_auth import DashboardConfig


@pytest.fixture
def environment(monkeypatch):
    for key, value in {
        "MAXWELL_DASHBOARD_URL": "https://DASHBOARD.EXAMPLE.COM:443/",
        "MAXWELL_PUBLIC_BASE_URL": "https://sites.example.com",
        "MAXWELL_DASHBOARD_SECRET": "ab" * 32,
        "MAXWELL_DASHBOARD_LINKS": "1",
        "DISCORD_CLIENT_ID": "123",
        "DISCORD_CLIENT_SECRET": "secret",
        "DISCORD_BOT_TOKEN": "token",
    }.items():
        monkeypatch.setenv(key, value)
    return monkeypatch


def test_oauth_canonical_default_port(environment):
    config = DashboardConfig.from_env()
    assert config.origin == "https://dashboard.example.com"
    assert config.callback == "https://dashboard.example.com/api/dashboard/callback"


@pytest.mark.parametrize("port", ["0", "65536", "invalid"])
def test_oauth_invalid_port_is_rejected(environment, port):
    environment.setenv("MAXWELL_DASHBOARD_URL", f"https://dashboard.example.com:{port}")
    with pytest.raises(ValueError):
        DashboardConfig.from_env()


def test_link_mode_canonical_origin_and_prefix(environment, tmp_path):
    environment.delenv("MAXWELL_DASHBOARD_URL")
    environment.setenv("MAXWELL_PUBLIC_BASE_URL", "https://SITES.EXAMPLE.COM:443/dev/")
    config = DashboardConfig.from_env(tmp_path)
    assert config.origin == "https://sites.example.com"
    assert config.url == "https://sites.example.com/dev/dashboard/"


@pytest.mark.parametrize("bad_key", ["not-a-key", "ab" * 31, "ab" * 33])
def test_invalid_link_secret_does_not_silently_generate_key(
    environment, tmp_path, bad_key
):
    environment.delenv("MAXWELL_DASHBOARD_URL")
    environment.setenv("MAXWELL_DASHBOARD_SECRET", bad_key)
    with pytest.raises(ValueError, match="32-byte hex key"):
        DashboardConfig.from_env(tmp_path)
    assert not (tmp_path / "dashboard" / "session.key").exists()


def test_idna_equivalent_dashboard_and_public_host_rejected(environment):
    environment.setenv("MAXWELL_DASHBOARD_URL", "https://bücher.example.com")
    environment.setenv("MAXWELL_PUBLIC_BASE_URL", "https://xn--bcher-kva.example.com")
    with pytest.raises(ValueError, match="different host"):
        DashboardConfig.from_env()

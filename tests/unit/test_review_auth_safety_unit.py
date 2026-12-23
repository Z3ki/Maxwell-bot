"""Regressions for auth rate limiting, proxy trust, bool parsing and non-ASCII
admin passwords (external review items 1, 4, 5, 6)."""

import asyncio
import base64
import json
from collections import defaultdict
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import api.api_server as api
import api.auth as auth
from bot_parts import messages


def _basic_header(username, password):
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _operator_app(monkeypatch, *, password="secret", rate_max=10):
    monkeypatch.setenv("MAXWELL_ADMIN_USER", "operator")
    monkeypatch.setenv("MAXWELL_ADMIN_PASSWORD", password)
    monkeypatch.setattr(auth, "_auth_failures", defaultdict(list))
    monkeypatch.setattr(auth, "AUTH_RATE_MAX", rate_max)
    monkeypatch.delenv("MAXWELL_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("MAXWELL_TRUST_PROXY", raising=False)

    async def handler(_request):
        return web.json_response({"ok": True})

    app = web.Application(middlewares=[auth._auth_middleware_unless_login])
    app.router.add_get("/api/control", handler)
    return app


# ---- item 1: rate limit must not be a credential oracle ----


def test_over_limit_correct_password_still_gets_429(monkeypatch):
    app = _operator_app(monkeypatch, rate_max=2)

    async def scenario():
        async with TestClient(TestServer(app)) as client:
            for _ in range(2):
                response = await client.get(
                    "/api/control",
                    headers=_basic_header("operator", "wrong"),
                )
                assert response.status == 401
            response = await client.get(
                "/api/control",
                headers=_basic_header("operator", "secret"),
            )
            assert response.status == 429
            assert await response.json() == {
                "error": "too many attempts, try again later"
            }

    asyncio.run(scenario())


# ---- item 4: X-Forwarded-For only from trusted proxies ----


def _proxy_env(monkeypatch, trusted=None, legacy=None):
    if trusted is None:
        monkeypatch.delenv("MAXWELL_TRUSTED_PROXIES", raising=False)
    else:
        monkeypatch.setenv("MAXWELL_TRUSTED_PROXIES", trusted)
    if legacy is None:
        monkeypatch.delenv("MAXWELL_TRUST_PROXY", raising=False)
    else:
        monkeypatch.setenv("MAXWELL_TRUST_PROXY", legacy)


def _client_ip(remote, forwarded=None):
    headers = {} if forwarded is None else {"X-Forwarded-For": forwarded}
    return auth._get_client_ip(SimpleNamespace(remote=remote, headers=headers))


def test_forwarded_for_ignored_without_trusted_proxy(monkeypatch):
    _proxy_env(monkeypatch)
    assert _client_ip("192.0.2.10", "203.0.113.9") == "192.0.2.10"


def test_forwarded_for_ignored_from_untrusted_peer(monkeypatch):
    _proxy_env(monkeypatch, trusted="127.0.0.1")
    assert _client_ip("192.0.2.10", "203.0.113.9") == "192.0.2.10"


def test_trusted_proxy_uses_rightmost_untrusted_hop(monkeypatch):
    _proxy_env(monkeypatch, trusted="127.0.0.1,10.0.0.0/8")
    # Spoofed left entry, real client, then a trusted internal hop.
    assert _client_ip("127.0.0.1", "1.2.3.4, 203.0.113.9, 10.0.0.7") == "203.0.113.9"


def test_trusted_proxy_ignores_spoofed_first_entry(monkeypatch):
    _proxy_env(monkeypatch, trusted="127.0.0.1")
    assert _client_ip("127.0.0.1", "1.2.3.4, 203.0.113.9") == "203.0.113.9"


def test_trusted_proxy_matches_cidr_peer(monkeypatch):
    _proxy_env(monkeypatch, trusted="172.17.0.0/16")
    assert _client_ip("172.17.0.2", "198.51.100.7") == "198.51.100.7"


def test_unparseable_hops_are_skipped(monkeypatch):
    _proxy_env(monkeypatch, trusted="127.0.0.1")
    assert _client_ip("127.0.0.1", "garbage, 203.0.113.9") == "203.0.113.9"
    assert _client_ip("127.0.0.1", "not-an-ip") == "127.0.0.1"


def test_legacy_trust_proxy_flag_trusts_loopback_only(monkeypatch):
    _proxy_env(monkeypatch, legacy="true")
    assert _client_ip("127.0.0.1", "203.0.113.9") == "203.0.113.9"
    assert _client_ip("::1", "203.0.113.10") == "203.0.113.10"
    assert _client_ip("192.0.2.10", "203.0.113.9") == "192.0.2.10"


# ---- item 5: string booleans from the dashboard ----


class FakeRequest:
    def __init__(self, body, name="demo"):
        self.match_info = {"name": name} if name is not None else {}
        self.can_read_body = True
        self._body = body
        self.headers = {}
        self.remote = "127.0.0.1"

    async def json(self):
        return self._body


@pytest.mark.parametrize(
    ("handler", "cmd_type", "body", "field", "expected"),
    [
        (api.plugins_enable, "plugin_enable", {}, "is_global", True),
        (
            api.plugins_enable,
            "plugin_enable",
            {"is_global": "true"},
            "is_global",
            True,
        ),
        (
            api.plugins_enable,
            "plugin_enable",
            {"is_global": "false"},
            "is_global",
            False,
        ),
        (api.plugins_disable, "plugin_disable", {}, "is_global", True),
        (
            api.plugins_disable,
            "plugin_disable",
            {"is_global": "true"},
            "is_global",
            True,
        ),
        (
            api.plugins_disable,
            "plugin_disable",
            {"is_global": "false"},
            "is_global",
            False,
        ),
        (
            api.plugins_install,
            "plugin_install",
            {"path": "plugins/demo"},
            "replace",
            False,
        ),
        (
            api.plugins_install,
            "plugin_install",
            {"path": "plugins/demo", "replace": "true"},
            "replace",
            True,
        ),
        (
            api.plugins_install,
            "plugin_install",
            {"path": "plugins/demo", "replace": "false"},
            "replace",
            False,
        ),
    ],
)
def test_plugin_routes_parse_string_booleans(
    tmp_path, monkeypatch, handler, cmd_type, body, field, expected
):
    monkeypatch.setattr(api, "DATA_DIR", tmp_path)

    async def scenario():
        response = await handler(FakeRequest(dict(body)))
        assert response.status == 200

    asyncio.run(scenario())
    entry = json.loads((tmp_path / "bot_commands.json").read_text())[-1]
    assert entry["type"] == cmd_type
    assert entry[field] is expected


def test_bot_queue_parses_string_booleans_for_plugin_commands(tmp_path, monkeypatch):
    commands = [
        {
            "id": "1",
            "status": "pending",
            "type": "plugin_enable",
            "plugin": "demo",
            "is_global": "false",
        },
        {
            "id": "2",
            "status": "pending",
            "type": "plugin_disable",
            "plugin": "demo",
            "is_global": "true",
        },
        {
            "id": "3",
            "status": "pending",
            "type": "plugin_install",
            "path": "plugins/demo",
            "replace": "false",
        },
        {
            "id": "4",
            "status": "pending",
            "type": "plugin_install",
            "path": "plugins/demo",
            "replace": "true",
        },
    ]
    path = tmp_path / "bot_commands.json"
    path.write_text(json.dumps(commands), encoding="utf-8")
    calls = []

    class FakePluginManager:
        _maxwell_managed_tasks = {}

        def enable_plugin(self, name, user_id=None, is_global=True):
            calls.append(("enable", name, is_global))
            return "enabled"

        def disable_plugin(self, name, user_id=None, is_global=True):
            calls.append(("disable", name, is_global))
            return "disabled"

        def install_from_path(self, path, replace=False):
            calls.append(("install", path, replace))
            return "installed"

    bot = SimpleNamespace(
        config=SimpleNamespace(DATA_DIR=tmp_path),
        plugin_manager=FakePluginManager(),
        _draining=False,
    )
    ticks = 0

    async def tick(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks == 2:
            bot._draining = True

    monkeypatch.setattr(
        messages, "asyncio", SimpleNamespace(sleep=tick, to_thread=asyncio.to_thread)
    )
    asyncio.run(messages.MessagesMixin._command_queue_loop(bot))
    assert calls == [
        ("enable", "demo", False),
        ("disable", "demo", True),
        ("install", "plugins/demo", False),
        ("install", "plugins/demo", True),
    ]


# ---- item 6: non-ASCII admin passwords ----


def test_non_ascii_admin_password_authenticates(monkeypatch):
    password = "pässwörd-秘密"
    app = _operator_app(monkeypatch, password=password)

    async def scenario():
        async with TestClient(TestServer(app)) as client:
            response = await client.get(
                "/api/control", headers=_basic_header("operator", password)
            )
            assert response.status == 200
            response = await client.get(
                "/api/control", headers=_basic_header("operator", "wrong-secret")
            )
            assert response.status == 401
            response = await client.get(
                "/api/control", headers=_basic_header("operator", password + "x")
            )
            assert response.status == 401

    asyncio.run(scenario())

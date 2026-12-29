"""Import and filesystem boundaries for a checkout, including Docker installs."""

import subprocess
import sys
from pathlib import Path

from maxwell.sites import server
from tooling import chess_game

ROOT = Path(__file__).resolve().parents[2]


def test_module_moves_keep_checkout_relative_paths(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATA_DIR", raising=False)
    monkeypatch.delenv("MAXWELL_DATA_DIR", raising=False)
    assert Path(chess_game._store_path()) == ROOT / "data/chess_games.json"
    assert Path(server.DOCKERFILE_DIR) == ROOT / "docker/site-runtime"
    assert (Path(server.DOCKERFILE_DIR) / "Dockerfile").is_file()


def test_web_plugin_does_not_load_unrelated_tools():
    # The other tests import the compatibility facade, so use a clean interpreter.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from plugins.web.impl import WebSearchTool
assert WebSearchTool.tool_name == "web_search"
assert "tooling.helpers" not in sys.modules
assert "tooling.chess_game" not in sys.modules
assert "maxwell.sites.server" not in sys.modules
""",
        ],
        cwd=ROOT,
        check=True,
        timeout=15,
    )


def test_compatibility_imports_share_the_live_implementations():
    import bot_tools
    from plugins.web.impl import WebSearchTool
    from tooling import helpers, network, sites

    assert bot_tools.WebSearchTool is WebSearchTool
    assert bot_tools.SiteTestTool is sites.SiteTestTool
    assert bot_tools._get_shared_session is network._get_shared_session
    assert helpers._get_shared_session is network._get_shared_session

#!/usr/bin/env python3
"""Run Maxwell's offline smoke checks with only the runtime dependencies."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import chess

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
import providers
from bot_tools import ShellTool
from concurrency_safety import ChannelWorkQueues
from maxwell.sites import backend as site_backend
from maxwell.usage.commands import command_help_text
from plugins.maxwell_extras.command_suite import command_definitions
from plugins.shell.isolation import docker_run_args
from tooling import chess_game, reasoning as tool_registry, schemas as tool_schemas


class SmokeTests(unittest.TestCase):
    def temporary_directory(self):
        directory = tempfile.TemporaryDirectory(prefix="maxwell_smoke_")
        self.addCleanup(directory.cleanup)
        return directory.name

    def test_tristate_resolution(self):
        for value, expected in (
            ("true", True),
            ("1", True),
            ("false", False),
            ("0", False),
        ):
            with self.subTest(value=value), patch.dict(os.environ, TEST_SWITCH=value):
                self.assertIs(config._feature_env("TEST_SWITCH"), expected)
        with patch.dict(os.environ, TEST_SWITCH="auto"):
            for expected in (True, False):
                detect = lambda flag=expected: flag
                self.assertIs(
                    config._feature_env("TEST_SWITCH", detect=detect), expected
                )
                self.assertIs(
                    config._feature_env("TEST_SWITCH", default=expected), expected
                )

    def test_config_structure(self):
        cfg = config.Config
        assert hasattr(cfg, "DISCORD_TOKEN")
        assert hasattr(cfg, "AI_MODEL")
        assert hasattr(cfg, "ENABLE_SHELL")
        assert isinstance(cfg.MAXWELL_OWNER_IDS, set)

    def test_env_parsing_helpers(self):
        assert config._bool_env("NON_EXISTENT_VAR", True) is True
        assert config._bool_env("NON_EXISTENT_VAR", False) is False
        assert config._int_env("NON_EXISTENT_VAR", 42, min_value=10, max_value=50) == 42
        assert config._int_env("NON_EXISTENT_VAR", 5, min_value=10, max_value=50) == 10
        assert (
            config._float_env("NON_EXISTENT_VAR", 0.7, min_value=0.0, max_value=1.0)
            == 0.7
        )
        assert (
            config._first_env("NON_EXISTENT_A", "NON_EXISTENT_B", default="def")
            == "def"
        )

    def test_url_normalization(self):
        assert (
            providers.normalize_base_url("http://localhost:11434")
            == "http://localhost:11434/v1"
        )
        assert (
            providers.normalize_base_url("http://localhost:11434/")
            == "http://localhost:11434/v1"
        )
        assert (
            providers.normalize_base_url("https://api.openai.com/v1")
            == "https://api.openai.com/v1"
        )
        assert (
            providers.normalize_base_url("https://openrouter.ai/api/v1/")
            == "https://openrouter.ai/api/v1"
        )

    def test_tool_call_json_balanced_parsing(self):
        raw_json = '{"command": "echo \'hello\'", "files": "a.txt"}'
        end_pos = providers._find_balanced_json_end(raw_json, 0)
        assert end_pos == len(raw_json)

        # JSON candidate with trailing text
        mixed = '{"action": "test", "num": 42} some trailing prose'
        end_mixed = providers._find_balanced_json_end(mixed, 0)
        assert end_mixed is not None
        parsed = json.loads(mixed[:end_mixed])
        assert parsed["action"] == "test"
        assert parsed["num"] == 42

    def test_repair_unescaped_html_quotes(self):
        broken = (
            '{"name": "test", "body": "<div class="my-class">Hello</div>", "other": 1}'
        )
        repaired = providers._repair_unescaped_html_quotes(broken)
        assert repaired is not None
        data = json.loads(repaired)
        assert data["name"] == "test"
        assert '<div class="my-class">' in data["body"]

    def test_partial_reasoning_extraction(self):
        arg_chunk = '{"reasoning": "Thinking step 1: check files", "command": "ls"}'
        extracted = providers._extract_partial_reasoning(arg_chunk)
        assert "Thinking step 1" in extracted

    def test_tool_schema_building(self):
        names = ["shell", "create_site", "chess_move", "web_search", "send_file"]
        tools_dict = {
            name: SimpleNamespace(get_description=lambda n=name: f"Description for {n}")
            for name in names
        }
        tools = tool_schemas.build_openai_tools(tools_dict, allowed_names=set(names))
        assert isinstance(tools, list)
        assert len(tools) == len(names)
        for t in tools:
            assert t["type"] == "function"
            fn = t["function"]
            assert fn["name"] in names
            assert "parameters" in fn
            params = fn["parameters"]
            assert params["type"] == "object"
            assert "properties" in params
            assert (
                "reasoning" not in params["properties"]
            )  # reasoning no longer injected into schemas

    def test_native_tool_call_normalization(self):
        raw_calls = [
            {
                "id": "call_123",
                "type": "function",
                "function": {
                    "name": "shell",
                    "arguments": '{"command": "date", "reasoning": "Need current timestamp"}',
                },
            }
        ]
        normalized = tool_schemas.normalize_native_tool_calls(raw_calls)
        assert len(normalized) == 1
        call = normalized[0]
        assert call["name"] == "shell"
        assert call["arguments"]["command"] == "date"
        assert call["arguments"]["reasoning"] == "Need current timestamp"

    def test_text_tool_call_recovery(self):
        text = 'Building website:\n<tool_call name="create_site">\n<name>test-site</name>\n<body><h1>Test</h1></body>\n</tool_call>'
        recovered, leftover = tool_schemas.recover_text_tool_calls(
            text, frozenset(["create_site", "shell"])
        )
        assert len(recovered) == 1
        assert recovered[0]["function"]["name"] == "create_site"

    def test_reasoning_extraction_and_clamping(self):
        params = {"reasoning": "A" * 500, "command": "uname"}
        reasoning, clean_params = tool_registry.extract_reasoning(params)
        assert "reasoning" not in clean_params  # popped out
        assert len(reasoning) <= 500
        cleaned_reasoning = tool_registry._sanitize_reasoning(reasoning)
        assert len(cleaned_reasoning) <= tool_registry.REASONING_MAX_CHARS
        assert clean_params["command"] == "uname"

    def test_shell_command_validation(self):
        tool = ShellTool(bot=None)
        self.assertEqual(tool._validate_command(""), "empty command")
        self.assertIsNone(tool._validate_command("echo hello"))
        self.assertIsNone(
            tool._validate_command("cat << 'EOF' > test.py\nprint('hello')\nEOF")
        )
        self.assertIn("heredoc", tool._validate_command("cat << 'EOF'\nunfinished"))
        self.assertIn("control characters", tool._validate_command("echo a\x00b"))

        # Isolation is enforced by the guest launch policy, independent of shell syntax.
        guest = {"container_name": "mwsh-" + "a" * 24, "image": "maxwell-shell"}
        args = docker_run_args(**guest)
        self.assertEqual(args[args.index("--runtime") + 1], "runsc")
        self.assertEqual(args[args.index("--network") + 1], "maxwell-shell-egress")
        self.assertNotIn("--privileged", args)
        self.assertNotIn("docker.sock", " ".join(args))
        with self.assertRaises(ValueError):
            docker_run_args(**guest, runtime="runc")
        with self.assertRaises(ValueError):
            docker_run_args(**guest, network="host")

    def test_shell_command_normalization(self):
        tool = ShellTool(bot=None)
        assert tool._normalize_command("```bash\necho 123\n```") == "echo 123"
        assert tool._normalize_command("$ date") == "date"
        assert tool._normalize_command("  ls -la  ") == "ls -la"
        assert tool._command_arg(cmd="pwd") == "pwd"
        assert tool._command_arg(script="pytest") == "pytest"

    def test_chess_gameplay_and_engine(self):
        store_path = os.path.join(self.temporary_directory(), "test_chess.json")
        mgr = chess_game.ChessManager(store_path=store_path)
        chan_id = "test_chess_chan"
        game = mgr.start(
            channel_id=chan_id,
            player_id="player_bob",
            player_name="Bob",
            bot_color=chess.BLACK,
            max_depth=2,
        )
        assert game is not None
        assert game.player_id == "player_bob"
        assert game.bot_color == chess.BLACK

        # Player move: 1. e4
        player_move = game.parse_move("e4")
        res_player = game.apply_move(player_move)
        assert res_player == "e4"
        assert game.board.piece_at(chess.E4) is not None

        # Bot best move
        bot_move, bot_san = chess_game.choose_bot_move(game.board, depth=2, jitter=0.0)
        assert bot_move is not None
        assert bot_move in game.board.legal_moves

        # Apply bot move
        res_bot = game.apply_move(bot_move)
        assert res_bot == bot_san

        # Board rendering
        img_bytes = chess_game.render_board_png(game.board, perspective="white")
        assert isinstance(img_bytes, bytes)
        assert len(img_bytes) > 200

        # FEN validation
        fen = game.fen
        assert isinstance(fen, str)
        assert len(fen.split()) == 6

        # Resign / over check
        assert game.is_over is False

    def test_site_backend_kv_and_items(self):
        temp_data_dir = self.temporary_directory()
        slug = "deep-test-site"

        # Key-Value store
        site_backend.kv_set(temp_data_dir, slug, "visitor_count", 10)
        val = site_backend.kv_get(temp_data_dir, slug, "visitor_count")
        assert val == 10

        # Atomic increment
        new_val = site_backend.kv_bump(temp_data_dir, slug, "visitor_count", 5)
        assert new_val == 15

        # Items list
        item1 = site_backend.items_add(
            temp_data_dir, slug, "guestbook", {"user": "Alice", "msg": "Hello!"}
        )
        item2 = site_backend.items_add(
            temp_data_dir, slug, "guestbook", {"user": "Bob", "msg": "Nice site!"}
        )
        assert item1["id"] is not None
        assert item2["id"] is not None

        items = site_backend.items_list(temp_data_dir, slug, "guestbook", limit=10)
        assert len(items) == 2
        assert items[0]["data"]["user"] == "Alice"
        assert items[1]["data"]["user"] == "Bob"

        # Delete item
        del_ok = site_backend.items_delete(
            temp_data_dir, slug, "guestbook", item_id=item1["id"]
        )
        assert del_ok == 1
        items_after = site_backend.items_list(
            temp_data_dir, slug, "guestbook", limit=10
        )
        assert len(items_after) == 1
        assert items_after[0]["id"] == item2["id"]

        # Token bucket rate limiter
        bucket = site_backend.RateLimiter(rate=2.0, burst=5)
        assert bucket.allow("client_ip_1") is True

    def test_slash_command_surface(self):
        names = {row["name"] for row in command_definitions()}
        self.assertEqual(names, {"config", "tasks", "cancel"})
        help_text = command_help_text()
        for name in names:
            self.assertIn("/" + name, help_text)
        self.assertNotIn("/owner", help_text)

    def test_concurrency_work_queues(self):
        async def run():
            queues = ChannelWorkQueues(max_pending=8)
            executed = []

            async def sample_job():
                await asyncio.sleep(0)
                executed.append("done")
                return 42

            result = await queues.submit(
                guild_id=101, channel_id=202, callback=sample_job
            )
            self.assertEqual(result, 42)
            self.assertEqual(executed, ["done"])

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main(verbosity=2)

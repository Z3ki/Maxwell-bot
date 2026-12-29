"""Worker checkpoints keep long tasks moving without replaying completed writes."""

import asyncio
import json

import pytest

from maxwell_core.providers.models import ProviderResult
from plugins.maxwell_extras.task_workers import _shrink_batch
from test_premium_task_workers import TASKS, call, setup


def test_large_first_round_skips_empty_checkpoint_without_replaying_tool(tmp_path):
    bot, msg, shell, worker = setup(tmp_path)
    bot._control["task_workers_context_chars"] = 30000
    # A large first call plus its output crosses the compaction threshold
    # before the worker has any older rounds to summarize.
    first = call(command="x" * 14000)
    shell.execute.return_value = "Saved /storage/report.txt\n" + "x" * 20000
    bot._generate_response.side_effect = [first, ProviderResult("Report ready")]

    report = json.loads(asyncio.run(worker.run(msg, tasks=TASKS)))[0]

    assert report["status"] == "reported"
    assert report["report"] == "Report ready"
    shell.execute.assert_awaited_once()
    initial, resumed = bot._generate_response.await_args_list
    assert initial.kwargs["tools"] and resumed.kwargs["tools"]
    messages = resumed.args[0]
    assert len(json.dumps(messages)) < 30000 - 2048
    assert not any("Working memory" in row["content"] for row in messages)
    assistant, output = [row for row in messages if row["role"] in {"assistant", "tool"}]
    assert assistant["tool_calls"] == first.tool_calls
    assert output["tool_call_id"] == first.tool_calls[0]["id"]
    assert "Saved /storage/report.txt" in output["content"]
    assert output["content"].endswith("[... output truncated to fit the subagent context]")
    # The ordinary successful fit must keep its previous output allowance.
    base = initial.args[0][:-1]  # Exclude the per-round countdown.
    budget = 30000 - 2048 - len(json.dumps(initial.kwargs["tools"]))
    available = budget - len(json.dumps(base))
    assert len(json.dumps([assistant, output])) == available - available // 5 - 2048


def test_first_round_reclaims_only_unused_summary_for_paired_calls(tmp_path):
    bot, msg, shell, worker = setup(tmp_path)
    bot.ai_provider.capabilities.context_window = 13650
    bot.ai_provider.max_tokens = 6150
    commands = ["x" * 9800, "y" * 9800]
    calls = [call(command=command).tool_calls[0] for command in commands]
    calls[1]["id"] = "call_2"
    shell.execute.side_effect = ["FIRST " + "雪" * 3000, "SECOND " + "雪" * 3000]
    bot._generate_response.side_effect = [
        ProviderResult("", tool_calls=calls),
        ProviderResult("Done"),
    ]

    report = json.loads(asyncio.run(worker.run(msg, tasks=TASKS)))[0]

    assert report["status"] == "reported"
    assert [c.kwargs["command"] for c in shell.execute.await_args_list] == commands
    initial, resumed = bot._generate_response.await_args_list
    # Leave room for output tokens, schema and transport before compaction.
    assert initial.kwargs["max_tokens"] == resumed.kwargs["max_tokens"] == 6150
    budget = (13650 - 6150) * 4 - len(json.dumps(initial.kwargs["tools"])) - 2048
    assert len(json.dumps(resumed.args[0])) <= budget
    base = initial.args[0][:-1]
    available = budget - len(json.dumps(base))
    batch = [row for row in resumed.args[0] if row["role"] in {"assistant", "tool"}]
    assistant, first, second = batch
    assert assistant["tool_calls"] == calls
    assert [first["tool_call_id"], second["tool_call_id"]] == ["call_1", "call_2"]
    assert "FIRST " in first["content"] and "SECOND " in second["content"]
    assert _shrink_batch(batch, available - available // 5 - 2048) is None
    assert len(json.dumps(batch)) <= available - 2048


@pytest.mark.parametrize(
    ("earlier", "command_size"),
    [
        (False, 6000),  # Would fit only by spending the final reserve.
        (False, 9000),  # Exceeds the entire window.
        (True, 5000),  # A previous round still needs its summary space.
    ],
)
def test_oversized_call_cannot_spend_reserved_space(tmp_path, earlier, command_size):
    bot, msg, shell, worker = setup(tmp_path)
    calls = call(command="x" * command_size).tool_calls
    newest = [
        {"role": "assistant", "content": "", "tool_calls": calls},
        {"role": "tool", "tool_call_id": calls[0]["id"], "content": "ok"},
    ]
    chunks = [[{"role": "user", "content": "Previous round"}], newest] if earlier else [newest]
    with pytest.raises(ValueError, match="newest tool output is too large"):
        asyncio.run(worker._compact_context(msg, [], chunks, 8000, None, bot.ai_provider, 4096))
    bot._generate_response.assert_not_awaited()
    shell.execute.assert_not_awaited()


def test_worker_compacts_repeatedly_and_finishes_without_replaying_writes(tmp_path):
    bot, msg, shell, worker = setup(tmp_path)
    bot._control["task_workers_context_chars"] = 14000
    shell.execute.side_effect = [
        'Saved /storage/report.txt\n' + '\\"雪' * 20000,
        *['Source findings: ' + '\\"雪' * 20000] * 39,
    ]
    rounds = 0
    checkpoints = 0
    resumed = False

    async def generate(messages, **kwargs):
        nonlocal rounds, checkpoints, resumed
        # The schema/transport reserve is taken out before message budgeting.
        assert len(json.dumps(messages)) < 14000 - 2048
        if kwargs["tools"]:
            pending = set()
            for row in messages:
                if row["role"] == "assistant":
                    assert not pending
                    pending = {item["id"] for item in row.get("tool_calls", [])}
                elif row["role"] == "tool":
                    pending.remove(row["tool_call_id"])
            assert not pending
        if not kwargs["tools"]:
            checkpoints += 1
            assert "/storage/report.txt" in json.dumps(messages)
            return ProviderResult(
                "Completed: wrote /storage/report.txt; do not write it again. "
                "Continue gathering sources, then report /storage/report.txt."
            )
        if checkpoints:
            resumed = True
            assert any(
                "Working memory" in row.get("content", "")
                and "/storage/report.txt" in row["content"]
                for row in messages
            )
        rounds += 1
        if rounds == 41:
            return ProviderResult("Report ready: /storage/report.txt")
        return call(command="write-report" if rounds == 1 else f"read-source-{rounds}")

    bot._generate_response.side_effect = generate
    report = json.loads(asyncio.run(worker.run(msg, tasks=TASKS)))[0]
    assert report["status"] == "reported"
    assert report["report"] == "Report ready: /storage/report.txt"
    assert checkpoints > 1 and resumed
    commands = [c.kwargs["command"] for c in shell.execute.await_args_list]
    assert commands == ["write-report"] + [f"read-source-{i}" for i in range(2, 41)]
    assert report["completed"] == [{"tool": "shell", "status": "returned"}] * 40


@pytest.mark.parametrize("invalid", [ProviderResult(""), call(), ProviderResult("x" * 20000)])
def test_invalid_checkpoint_stops_without_replaying_completed_work(tmp_path, invalid):
    bot, msg, shell, worker = setup(tmp_path)
    bot._control["task_workers_context_chars"] = 14000
    shell.execute.return_value = "large output " * 10000

    async def generate(messages, **kwargs):
        return call() if kwargs["tools"] else invalid

    bot._generate_response.side_effect = generate
    report = json.loads(asyncio.run(worker.run(msg, tasks=TASKS)))[0]
    assert report["status"] == "failed"
    assert report["completed"]
    assert len(report["completed"]) == shell.execute.await_count
    assert bot._generate_response.await_args.kwargs["tools"] == []


def test_compaction_rechecks_entitlement_between_fragments(tmp_path):
    bot, msg, shell, worker = setup(tmp_path)
    bot._control["subagents_require_premium"] = True
    base = [{"role": "user", "content": "Research without repeating writes"}]
    # An older batch provides multiple checkpoint fragments; the newest batch
    # is deliberately retained raw (issue #134) and is not part of the summary.
    chunks = [
        [{"role": "tool", "content": "雪\\\"" * 10000}],
        [{"role": "tool", "content": "recent output"}],
    ]

    async def generate(messages, **kwargs):
        bot._message_quota.configure("123", plan="free")
        return ProviderResult("Completed write: /storage/report.txt")

    bot._generate_response.side_effect = generate
    with pytest.raises(PermissionError, match="invalidated"):
        asyncio.run(worker._compact_context(msg, base, chunks, 8000, None, bot.ai_provider, 4096))
    shell.execute.assert_not_awaited()
    assert bot._generate_response.await_count == 1


@pytest.mark.parametrize("configured", [None, 999])
def test_worker_allows_200_rounds_but_stops_before_201(tmp_path, configured):
    bot, msg, shell, worker = setup(tmp_path)
    if configured is not None:
        bot._control["task_workers_max_steps"] = configured
    bot._generate_response.side_effect = None
    bot._generate_response.return_value = call()
    report = json.loads(asyncio.run(worker.run(msg, tasks=TASKS)))[0]
    assert report["status"] == "step_limit"
    assert shell.execute.await_count == 200
    assert report["completed"] == [{"tool": "shell", "status": "returned"}] * 200


def test_newest_tool_batch_is_kept_before_summarization(tmp_path):
    """Issue #134: the model must read the output it just requested."""
    bot, msg, shell, worker = setup(tmp_path)
    bot._control["task_workers_context_chars"] = 60000
    outputs = {
        "warmup": "w" * 200000,
        "read-a": "SECRET-LINE-A " + "a" * 200000,
        "read-b": "SECRET-LINE-B " + "b" * 200000,
    }

    async def run_shell(_message, command, **_kwargs):
        return outputs[command]

    shell.execute.side_effect = run_shell

    def batch(*commands):
        return ProviderResult(
            "",
            tool_calls=[
                {
                    "id": f"c{i}",
                    "type": "function",
                    "function": {
                        "name": "shell",
                        "arguments": json.dumps({"command": command}),
                    },
                }
                for i, command in enumerate(commands)
            ],
        )

    seen = []
    rounds = 0

    async def generate(messages, **kwargs):
        nonlocal rounds
        if not kwargs["tools"]:
            transcript = json.dumps(messages)
            seen.append(("checkpoint", "SECRET-LINE-A" in transcript, "SECRET-LINE-B" in transcript))
            return ProviderResult("Ran warmup.")
        rounds += 1
        tool_rows = {row["tool_call_id"]: row["content"] for row in messages if row["role"] == "tool"}
        seen.append(("tools-round", rounds, tool_rows))
        if rounds == 1:
            return batch("warmup")
        if rounds == 2:
            return batch("read-a", "read-b")
        return ProviderResult("done")

    bot._generate_response.side_effect = generate
    report = json.loads(asyncio.run(worker.run(msg, tasks=TASKS)))[0]
    assert report["status"] == "reported"
    assert ("checkpoint", False, False) in seen
    final_rows = next(item[2] for item in seen if item[:2] == ("tools-round", 3))
    assert "SECRET-LINE-A " in final_rows["c0"]
    assert "SECRET-LINE-B " in final_rows["c1"]
    assert "[output truncated]" in final_rows["c0"]
    assert "[output truncated]" in final_rows["c1"]


def test_compaction_truncates_oversized_newest_batch_without_summarizing_it(tmp_path):
    bot, msg, _shell, worker = setup(tmp_path)
    base = [{"role": "user", "content": "Read both sources"}]
    newest = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "shell", "arguments": "{}"}},
                {"id": "b", "type": "function", "function": {"name": "shell", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "a", "content": "FIRST " + '雪\\"' * 10000},
        {"role": "tool", "tool_call_id": "b", "content": "SECOND " + '雪\\"' * 10000},
    ]
    chunks = [[{"role": "user", "content": "Earlier work"}], newest]

    async def generate(messages, **kwargs):
        assert kwargs["tools"] == []
        assert "FIRST" not in json.dumps(messages)
        assert "SECOND" not in json.dumps(messages)
        return ProviderResult("Earlier work completed.")

    bot._generate_response.side_effect = generate
    compacted = asyncio.run(worker._compact_context(msg, base, chunks, 8000, None, bot.ai_provider, 4096))
    assert len(json.dumps(base + [row for chunk in compacted for row in chunk])) <= 8000
    assert compacted[-1][0] == newest[0]
    for row, original, prefix in zip(compacted[-1][1:], newest[1:], ("FIRST ", "SECOND ")):
        assert row["tool_call_id"] == original["tool_call_id"]
        assert row["content"].startswith(prefix)
        assert row["content"].endswith("[... output truncated to fit the subagent context]")
        assert len(row["content"]) < len(original["content"])

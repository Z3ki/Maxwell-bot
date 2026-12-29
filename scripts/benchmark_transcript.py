#!/usr/bin/env python3
"""Compare transcript CPU and output hashes on the same synthetic rows.

Run this script with the same Python environment on each revision. The hash
covers the provider messages, dynamic tail, selected IDs and remaining budget.
No Discord access, model requests or I/O in the timed loop.
"""

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
import sys
from time import process_time_ns
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from maxwell_core.prompts.conversation import ConversationPromptBuilder  # noqa: E402


def sample(size, iterations):
    host = SimpleNamespace(
        bot_name="Maxwell",
        user=SimpleNamespace(id=1, display_name="Maxwell"),
        _identity={"bot_name": "Maxwell"},
        _control={
            "memory_context_budget": 16000,
            "memory_history_messages": size,
            "tool_history_messages": 50,
        },
        _reactions_annotation_for=lambda row: row.get("reactions", ""),
    )
    hooks = SimpleNamespace(
        prompt_budget_chars=lambda _: 96000,
        message_content_chars=lambda message: len(message["content"]),
    )
    builder = ConversationPromptBuilder(host, hooks)
    message = SimpleNamespace(channel=SimpleNamespace(id=9), guild=None, id=-1)
    rows = []
    for i in range(size):
        speaker = 1 if i % 8 in (2, 3) else 10 + i % 13
        rows.append(
            {
                "message_id": str(i + 1),
                "timestamp": f"2026-01-01T12:{i // 60:02d}:{i % 60:02d}+00:00",
                "author_id": str(speaker),
                "author": "Maxwell" if speaker == 1 else f"Participant {speaker}",
                "content": f"Row {i} " + "project discussion " * (1 + i % 7),
                "is_tool": i % 20 == 7,
                "reply_to_message_id": str(i) if i % 9 == 1 else "",
                "reactions": "+1" if i % 7 == 0 else "",
                "prompt_format_version": 2,
            }
        )

    def render():
        messages = [{"role": "system", "content": "Synthetic conversation"}]
        tail = []
        selected, remaining = builder._append_transcript(
            message, "Latest question", "", rows, messages, tail, None
        )
        return messages, tail, selected, remaining

    expected = render()
    times = []
    for _ in range(iterations):
        start = process_time_ns()
        result = render()
        times.append((process_time_ns() - start) / 1_000_000)
        if result != expected:
            raise RuntimeError("Non-deterministic transcript")
    messages, tail, selected, remaining = expected
    payload = json.dumps([messages, tail, sorted(selected), remaining]).encode()
    return {
        "rows": size,
        "cpu_median_ms": round(median(times), 3),
        "output_sha256": hashlib.sha256(payload).hexdigest(),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", nargs="+", type=int, default=[50, 250, 1000])
    parser.add_argument("--iterations", type=int, default=50)
    args = parser.parse_args()
    if args.iterations < 1 or any(not 1 <= size <= 1000 for size in args.rows):
        parser.error("Use 1–1000 rows and at least one iteration")
    print(json.dumps([sample(size, args.iterations) for size in args.rows], indent=2))

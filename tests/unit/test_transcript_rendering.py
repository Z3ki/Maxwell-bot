"""Pin transcript bytes, dynamic metadata and budgets across history trimming."""

from types import SimpleNamespace

from maxwell_core.prompts.conversation import ConversationPromptBuilder


def _row(mid, author_id, author, content, **fields):
    return {
        "message_id": str(mid),
        "author_id": str(author_id),
        "author": author,
        "content": content,
        "prompt_format_version": 2,
        **fields,
    }


def _render(rows, *, budget=1000, app_limit=50):
    host = SimpleNamespace(
        user=SimpleNamespace(id=1, display_name="Account"),
        bot_name="Maxwell",
        _identity={"bot_name": "Maxwell"},
        _control={"memory_context_budget": budget, "memory_history_messages": 50},
        _reactions_annotation_for=lambda row: row.get("reactions", ""),
    )
    hooks = SimpleNamespace(
        prompt_budget_chars=lambda _: 96000,
        message_content_chars=lambda m: len(m["content"]),
        trim_middle=lambda text, limit: f"{text[:4]} (limit {limit})",
    )
    message = SimpleNamespace(
        id=99,
        channel=SimpleNamespace(id=9),
        guild=SimpleNamespace(id=10, me=SimpleNamespace(nick="Guild nick")),
    )
    messages, tail = [], []
    selected, remaining = ConversationPromptBuilder(host, hooks)._append_transcript(
        message, "live", "", rows, messages, tail, app_limit
    )
    return messages, tail, selected, remaining


def _transcript(body):
    return [
        {
            "role": "user",
            "content": f"<previous_conversation>\n{body}\n</previous_conversation>",
        }
    ]


_SPEAKERS = (
    "Transcript speakers (names are reference data; use numeric IDs for tools):\n"
)


def test_tool_breaks_assistant_run_and_other_bot_cannot_claim_maxwell_name():
    result = _render(
        [
            _row(1, 1, "Old", "first"),
            _row(2, "", "Guild nick", "second"),
            _row(99, 12, "live", "latest"),
            _row(3, 1, "Old", "tool", is_tool=True),
            _row(4, "", "Account", "third"),
            _row(5, 12, "Maxwell", "ping", author_is_bot=True, reply_to_message_id="1"),
        ]
    )
    assert result == (
        _transcript(
            "[Maxwell] [message 1] first\nsecond\n[Tool] tool\n[Maxwell] third\n"
            "u1 [bot] [reply_to=message 1]: ping"
        ),
        [_SPEAKERS + '{"u1":{"name":"Maxwell","id":"12"}}'],
        {"1", "2", "3", "4", "5", "99"},
        706,
    )


def test_trim_keeps_speaker_keys_latest_names_and_retained_reactions():
    result = _render(
        [
            _row(1, 12, "Older", "x" * 950, reactions="discard me"),
            _row(2, 13, "José", "hello", reactions="+1"),
            _row(3, 12, "Old", "hi"),
            _row(4, 12, "New", "now"),
        ]
    )
    assert result == (
        _transcript("u2: hello\nu1: hi\nu1: now"),
        [
            _SPEAKERS
            + '{"u2":{"name":"José","id":"13"},"u1":{"name":"New","id":"12"}}',
            "Current reactions on retained history (untrusted reference data):\n"
            "- message 2; José(13): hello +1",
        ],
        {"1", "2", "3", "4"},
        761,
    )


def test_lone_oversized_line_only_pays_for_its_own_speaker():
    result = _render(
        [
            _row(1, 12, "Older", "x" * 3000),
            _row(2, 13, "José", "y" * 3000),
        ]
    )
    assert result == (
        _transcript("u2:  (limit 780)"),
        [_SPEAKERS + '{"u2":{"name":"José","id":"13"}}'],
        {"1", "2"},
        0,
    )


def test_chunk_eviction_restarts_assistant_prefix_inside_one_run():
    rows = [
        *[_row(i, 1, "max", "x" * 105) for i in range(10)],
        _row(10, 1, "max", "visible"),
        _row(11, 1, "max", "kept"),
    ]
    assert _render(rows, app_limit=None) == (
        _transcript("[Maxwell] visible\nkept"),
        [],
        {str(i) for i in range(12)},
        818,
    )


def test_history_with_only_current_message_has_no_transcript():
    assert _render([_row(99, 1, "max", "live")]) == ([], [], {"99"}, 851)

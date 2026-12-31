"""Recovery of tool calls a model wrote as visible text instead of tool_calls.

Maxwell only ever advertises native ``tools=``, but models keep answering in
their own text dialect anyway. Before recovery both outcomes were wrong: a
dialect the scrubber recognized was deleted (the reply vanished and the turn
went silent) and one it did not recognize was posted to the channel as a raw
parameter dump — the "reasoning … content … reply true" the user kept seeing
in chat.

These tests pin every dialect we have actually observed, plus the negative
cases that must NOT be mistaken for a tool call.
"""

import json
from bot import KNOWN_TOOL_NAMES, MaxwellBot
from tooling.schemas import recover_text_tool_calls


def _recover(text):
    calls, leftover = recover_text_tool_calls(text, KNOWN_TOOL_NAMES)
    decoded = [
        (c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls
    ]
    return decoded, leftover


# ---- dialects that must be recovered ----


def test_recovers_glm_arg_key_block():
    calls, leftover = _recover(
        "<tool_call>send_message\n"
        "<arg_key>reasoning</arg_key><arg_value>answering directly</arg_value>\n"
        "<arg_key>content</arg_key><arg_value>nadie dijo eso</arg_value>\n"
        "<arg_key>reply</arg_key><arg_value>true</arg_value>\n"
        "</tool_call>"
    )
    assert calls == [
        (
            "send_message",
            {
                "reasoning": "answering directly",
                "content": "nadie dijo eso",
                "reply": True,
            },
        )
    ]
    assert leftover == ""


def test_recovers_qwen_function_equals_block():
    calls, leftover = _recover(
        "<function=send_message>\n"
        "<parameter=reasoning>\nanswering\n</parameter>\n"
        "<parameter=content>\nhola\n</parameter>\n"
        "<parameter=reply>\nfalse\n</parameter>\n"
        "</function>"
    )
    assert calls == [
        ("send_message", {"reasoning": "answering", "content": "hola", "reply": False})
    ]
    assert leftover == ""


def test_recovers_dsml_invoke_block():
    calls, _ = _recover(
        '<｜｜DSML｜｜invoke name="send_message">'
        '<｜｜DSML｜｜parameter name="reasoning" string="true">why</｜｜DSML｜｜parameter>'
        '<｜｜DSML｜｜parameter name="content" string="true">hola</｜｜DSML｜｜parameter>'
        "</｜｜DSML｜｜invoke>"
    )
    assert calls == [("send_message", {"reasoning": "why", "content": "hola"})]


def test_recovers_bare_arg_pair_dump():
    calls, leftover = _recover(
        "send_message<arg>reasoning</arg>why</arg><arg>content</arg>ну ладно</arg>"
    )
    assert calls == [("send_message", {"reasoning": "why", "content": "ну ладно"})]
    assert leftover == ""


def test_recovers_bare_json_call_and_keeps_surrounding_prose():
    calls, leftover = _recover(
        'sure thing\n{"name":"react","arguments":{"reasoning":"funny","emoji":"😂"}}'
    )
    assert calls == [("react", {"reasoning": "funny", "emoji": "😂"})]
    assert leftover == "sure thing"


def test_recovers_harmony_channel_call_without_leaving_markers():
    calls, leftover = _recover(
        "<|start|>assistant<|channel|>commentary to=functions.web_search "
        '<|constrain|>json<|message|>{"reasoning":"current info","query":"maxwell",'
        '"max_results":"5"}'
    )
    assert calls == [
        ("web_search", {"reasoning": "current info", "query": "maxwell", "max_results": 5})
    ]
    assert leftover == ""


def test_recovers_tagless_key_value_ladder():
    """The exact shape users saw in chat once a renderer ate the tags."""
    calls, leftover = _recover(
        "reasoning\n"
        "She is clarifying she didn't send the image.\n"
        "content\n"
        "nadie dijo que mandaste la foto\n"
        "reply\n"
        "true"
    )
    assert calls == [
        (
            "send_message",
            {
                "reasoning": "She is clarifying she didn't send the image.",
                "content": "nadie dijo que mandaste la foto",
                "reply": True,
            },
        )
    ]
    assert leftover == ""


def test_recovers_several_calls_in_declared_order():
    calls, _ = _recover(
        "<tool_call>web_search\n"
        "<arg_key>query</arg_key><arg_value>weather</arg_value></tool_call>\n"
        "<tool_call>send_message\n"
        "<arg_key>content</arg_key><arg_value>checking…</arg_value></tool_call>"
    )
    assert [name for name, _ in calls] == ["web_search", "send_message"]


def test_recovers_python_call_form():
    """Verbatim from a channel: the whole dump was posted as the reply."""
    calls, leftover = _recover(
        "send_message(reasoning=shaiev is repeating my name suggestion so "
        "i'll riff on it briefly in the same banter, content=quedó santo de "
        "entrada pa, ya tenés el aura de profeta y de troll al mismo tiempo "
        "jajajaj, reasoning=shaiev is repeating my name suggestion so i'll "
        "riff on it briefly in the same banter)"
    )
    assert calls == [
        (
            "send_message",
            {
                "reasoning": (
                    "shaiev is repeating my name suggestion so i'll riff on "
                    "it briefly in the same banter"
                ),
                # The commas inside the value must not split it: splitting on
                # every comma truncated the reply at "pa".
                "content": (
                    "quedó santo de entrada pa, ya tenés el aura de profeta "
                    "y de troll al mismo tiempo jajajaj"
                ),
            },
        )
    ]
    assert leftover == ""


def test_a_repeated_key_keeps_the_first_value():
    calls, _ = _recover("send_message(content=el bueno, content=el eco)")
    assert calls[0][1]["content"] == "el bueno"


def test_quoted_values_lose_their_quotes():
    calls, _ = _recover('send_message(content="hola, que tal", reply=true)')
    assert calls[0][1] == {"content": "hola, que tal", "reply": True}


def test_a_smiley_does_not_close_the_call():
    """Every one of his rooms is full of these."""
    calls, leftover = _recover("send_message(reasoning=x, content=mira esto :) jaja)")
    assert calls[0][1]["content"] == "mira esto :) jaja"
    assert leftover == ""


def test_nested_parens_in_a_value_survive():
    calls, _ = _recover("send_message(content=mira (esto) y esto)")
    assert calls[0][1]["content"] == "mira (esto) y esto"


def test_an_unclosed_call_still_beats_posting_the_dump():
    calls, _ = _recover("send_message(content=no cerro el parentesis")
    assert calls[0][1]["content"] == "no cerro el parentesis"


def test_a_paren_call_with_no_args_is_recovered():
    calls, _ = _recover("no_response(reasoning=nothing here is for me)")
    assert calls == [("no_response", {"reasoning": "nothing here is for me"})]


def test_prose_around_a_paren_call_is_kept():
    calls, leftover = _recover("bueno\nsend_message(content=ya va)\nlisto")
    assert calls[0][1]["content"] == "ya va"
    assert "bueno" in leftover and "listo" in leftover


# ---- values arrive as text and must be cast to the declared type ----


def test_reply_false_is_a_bool_not_a_truthy_string():
    calls, _ = _recover(
        "<tool_call>send_message<arg_key>content</arg_key><arg_value>hi</arg_value>"
        "<arg_key>reply</arg_key><arg_value>false</arg_value></tool_call>"
    )
    assert calls[0][1]["reply"] is False


def test_integer_params_are_cast():
    calls, _ = _recover(
        "<tool_call>search_messages<arg_key>query</arg_key><arg_value>cats</arg_value>"
        "<arg_key>limit</arg_key><arg_value>3</arg_value></tool_call>"
    )
    assert calls[0][1]["limit"] == 3


# ---- negatives: ordinary text must survive untouched ----


def test_plain_reply_is_left_alone():
    text = "nadie dijo que mandaste la foto, la imagen es de walter"
    assert _recover(text) == ([], text)


def test_json_in_prose_is_not_a_tool_call():
    text = 'the config is {"name": "bob"} basically'
    assert _recover(text) == ([], text)


def test_a_function_call_in_prose_is_not_a_tool_call():
    text = "i ran build(x=1) and it worked"
    assert _recover(text) == ([], text)


def test_naming_a_tool_in_prose_is_not_a_call():
    text = "the function send_message is what posts stuff"
    assert _recover(text) == ([], text)


def test_a_paren_call_with_undeclared_keys_only_is_ignored():
    """Keys must be real parameters, so prose can't invent arguments."""
    text = "send_message(frobnicate=1)"
    assert _recover(text) == ([], text)


def test_unknown_tool_name_is_not_recovered():
    text = "<function=frobnicate><parameter=x>1</parameter></function>"
    assert _recover(text) == ([], text)


def test_fenced_example_is_not_dispatched():
    text = (
        "the format is:\n```\n<tool_call>send_message\n"
        "<arg_key>content</arg_key><arg_value>hi</arg_value>\n</tool_call>\n```"
    )
    assert _recover(text) == ([], text)


def test_json_only_fence_is_recovered():
    """Grok wraps real tool JSON in a json fence; that is a call, not a quote."""
    text = (
        '```json\n{"name":"send_message","arguments":{"content":"nadie dijo eso"}}\n```'
    )
    calls, leftover = _recover(text)
    assert calls == [("send_message", {"content": "nadie dijo eso"})]
    assert leftover == ""


def test_json_fence_with_extra_prose_is_not_a_call():
    text = (
        "the payload looks like:\n"
        '```json\n{"name":"send_message","arguments":{"content":"hi"}}\n'
        "not this though\n```"
    )
    assert _recover(text) == ([], text)


def test_openai_typed_function_json_is_recovered():
    text = (
        '{"type":"function","function":{"name":"send_message",'
        '"arguments":{"content":"hola"}}}'
    )
    calls, leftover = _recover(text)
    assert calls == [("send_message", {"content": "hola"})]
    assert leftover == ""


def test_message_starting_with_a_param_word_is_not_a_ladder():
    """A tagless ladder needs bare key lines, not a word used in a sentence."""
    text = "content is king, reply when you can"
    assert _recover(text) == ([], text)


def test_tagless_ladder_needs_content():
    text = "reasoning\nbecause I felt like it"
    assert _recover(text) == ([], text)


# ---- wiring: the bot prefers native calls and only then recovers ----


class _Bot:
    """Minimal stand-in carrying the real method under test."""

    def __init__(self, tools_enabled=True):
        self._control = {"tools_enabled": tools_enabled}

    _recover_text_tool_calls = MaxwellBot._recover_text_tool_calls


def test_recovery_returns_provider_shaped_calls():
    bot = _Bot()
    calls, text = bot._recover_text_tool_calls(
        "<tool_call>send_message<arg_key>content</arg_key>"
        "<arg_value>hola</arg_value></tool_call>"
    )
    assert [c["function"]["name"] for c in calls] == ["send_message"]
    assert json.loads(calls[0]["function"]["arguments"]) == {"content": "hola"}
    assert text == ""


def test_recovery_leaves_a_plain_reply_untouched():
    bot = _Bot()
    assert bot._recover_text_tool_calls("hola que tal") == ([], "hola que tal")


def test_recovery_is_skipped_when_tools_are_disabled():
    bot = _Bot(tools_enabled=False)
    text = "<tool_call>send_message<arg_key>content</arg_key><arg_value>hola</arg_value></tool_call>"
    assert bot._recover_text_tool_calls(text) == ([], text)


def test_recovers_namespaced_atem_invoke_blocks():
    text = (
        "hola<atem:function_calls>\n"
        '<atem:invoke name="default.send_message">\n'
        '<atem:parameter name="content">hola</atem:parameter>\n'
        '<atem:parameter name="reply">true</atem:parameter>\n'
        "</atem:invoke>\n</atem:function_calls>"
    )
    (calls, leftover) = _recover(text)
    assert calls == [("send_message", {"content": "hola", "reply": True})]
    assert leftover.strip().startswith("hola")
    assert "<atem:invoke" not in leftover


def test_unknown_namespaced_call_is_scrubbed_not_posted():
    from maxwell_core.transport.output_safety import strip_model_artifact_leaks

    text = (
        "ok<atem:function_calls>\n"
        '<atem:invoke name="default.reboot">\n'
        '<atem:parameter name="target">prod</atem:parameter>\n'
        "</atem:invoke>\n</atem:function_calls>"
    )
    cleaned = strip_model_artifact_leaks(text)
    assert "atem:" not in cleaned
    assert "invoke" not in cleaned
    assert "parameter" not in cleaned


def test_recovery_uses_live_parameters_when_catalog_is_stale(monkeypatch):
    """A plugin param shown to the model must survive text recovery.

    Native publication reads the live tool schema. The static catalog can lag
    behind, and treating that lag as the recovery allowlist drops the call so
    the parameter dump is posted as the reply.
    """
    from tooling import schemas as tool_schemas
    from maxwell_core.tools import registry as registry_mod
    from maxwell_core.tools.registry import ToolRegistry
    from maxwell_core.tools.spec import spec_from_tool

    class LiveTool:
        def get_parameters(self):
            return {
                "type": "object",
                "properties": {
                    "site_name": {"type": "string"},
                    "public": {"type": "boolean"},
                },
            }

    catalog = {
        "live_recovery_probe": {
            "type": "object",
            "properties": {"title": {"type": "string"}},
        }
    }
    monkeypatch.setattr(tool_schemas, "TOOL_PARAMETERS", catalog)
    registry = ToolRegistry()
    registry.register(spec_from_tool(LiveTool(), name="live_recovery_probe", plugin="test"))
    monkeypatch.setattr(registry_mod, "_GLOBAL", registry)
    calls, leftover = recover_text_tool_calls(
        "live_recovery_probe(site_name=hello world, public=true)",
        known_names={"live_recovery_probe"},
    )
    assert leftover == ""
    assert calls
    assert json.loads(calls[0]["function"]["arguments"]) == {
        "site_name": "hello world",
        "public": True,
    }

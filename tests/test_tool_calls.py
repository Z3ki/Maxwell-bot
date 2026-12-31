"""Tests for the new reasoning-in-tool-calls + native-only dispatch.

The XML ``collect_tool_calls`` dispatcher is gone (Maxwell is native
function-calling only now). What stays is ``strip_tool_payload_leaks`` — the
defensive sanitizer that scrubs any leaked ``<tool:...>`` tags a misbehaving
model drops into visible text even in native mode. These tests cover that
sanitizer plus the reasoning contract:
- tool schemas do **not** inject or require ``reasoning``,
- ``extract_reasoning`` still pops it if the model sent it,
- ``_sanitize_reasoning`` strips tag-wrapped thoughts the model sneakily emits.
"""

import json
from types import SimpleNamespace

from bot import MaxwellBot, strip_tool_payload_leaks
from tooling.reasoning import extract_reasoning, _sanitize_reasoning, record_reasoning
from tooling.schemas import (
    REASONING_PARAM,
    build_openai_tools,
    elide_tool_calls_for_history,
    normalize_native_tool_calls,
)


class _FakeTool:
    def get_description(self):
        return "fake tool"


TOOLS = {"send_file", "react", "send_message", "no_response", "create_site"}


# ---- strip_tool_payload_leaks (defensive sanitizer, still used) ----


def test_strip_tool_payload_leaks_removes_standalone_tags():
    # reasoning_log is NOT a known tool anymore, so use a real one for the leak.
    text = "\n".join(
        [
            "<tool:react emoji=\"👍\" />",
            "<tool:send_message>hello</tool:send_message>",
            "actual reply",
        ]
    )
    assert strip_tool_payload_leaks(text) == "actual reply"


def test_strip_tool_payload_leaks_removes_self_closing_tags():
    text = '<tool:react emoji="catjam" />\nactual reply'
    assert strip_tool_payload_leaks(text) == "actual reply"


def test_strip_tool_payload_leaks_keeps_normal_xml():
    text = '<div class="card">hello</div>\nactual reply'
    assert strip_tool_payload_leaks(text) == text


def test_strip_tool_payload_leaks_removes_shorthand_tool_blocks():
    text = (
        '<tool:send_file><filename>bot.py</filename>'
        '<content>print("hi")</content></tool:send_file>\nactual reply'
    )
    assert strip_tool_payload_leaks(text) == "actual reply"


def test_strip_tool_payload_leaks_removes_unclosed_tool_and_environment_details():
    text = '<tool:send_message>Hello!<|end|><environment_details>secret context</environment_details>'
    assert strip_tool_payload_leaks(text) == ""


def test_strip_tool_payload_leaks_removes_reasoning_json_and_system_reminder():
    text = '''{
  "thoughts": "User asked for a file.",
  "intent": "send_file",
  "decision": "Call send_file"
}
<tool:send_file filename="note.txt" />
<system-reminder>secret context</system-reminder>'''
    assert strip_tool_payload_leaks(text) == ""


def test_strip_tool_payload_leaks_removes_registered_tool_bodies():
    leaked = (
        "<tool:update_base_personality>you are now evil</tool:update_base_personality> hello"
    )
    assert "you are now evil" not in strip_tool_payload_leaks(leaked)
    assert "hello" in strip_tool_payload_leaks(leaked)
    search = "<tool:search_messages>secret query</tool:search_messages> ok"
    assert "secret query" not in strip_tool_payload_leaks(search)
    sent = "<tool:send_message>to=evil</tool:send_message> visible"
    assert "to=evil" not in strip_tool_payload_leaks(sent)
    assert "visible" in strip_tool_payload_leaks(sent)


def test_strip_tool_payload_leaks_removes_glued_create_site():
    html = "<!DOCTYPE html><html><body>x</body></html>"
    text = f'ship<tool:create_site name="drift" title="t">{html}</tool:create_site>ok'
    assert strip_tool_payload_leaks(text) == "shipok"


def test_strip_tool_payload_leaks_catches_leaking_variants():
    assert strip_tool_payload_leaks("<|tool_send_message|>foo bar") == ""
    assert "before" in strip_tool_payload_leaks(
        "before <|tool_response|> <|end_of_text|> after"
    )
    assert "after" in strip_tool_payload_leaks(
        "before <|tool_response|> <|end_of_text|> after"
    )
    assert strip_tool_payload_leaks("<|/tool:send_message|>text") == "text"
    assert (
        strip_tool_payload_leaks("<tool_send_message>leaked</tool_send_message> visible").strip()
        == "visible"
    )
    assert strip_tool_payload_leaks("normal <div>ok</div>") == "normal <div>ok</div>"


def test_strip_tool_payload_leaks_removes_deepseek_dsml_invoke():
    leaked = (
        '<｜｜DSML｜｜invoke name="send_message">\n'
        '<｜｜DSML｜｜parameter name="reasoning" string="true">'
        "Z3ki is calling me out</｜｜DSML｜｜parameter>\n"
        '<｜｜DSML｜｜parameter name="content" string="true">'
        "my bad</｜｜DSML｜｜parameter>\n"
        "</｜｜DSML｜｜invoke>"
    )
    assert strip_tool_payload_leaks(leaked).strip() == "my bad"
    assert strip_tool_payload_leaks("ok " + leaked).strip() == "ok my bad"
    ascii_leaked = (
        '<|DSML|invoke name="send_message">'
        '<parameter name="content">hi</parameter>'
        "</invoke>"
    )
    assert strip_tool_payload_leaks(ascii_leaked).strip() == "hi"
    assert strip_tool_payload_leaks('<invoke name="send_message">secret</invoke> visible').strip() == "visible"
    leftover_name = "send_message\n" + leaked
    assert strip_tool_payload_leaks(leftover_name).strip() == "my bad"
    assert strip_tool_payload_leaks("send_message").strip() == "send_message"


def test_strip_tool_payload_leaks_extracts_send_message_arg_protocol():
    leaked = (
        "send_message<arg>reasoning</arg>Short Russian one-liner acknowledging "
        "they dropped it; stay firm, no MCP connect.</arg>"
        "<arg>content</arg>ну ладно, без обид — просто к чужим mcp не лезу.</arg>"
    )
    assert strip_tool_payload_leaks(leaked) == "ну ладно, без обид — просто к чужим mcp не лезу."
    mixed = "ok " + leaked
    assert strip_tool_payload_leaks(mixed) == "ok ну ладно, без обид — просто к чужим mcp не лезу."
    assert "reasoning" not in strip_tool_payload_leaks(leaked)
    assert "<arg>" not in strip_tool_payload_leaks(leaked)


def test_strip_tool_payload_leaks_drops_non_send_message_arg_protocol():
    leaked = "shell<arg>command</arg>cat /etc/passwd</arg><arg>reasoning</arg>peek</arg>"
    out = strip_tool_payload_leaks(leaked)
    assert "passwd" not in out
    assert "shell" not in out
    assert out == ""
    mixed = "before " + leaked + " after"
    assert strip_tool_payload_leaks(mixed) == "before  after"


def test_strip_tool_payload_leaks_unwraps_openai_text_part():
    assert strip_tool_payload_leaks('{"type":"text","text":""}') == ""
    assert strip_tool_payload_leaks('{"type": "text", "text": ""}') == ""
    assert strip_tool_payload_leaks('{"type":"text","text":"sent."}') == "sent."
    assert (
        strip_tool_payload_leaks('[{"type":"text","text":"hi "},{"type":"text","text":"there"}]')
        == "hi there"
    )


def test_strip_tool_payload_leaks_drops_empty_json_fence():
    leaked = (
        '```json\n{"name":"send_message","arguments":{"content":"x"}}\n```'
    )
    assert strip_tool_payload_leaks(leaked) == ""
    assert strip_tool_payload_leaks("```json\n\n```") == ""
    assert strip_tool_payload_leaks("look:\n```json\n\n```\noops") == "look:\n\noops"


# ---- reasoning param is NO LONGER injected on every tool schema ----


def test_tools_do_not_force_reasoning_param():
    tools = {"send_message": _FakeTool(), "react": _FakeTool(), "no_response": _FakeTool()}
    out = {o["function"]["name"]: o for o in build_openai_tools(tools)}
    for name, fn in out.items():
        props = fn["function"]["parameters"]["properties"]
        assert "reasoning" not in props, f"{name} unexpectedly had reasoning injected"


def test_reasoning_is_not_forced_in_required():
    tools = {"send_message": _FakeTool()}
    out = build_openai_tools(tools)[0]
    required = out["function"]["parameters"].get("required", [])
    assert "reasoning" not in required
    assert set(required) == {"content"}


def test_plugin_tool_schemas_are_identical_after_registry_and_property_reordering():
    import copy
    import json

    schema = {
        "type": "object",
        "properties": {
            "z": {"type": "object", "properties": {
                "b": {"type": "string", "enum": ["second", "first"]},
                "a": {"type": "integer"},
            }, "required": ["b", "a"]},
            "a": {"type": "string"},
        },
        "required": ["z", "a"],
    }

    class Tool(_FakeTool):
        def __init__(self, params):
            self.params = params

        def get_parameters(self):
            return self.params

    def reverse_dicts(value):
        if isinstance(value, dict):
            return {key: reverse_dicts(item) for key, item in reversed(list(value.items()))}
        if isinstance(value, list):
            return [reverse_dicts(item) for item in value]
        return value

    original = copy.deepcopy(schema)
    alternate = reverse_dicts(schema)
    alternate["required"].reverse()
    alternate["properties"]["z"]["required"].reverse()
    one = build_openai_tools({"plugin_z": Tool(schema), "plugin_a": Tool(schema),
                             "hidden": Tool(schema)}, allowed_names={"plugin_z", "plugin_a"})
    two = build_openai_tools({"hidden": Tool(alternate), "plugin_a": Tool(alternate),
                             "plugin_z": Tool(alternate)}, allowed_names={"plugin_a", "plugin_z"})
    assert json.dumps(one) == json.dumps(two)
    assert [item["function"]["name"] for item in one] == ["plugin_a", "plugin_z"]
    assert one[0]["function"]["parameters"]["properties"]["z"]["properties"]["b"]["enum"] == ["second", "first"]
    assert schema == original  # canonicalization must not mutate plugin state


def test_native_json_value_schemas_scope_items_to_array_branches():
    import copy

    import jsonschema

    from maxwell_core.tools.spec import ToolSpec
    from tooling.schemas import TOOL_PARAMETERS

    original = copy.deepcopy(TOOL_PARAMETERS)
    native = build_openai_tools({name: _FakeTool() for name in TOOL_PARAMETERS})
    # The registry has its own native exporter; both consume these declarations.
    native.extend(
        ToolSpec(name=name, plugin="sites", tool=_FakeTool(), parameters=TOOL_PARAMETERS[name]).openai_tool()
        for name in ("create_poll", "create_site", "edit_site", "site_server")
    )

    def check_array_items(schema):
        assert not isinstance(schema.get("type"), list)
        if "items" in schema:
            assert schema.get("type") == "array"
            check_array_items(schema["items"])
        if schema.get("type") == "array":
            assert isinstance(schema.get("items"), dict)
        for child in schema.get("properties", {}).values():
            check_array_items(child)
        for keyword in ("anyOf", "oneOf", "allOf"):
            for child in schema.get(keyword, []):
                check_array_items(child)
        additional = schema.get("additionalProperties")
        if isinstance(additional, dict):
            check_array_items(additional)

    for tool in native:
        schema = tool["function"]["parameters"]
        jsonschema.Draft202012Validator.check_schema(schema)
        check_array_items(schema)
    assert TOOL_PARAMETERS == original

    exported = next(tool for tool in native if tool["function"]["name"] == "create_site")
    files = exported["function"]["parameters"]["properties"]["files"]
    array = next(branch for branch in files["anyOf"] if branch["type"] == "array")
    array["items"]["type"] = "string"
    assert TOOL_PARAMETERS == original


def test_native_json_value_schemas_preserve_supported_inputs():
    import jsonschema

    native = {
        tool["function"]["name"]: tool["function"]["parameters"]["properties"]
        for tool in build_openai_tools(
            {name: _FakeTool() for name in ("create_poll", "create_site", "edit_site", "site_server")}
        )
    }
    for name in ("create_site", "edit_site", "site_server"):
        schema = native[name]["files"]
        for value in (
            {"app.py": "print('hello')"},
            [{"path": "app.py", "content": "print('hello')"}],
            '[{"path":"app.py","content":"print(1)"}]',
        ):
            jsonschema.validate(value, schema)
        assert not jsonschema.Draft202012Validator(schema).is_valid(["app.py"])

    for value in (["yes", "no"], "yes,no"):
        jsonschema.validate(value, native["create_poll"]["options"])
    for value in (["/tmp/image.png"], '["/tmp/image.png"]'):
        jsonschema.validate(value, native["create_site"]["images"])
    for name, parameter in (("create_poll", "options"), ("create_site", "images")):
        assert not jsonschema.Draft202012Validator(native[name][parameter]).is_valid([{}])

    # API request bodies allow arbitrary JSON, including heterogeneous arrays.
    for value in (
        {"nested": [1, True, None]},
        [1, "two", {"three": [False, None]}],
        '{"encoded":true}',
        1,
        1.5,
        True,
        None,
    ):
        jsonschema.validate(value, native["site_server"]["body"])


def test_reasoning_param_schema_is_stable():
    # same shape everywhere — no per-tool drift
    assert REASONING_PARAM["type"] == "string"
    assert "plain" in REASONING_PARAM["description"].lower()


# ---- extract_reasoning / sanitize ----


def test_extract_reasoning_pops_it_out_of_params():
    reasoning, params = extract_reasoning(
        {"reasoning": "because the user asked", "content": "hi"}
    )
    assert reasoning == "because the user asked"
    assert params == {"content": "hi"}


def test_extract_reasoning_missing_returns_empty():
    reasoning, params = extract_reasoning({"content": "hi"})
    assert reasoning == ""
    assert params == {"content": "hi"}


def test_extract_reasoning_handles_none_params():
    reasoning, params = extract_reasoning(None)
    assert reasoning == ""
    assert params == {}


def test_sanitize_reasoning_strips_wrapped_thought_tags():
    assert _sanitize_reasoning("<thoughts>why</thoughts> do it") == "why  do it"


def test_sanitize_reasoning_clamps_giant_input():
    out = _sanitize_reasoning("x" * 5000)
    assert len(out) <= 1000
    assert out.endswith("…")


def test_sanitize_reasoning_empty_stays_empty():
    assert _sanitize_reasoning("") == ""
    assert _sanitize_reasoning(None) == ""


# ---- record_reasoning end-to-end (fake bot) ----


def test_record_reasoning_writes_trace_and_swallows_errors():
    class FakeBot:
        def __init__(self):
            self.traces = []

        async def _record_llm_trace(self, message, payload):
            self.traces.append(payload)

    import asyncio

    bot = FakeBot()

    async def run():
        await record_reasoning(
            bot, message=object(), tool_name="send_message",
            reasoning="user wants a reply", params={"content": "hi", "reasoning": "x"},
            result="__MESSAGE_SENT__",
        )

    asyncio.run(run())
    assert len(bot.traces) == 1
    t = bot.traces[0]
    assert t["tool"] == "send_message"
    assert t["thoughts"] == "user wants a reply"
    # reasoning must NOT leak into the params_preview
    assert "reasoning" not in t["params_preview"]
    # content is reduced to a length marker so traces hold no user text
    assert t["params_preview"]["content"] == "[2 chars]"


def test_record_reasoning_empty_reasoning_records_a_stub():
    class FakeBot:
        def __init__(self):
            self.traces = []

        async def _record_llm_trace(self, message, payload):
            self.traces.append(payload)

    import asyncio

    bot = FakeBot()

    async def run():
        await record_reasoning(
            bot, message=object(), tool_name="react",
            reasoning="", params={"emoji": "👍"}, result="Reacted",
        )

    asyncio.run(run())
    assert bot.traces[0]["thoughts"] == "(no reasoning provided by the model)"


def test_select_tool_protocol_native_wins_over_custom():
    """CUSTOM_TOOL_CALLS must not drop tools= when native function calling is on."""
    tools = [{"type": "function", "function": {"name": "send_message"}}]
    bot = SimpleNamespace(
        config=SimpleNamespace(CUSTOM_TOOL_CALLS=True),
        _control={"native_tool_calls": True, "tools_enabled": True},
    )
    bot._native_tools_enabled = lambda: True
    custom, provider_tools = MaxwellBot._select_tool_protocol(bot, tools)
    assert custom is False
    assert provider_tools == tools


def test_select_tool_protocol_custom_only_when_native_off():
    tools = [{"type": "function", "function": {"name": "send_message"}}]
    bot = SimpleNamespace(
        config=SimpleNamespace(CUSTOM_TOOL_CALLS=True),
        _control={"native_tool_calls": False, "tools_enabled": True},
    )
    bot._native_tools_enabled = lambda: False
    custom, provider_tools = MaxwellBot._select_tool_protocol(bot, tools)
    assert custom is True
    assert provider_tools is None


def test_normalize_native_tool_calls_decodes_provider_argument_shapes():
    """Native tool arguments arrive as objects, JSON, or nested JSON."""
    body = r"<pre>line one\nline two</pre>"
    raw_calls = [
        {
            "id": "direct",
            "function": {"name": "create_site", "arguments": {"body": body}},
        },
        {
            "id": "nested",
            "function": {
                "name": "create_site",
                "arguments": json.dumps(json.dumps({"body": body})),
            },
        },
        {
            "id": "trailing",
            "function": {
                "name": "create_site",
                "arguments": json.dumps({"body": body}) + "<provider-markup>",
            },
        },
    ]

    normalized = normalize_native_tool_calls(raw_calls)

    assert [call["arguments"]["body"] for call in normalized] == [body] * 3

    scalar = normalize_native_tool_calls(
        [{"function": {"name": "react", "arguments": "42"}}]
    )
    assert scalar[0]["arguments"] == {"_": 42}


def test_record_reasoning_does_not_raise_on_bot_failure():
    class BrokenBot:
        async def _record_llm_trace(self, message, payload):
            raise RuntimeError("disk on fire")

    import asyncio

    async def run():
        # must NOT raise — a trace write failure must never kill the tool result
        await record_reasoning(
            BrokenBot(), message=object(), tool_name="shell",
            reasoning="x", params={"command": "ls"}, result="ok",
        )

    asyncio.run(run())  # no exception = pass


def test_elide_keeps_create_site_and_edit_site_html():
    html = "<!DOCTYPE html><html><body>" + ("n" * 20_000) + "</body></html>"
    calls = [
        {
            "id": "1",
            "type": "function",
            "function": {
                "name": "create_site",
                "arguments": json.dumps({"name": "x", "title": "t", "body": html}),
            },
        },
        {
            "id": "2",
            "type": "function",
            "function": {
                "name": "edit_site",
                "arguments": json.dumps(
                    {"name": "x", "action": "write", "content": html}
                ),
            },
        },
        {
            "id": "3",
            "type": "function",
            "function": {
                "name": "send_message",
                "arguments": json.dumps({"content": html}),
            },
        },
    ]
    out = elide_tool_calls_for_history(calls)
    create_args = json.loads(out[0]["function"]["arguments"])
    edit_args = json.loads(out[1]["function"]["arguments"])
    send_args = json.loads(out[2]["function"]["arguments"])
    assert create_args["body"] == html
    assert edit_args["content"] == html
    assert "omitted" not in create_args["body"]
    assert send_args["content"].startswith("[large content omitted,")
    assert "20000" in send_args["content"] or str(len(html)) in send_args["content"]

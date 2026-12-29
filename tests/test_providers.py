import asyncio
import copy
import json
import logging

import pytest

from maxwell.discord.media_payloads import merge_followup_media

from maxwell_core.providers.models import ProviderPolicy

from maxwell_core.providers.error_rules import (
    forbidden_body_fields,
)
from providers import (
    OpenAICompatibleProvider,
    ProviderUsageExhaustedError,
    USAGE_EXHAUSTED_MESSAGE,
    _REJECTED_BODY_FIELDS,
    _is_content_policy_block,
    _is_policy_block_text,
)


def test_tool_followup_keeps_original_media_in_typed_parts():
    provider = OpenAICompatibleProvider("http://vision.test/v1", "vision-model", 10, 0.5)
    provider.available = True
    provider.enable_audio_input = True
    session = FakeSession(FakeResponse())
    provider._session = session
    original = [
        {"b64": "PHOTO", "mime_type": "image/jpeg"},
        {"b64": "VOICE", "mime_type": "audio/wav"},
    ]
    messages = [
        {"role": "user", "content": "Compare the picture with this voice note."},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "lookup", "type": "function",
            "function": {"name": "web_search", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": "lookup", "content": "Found context."},
    ]
    asyncio.run(provider.generate_chat_completion(
        messages, media=merge_followup_media(original, [], ["TOOLPHOTO"])
    ))
    parts = session.payloads[0]["messages"][0]["content"]
    assert {p["image_url"]["url"] for p in parts if p["type"] == "image_url"} == {
        "data:image/jpeg;base64,PHOTO", "data:image/png;base64,TOOLPHOTO",
    }
    assert [p["input_audio"] for p in parts if p["type"] == "input_audio"] == [
        {"data": "VOICE", "format": "wav"}
    ]
    assert all("PHOTO" not in p["text"] and "VOICE" not in p["text"]
               for p in parts if p["type"] == "text")
    assert messages[0]["content"] == "Compare the picture with this voice note."


class _FakeAsyncStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def iter_any(self):
        for chunk in self._chunks:
            yield chunk


def _sse_chunks_for(body):
    if not isinstance(body, dict):
        return []
    choices = body.get("choices") or []
    if not choices:
        return []
    message = choices[0].get("message") or {}
    delta = {"role": message.get("role", "assistant")}
    if "content" in message:
        delta["content"] = message.get("content") or ""
    if message.get("reasoning_content"):
        delta["reasoning_content"] = message["reasoning_content"]
    if message.get("tool_calls"):
        delta["tool_calls"] = [
            {"index": i, **tc} for i, tc in enumerate(message["tool_calls"])
        ]
    frame = {"choices": [{"index": 0, "delta": delta, "finish_reason": "stop"}]}
    return [f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode("utf-8")]


class FakeResponse:
    status = 200

    def __init__(self):
        self.content = _FakeAsyncStream(_sse_chunks_for(self._json_body()))

    def _json_body(self):
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._json_body()

    async def text(self):
        return ""


class FakeNoneJsonResponse(FakeResponse):
    """Returns None from json() — simulates a malformed/empty 200 response."""

    def _json_body(self):
        return None


class FakeToolCallResponse(FakeResponse):
    def _json_body(self):
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": "1"}],
                    }
                }
            ]
        }


class FakeReasoningOnlyResponse(FakeResponse):
    def _json_body(self):
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "pong",
                    }
                }
            ]
        }


class FakeEmptyResponse(FakeResponse):
    """HTTP 200 with a valid assistant envelope but no usable output."""

    def _json_body(self):
        return {"choices": [{"message": {"role": "assistant", "content": ""}}]}


class FakeErrorResponse(FakeResponse):
    def __init__(self, status, text):
        self.status = status
        self._text = text
        self.content = _FakeAsyncStream([])

    async def text(self):
        return self._text


class FakeSession:
    def __init__(self, response=None):
        self.payloads = []
        self.urls = []
        self.closed = False
        self.response = response or FakeResponse()

    def post(self, url, json=None, timeout=None, headers=None, **kwargs):
        self.urls.append(url)
        self.payloads.append(copy.deepcopy(json))
        return self.response


class FakeSequenceSession(FakeSession):
    def __init__(self, responses):
        super().__init__()
        self.responses = list(responses)

    def post(self, url, json=None, timeout=None, headers=None, **kwargs):
        self.urls.append(url)
        self.payloads.append(copy.deepcopy(json))
        return self.responses.pop(0)


def test_request_id_correlates_actual_fallback_without_changing_payload(caplog):
    provider = OpenAICompatibleProvider(
        "http://example.test",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test",
        fallback_model="fallback-model",
    )
    provider.available = True
    session = FakeSession()
    provider._session = session
    with caplog.at_level(logging.INFO, logger="providers"):
        result = asyncio.run(
            provider.generate_response(
                [{"role": "user", "content": "hello"}],
                prefer_fallback=True,
                request_id="42",
            )
        )
    assert result == "ok"
    assert "request_id=42 endpoint=fallback model=fallback-model" in caplog.text
    assert all("request_id" not in payload for payload in session.payloads)


@pytest.mark.parametrize(
    ("name", "sensitive", "expected"),
    [
        ("primary", False, "primary"),
        ("worker", False, "worker"),
        ("fallback", False, "fallback"),
        ("vision", False, "vision"),
        ("byok:private-provider", True, "byok"),
    ],
)
def test_provider_timing_logs_client_role_without_changing_routing(
    caplog, name, sensitive, expected
):
    from maxwell_core.providers.factory import openai_compat_provider

    provider = openai_compat_provider(
        name=name,
        base_url="https://private-endpoint.test/v1",
        model="private-model" if sensitive else "test-model",
        api_key="private-api-key",
        max_tokens=10,
        policy=ProviderPolicy(sensitive_credentials=sensitive),
    )
    provider.available = True
    session = FakeSession()
    provider._session = session
    with caplog.at_level(logging.INFO, logger="providers"):
        result = asyncio.run(
            provider.generate_chat_completion(
                [{"role": "user", "content": "hello"}], request_id="timing-test"
            )
        )
    assert result["content"] == "ok"
    assert session.urls == ["https://private-endpoint.test/v1/chat/completions"]
    assert session.payloads[0]["model"] == ("private-model" if sensitive else "test-model")
    timing_logs = [r.getMessage() for r in caplog.records if "Provider timing" in r.getMessage()]
    assert len(timing_logs) == 2
    assert all(f"endpoint={expected} " in message for message in timing_logs)
    assert "private-api-key" not in caplog.text
    if sensitive:
        assert "private-provider" not in caplog.text
        assert "private-endpoint.test" not in caplog.text
        assert "private-model" not in caplog.text


def test_opencode_go_headers_include_session_id(monkeypatch):
    monkeypatch.setenv("OPENCODE_SESSION", "maxwell-discord")
    provider = OpenAICompatibleProvider(
        "https://opencode.ai/zen/go/v1",
        "deepseek-flash",
        10,
        0.5,
        api_key="sk-test",
        fallback_base_url="http://127.0.0.1:8317/v1",
        fallback_model="grok",
        fallback_api_key="ignored",
    )
    go = provider._headers(provider._endpoints[0])
    assert go["Authorization"] == "Bearer sk-test"
    assert go["x-opencode-session"] == "maxwell-discord"
    local = provider._headers(provider._endpoints[1])
    assert "x-opencode-session" not in local


def test_request_id_survives_tool_protocol_fallback(monkeypatch):
    provider = OpenAICompatibleProvider("http://example.test", "model", 10, 0.5)
    calls = []

    async def complete(_messages, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError("tools is not supported")
        return {"content": "ok"}

    monkeypatch.setattr(provider, "generate_chat_completion", complete)
    result = asyncio.run(
        provider.generate_response(
            [{"role": "user", "content": "hello"}],
            tools=[{"type": "function"}],
            request_id="42",
        )
    )
    assert result == "ok"
    assert [call["request_id"] for call in calls] == ["42", "42"]


def test_generate_chat_completion_model_override():
    provider = OpenAICompatibleProvider("http://example.test", "base-model", 10, 0.5)
    provider.available = True
    session = FakeSession()
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}],
            model="rem-model",
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "ltm_list",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.payloads[0]["model"] == "rem-model"
    assert (
        session.payloads[0]["max_tokens"] == 10
    )  # configured max_tokens always included
    assert session.payloads[0]["tools"][0]["function"]["name"] == "ltm_list"


def test_generate_chat_completion_usage_exhausted_error():
    provider = OpenAICompatibleProvider("http://example.test", "base-model", 10, 0.5)
    provider.available = True
    session = FakeSession(
        FakeErrorResponse(
            429,
            '{"error":{"code":"model_cooldown","message":"All credentials are cooling down"}}',
        )
    )
    provider._session = session

    async def run():
        with pytest.raises(ProviderUsageExhaustedError) as exc_info:
            await provider.generate_chat_completion([{"role": "user", "content": "hi"}])
        assert exc_info.value.user_message == USAGE_EXHAUSTED_MESSAGE

    asyncio.run(run())
    assert len(session.payloads) == 1


def test_generate_chat_completion_falls_back_to_secondary_provider():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        fallback_api_key="fallback-key",
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(503, "down"),
            FakeErrorResponse(503, "down"),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.urls == [
        "http://primary.test/v1/chat/completions",
        "http://primary.test/v1/chat/completions",
        "http://fallback.test/v1/chat/completions",
    ]
    assert session.payloads[0]["model"] == "primary-model"
    assert session.payloads[1]["model"] == "primary-model"
    assert session.payloads[2]["model"] == "fallback-model"
    assert (
        session.payloads[0]["max_tokens"] == 10
    )  # configured max_tokens always included
    assert session.payloads[2]["max_tokens"] == 10
    assert session.payloads[2]["reasoning"] == {"effort": "none"}


_MISTRAL_422 = json.dumps(
    {
        "object": "error",
        "message": {
            "detail": [
                {
                    "type": "extra_forbidden",
                    "loc": ["body", "reasoning"],
                    "msg": "Extra inputs are not permitted",
                },
                {
                    "type": "extra_forbidden",
                    "loc": ["body", "thinking"],
                    "msg": "Extra inputs are not permitted",
                },
            ]
        },
        "type": "invalid_request_error",
    }
)


def test_forbidden_body_fields_reads_mistral_422_locations():
    assert forbidden_body_fields(422, _MISTRAL_422) == ("reasoning", "thinking")
    assert forbidden_body_fields(200, _MISTRAL_422) == ()


def test_byok_strips_fields_a_host_rejects_and_remembers_them():
    base = "https://labs-fields.example/v1"
    model = "labs-leanstral-1-5-1"
    _REJECTED_BODY_FIELDS.pop((base, model), None)
    provider = OpenAICompatibleProvider(
        base,
        model,
        4096,
        0.4,
        api_key="secret-key",
        retry_attempts=1,
        policy=ProviderPolicy(
            sensitive_credentials=True,
            max_request_seconds=30,
            max_response_bytes=65536,
            max_output_tokens=4096,
        ),
    )
    provider.available = True
    session = FakeSequenceSession(
        [FakeErrorResponse(422, _MISTRAL_422), FakeResponse()]
    )
    provider._session = session
    try:
        message = asyncio.run(
            provider.generate_chat_completion(
                [{"role": "user", "content": "Reply with OK."}],
                timeout=20,
                disable_reasoning=True,
            )
        )
    finally:
        _REJECTED_BODY_FIELDS.pop((base, model), None)
    assert message["content"] == "ok"
    assert "reasoning" in session.payloads[0]
    assert "thinking" in session.payloads[0]
    assert "reasoning" not in session.payloads[1]
    assert "thinking" not in session.payloads[1]
    assert session.payloads[1]["reasoning_effort"] == "none"
    assert "secret-key" not in _MISTRAL_422



def test_byok_compatibility_hints_are_credential_scoped(monkeypatch, caplog):
    # A personal provider can reject fields that the same endpoint/model accepts
    # for another account. It cannot change the operator's request defaults.
    import providers as provider_module
    from collections import OrderedDict

    monkeypatch.setattr(provider_module, "_BYOK_COMPATIBILITY", OrderedDict())
    monkeypatch.setattr(provider_module, "_REJECTED_BODY_FIELDS", {})
    monkeypatch.setattr(provider_module, "_REASONING_EFFORT_OFF", set())
    base, model = "https://shared.example/v1", "shared-model"
    secret_field = "private_key_location_123"
    error = json.dumps({
        "detail": [
            {"type": "extra_forbidden", "loc": ["body", "thinking"]},
            {"type": "extra_forbidden", "loc": ["body", secret_field]},
        ],
    })
    invalid_effort = '{"error":{"message":"reasoning_effort invalid option"}}'

    def personal(api_key):
        p = OpenAICompatibleProvider(
            base, model, 4096, api_key=api_key, retry_attempts=1,
            policy=ProviderPolicy(sensitive_credentials=True),
        )
        p.available = True
        return p

    async def request(p, responses):
        p._session = FakeSequenceSession(responses)
        result = await p.generate_response([{"role": "user", "content": "hi"}])
        assert result == "ok"
        return p._session.payloads

    first = asyncio.run(request(personal("account-a"), [
        FakeErrorResponse(422, error), FakeErrorResponse(422, invalid_effort), FakeResponse(),
    ]))
    assert first[0]["thinking"] == {"type": "disabled", "budget_tokens": 0}
    assert "thinking" not in first[-1]
    assert first[-1]["reasoning_effort"] == "off"

    # Another instance for the same real connection benefits without retrying.
    cached = asyncio.run(request(personal("account-a"), [FakeResponse()]))
    assert "thinking" not in cached[0]
    assert cached[0]["reasoning_effort"] == "off"

    # No sharing with a different credential or the operator, even at the same
    # URL/model, and arbitrary provider strings never reach the shared log.
    other = asyncio.run(request(personal("account-b"), [FakeResponse()]))
    operator = OpenAICompatibleProvider(base, model, 4096, api_key="operator")
    operator.available = True
    hosted = asyncio.run(request(operator, [FakeResponse()]))
    for payload in (other[0], hosted[0]):
        assert "thinking" in payload
        assert payload["reasoning_effort"] == "none"
    assert secret_field not in caplog.text
    assert not provider_module._REJECTED_BODY_FIELDS
    assert not provider_module._REASONING_EFFORT_OFF
    assert list(provider_module._BYOK_COMPATIBILITY.values())[0].rejected_fields == {"thinking"}
    assert all(isinstance(k, bytes) and len(k) == 32 for k in provider_module._BYOK_COMPATIBILITY)
    assert "account-a" not in repr(provider_module._BYOK_COMPATIBILITY)


def test_byok_compatibility_cache_is_bounded(monkeypatch):
    import providers as provider_module
    from collections import OrderedDict

    monkeypatch.setattr(provider_module, "_BYOK_COMPATIBILITY", OrderedDict())
    monkeypatch.setattr(provider_module, "_BYOK_COMPATIBILITY_LIMIT", 2)
    p = OpenAICompatibleProvider(
        "https://provider.example/v1", "one", 4096, api_key="private-key",
        policy=ProviderPolicy(sensitive_credentials=True),
    )
    ep = p._endpoint_named("primary")
    # Create distinct learned states, then touch one to exercise LRU eviction.
    for model in ("one", "two"):
        assert p._learn_reasoning_off(ep, model)
    assert p._reasoning_off_learned(ep, "one")
    assert p._learn_reasoning_off(ep, "three")
    assert len(provider_module._BYOK_COMPATIBILITY) == 2
    assert not p._reasoning_off_learned(ep, "two")
    assert p._reasoning_off_learned(ep, "one")
    assert p._reasoning_off_learned(ep, "three")


def test_generate_chat_completion_retries_primary_before_fallback():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        fallback_api_key="fallback-key",
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(503, "down"),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.urls == [
        "http://primary.test/v1/chat/completions",
        "http://primary.test/v1/chat/completions",
    ]
    assert session.payloads[0]["model"] == "primary-model"
    assert session.payloads[1]["model"] == "primary-model"


def test_empty_200_gets_a_rotating_non_streaming_recovery_round():
    """A blank 200 after normal retries must not immediately reach the user."""
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        empty_response_retries=1,
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeEmptyResponse(),
            FakeEmptyResponse(),
            FakeEmptyResponse(),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def no_wait_retry(attempt, *args, **kwargs):
        return attempt < 3

    provider._retry_after_attempt = no_wait_retry

    async def run():
        return await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )

    message = asyncio.run(run())
    assert message["content"] == "ok"
    assert session.urls == [
        "http://primary.test/v1/chat/completions",
        "http://primary.test/v1/chat/completions",
        "http://fallback.test/v1/chat/completions",
        "http://primary.test/v1/chat/completions",
    ]
    assert session.payloads[3]["stream"] is False


def test_prefer_fallback_routes_first_request_to_fallback():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
    )
    provider.available = True
    session = FakeSession()
    provider._session = session

    async def run():
        message = await provider.generate_response(
            [{"role": "user", "content": "hi"}],
            prefer_fallback=True,
        )
        assert message == "ok"

    asyncio.run(run())
    assert session.urls == ["http://fallback.test/v1/chat/completions"]
    assert session.payloads[0]["model"] == "fallback-model"


def test_prefer_fallback_fails_over_to_primary():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(404, '{"error":{"message":"fallback unavailable"}}'),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}],
            fast_fallback=True,
            prefer_fallback=True,
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.urls == [
        "http://fallback.test/v1/chat/completions",
        "http://primary.test/v1/chat/completions",
    ]
    assert session.payloads[0]["model"] == "fallback-model"
    assert session.payloads[1]["model"] == "primary-model"


def test_429_rate_limit_skips_to_fallback_without_doomed_retry():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        fallback_api_key="fallback-key",
    )
    provider.available = True
    # No backoff sleep on the single fallback step.
    provider._cooldown_seconds = 60
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                429,
                '{"error":{"code":429,"message":"xiaomi/mimo-v2.5 is temporarily rate-limited upstream. Please retry shortly, or add your own key to accumulate your rate limits"}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    # Only ONE primary call (the 429) then immediate fallback — no second doomed
    # primary retry, no 2s wait.
    assert session.urls == [
        "http://primary.test/v1/chat/completions",
        "http://fallback.test/v1/chat/completions",
    ]
    assert session.payloads[0]["model"] == "primary-model"
    assert session.payloads[1]["model"] == "fallback-model"
    # Primary is now cooling: a follow-up call must skip straight to fallback.
    session2 = FakeSequenceSession([FakeResponse()])
    provider._session = session2

    async def run2():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run2())
    assert session2.urls == ["http://fallback.test/v1/chat/completions"]


def test_append_tool_call_arguments_accepts_dict():
    """GLM-style providers send arguments as an object, not a JSON string."""
    from providers import _append_tool_call_arguments, _extract_partial_reasoning

    slot = {"function": {"name": "send_message", "arguments": ""}}
    _append_tool_call_arguments(
        slot,
        {"reasoning": "replying", "content": "hello"},
    )
    args = slot["function"]["arguments"]
    assert isinstance(args, str)
    parsed = json.loads(args)
    assert parsed["content"] == "hello"
    assert _extract_partial_reasoning(args) == "replying"
    assert _extract_partial_reasoning(parsed) == "replying"


def test_append_tool_call_arguments_concatenates_strings():
    from providers import _append_tool_call_arguments

    slot = {"function": {"name": "send_message", "arguments": ""}}
    _append_tool_call_arguments(slot, '{"reasoning": "')
    _append_tool_call_arguments(slot, 'hi", "content": "yo"}')
    assert slot["function"]["arguments"] == '{"reasoning": "hi", "content": "yo"}'


def test_read_sse_native_tool_call_with_object_arguments():
    """A single SSE delta with arguments as a dict must not TypeError."""
    from providers import _read_sse_response

    frame = {
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "send_message",
                                "arguments": {
                                    "reasoning": "answering",
                                    "content": "hi",
                                },
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }

    class Resp:
        content = _FakeAsyncStream(
            [f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode("utf-8")]
        )

    async def run():
        return await _read_sse_response(Resp())

    merged = asyncio.run(run())
    calls = merged["choices"][0]["message"]["tool_calls"]
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "send_message"
    parsed = json.loads(calls[0]["function"]["arguments"])
    assert parsed["content"] == "hi"


def test_read_sse_preserves_gemini_thought_signature():
    from providers import _read_sse_response

    frame = {
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_sig",
                            "type": "function",
                            "extra_content": {
                                "google": {"thought_signature": "sig-123"}
                            },
                            "function": {
                                "name": "send_message",
                                "arguments": "{\"content\":\"hi\"}",
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }

    class Resp:
        content = _FakeAsyncStream(
            [f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode("utf-8")]
        )

    merged = asyncio.run(_read_sse_response(Resp()))
    call = merged["choices"][0]["message"]["tool_calls"][0]
    assert call["extra_content"]["google"]["thought_signature"] == "sig-123"
    assert call["function"]["name"] == "send_message"


def test_generate_response_returns_native_tool_calls():
    """generate_response now supports native tool_calls instead of rejecting them."""
    provider = OpenAICompatibleProvider("http://example.test", "base-model", 10, 0.5)
    provider.available = True
    provider._session = FakeSession(FakeToolCallResponse())

    async def run():
        content = await provider.generate_response([{"role": "user", "content": "hi"}])
        # Content may be empty when the model only emits tool_calls
        assert content == ""
        assert len(provider._last_tool_calls) == 1
        assert provider._last_tool_calls[0]["id"] == "1"

    asyncio.run(run())


def test_context_overflow_clamp_survives_retry():
    provider = OpenAICompatibleProvider(
        "http://example.test", "base-model", 12000, 0.5, retry_attempts=2
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                400,
                "maximum context length is 10000 tokens. you requested about 13000 tokens",
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def no_wait_retry(*args, **kwargs):
        return True

    provider._retry_after_attempt = no_wait_retry

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.payloads[0]["max_tokens"] == 12000
    assert session.payloads[1]["max_tokens"] == 8488


def test_none_json_body_retries_and_falls_back():
    """A 200 response with a None/missing JSON body should not crash with
    AttributeError — it should retry/fallback like any other failed response."""
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        fallback_api_key="fallback-key",
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeNoneJsonResponse(),  # primary attempt 1 — None body
            FakeNoneJsonResponse(),  # primary attempt 2 — None body
            FakeResponse(),  # fallback attempt 3 — success
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.urls == [
        "http://primary.test/v1/chat/completions",
        "http://primary.test/v1/chat/completions",
        "http://fallback.test/v1/chat/completions",
    ]


def test_degraded_endpoint_skips_to_fallback_without_retry():
    """A 400 'DEGRADED function cannot be invoked' should cool the endpoint and
    fall back immediately — no wasted retries on the same degraded endpoint."""
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        fallback_api_key="fallback-key",
    )
    provider.available = True
    provider._cooldown_seconds = 60
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                400,
                '{"status":400,"title":"Bad Request","detail":"Function id \'abc\': DEGRADED function cannot be invoked"}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    # Only ONE primary call (the DEGRADED 400) then immediate fallback — no
    # second doomed primary retry, no 2s wait.
    assert session.urls == [
        "http://primary.test/v1/chat/completions",
        "http://fallback.test/v1/chat/completions",
    ]
    assert session.payloads[0]["model"] == "primary-model"
    assert session.payloads[1]["model"] == "fallback-model"
    # Primary is now cooling: a follow-up call must skip straight to fallback.
    session2 = FakeSequenceSession([FakeResponse()])
    provider._session = session2

    async def run2():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run2())
    assert session2.urls == ["http://fallback.test/v1/chat/completions"]


def test_vision_model_used_for_images():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "deepseek-v4-flash",
        10,
        0.5,
        api_key="pk",
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        fallback_api_key="fk",
        vision_model="mimo-v2.5",
    )
    provider.available = True
    session = FakeSession()
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "look"}],
            media=[{"b64": "abc", "mime_type": "image/png"}],
            model="deepseek-v4-flash",
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.urls == ["http://primary.test/v1/chat/completions"]
    assert session.payloads[0]["model"] == "mimo-v2.5"
    content = session.payloads[0]["messages"][0]["content"]
    assert isinstance(content, list)
    assert any(part.get("type") == "image_url" for part in content)


def test_kimi_k27_vision_enables_thinking():
    """kimi-k2.7-code rejects reasoning_effort=none and otherwise streams
    reasoning-only with empty content. Vision must pin thinking=enabled."""
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "glm-5.2",
        10,
        0.7,
        vision_model="kimi-k2.7-code",
        vision_disable_reasoning=False,
    )
    provider.available = True
    session = FakeSession()
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "look"}],
            media=[{"b64": "abc", "mime_type": "image/png"}],
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    payload = session.payloads[0]
    assert payload["model"] == "kimi-k2.7-code"
    assert payload.get("thinking") == {"type": "enabled"}
    assert "reasoning_effort" not in payload


def test_vision_model_not_used_for_text():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "deepseek-v4-flash",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        fallback_api_key="fk",
        vision_model="mimo-v2.5",
    )
    provider.available = True
    session = FakeSession()
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.payloads[0]["model"] == "deepseek-v4-flash"


def test_image_unsupported_skips_text_only_primary():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "deepseek-v4-flash",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        fallback_api_key="fk",
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                400,
                '{"error":{"message":"unknown variant `image_url`, expected `text`"}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "look"}],
            media=[{"b64": "abc", "mime_type": "image/png"}],
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.urls == [
        "http://primary.test/v1/chat/completions",
        "http://fallback.test/v1/chat/completions",
    ]
    assert session.payloads[0]["model"] == "deepseek-v4-flash"
    assert session.payloads[1]["model"] == "fallback-model"


def test_deepseek_reasoning_is_not_posted_as_the_answer():
    provider = OpenAICompatibleProvider(
        "http://example.test", "deepseek-v4-flash", 10, 0.5, empty_response_retries=0
    )
    provider.available = True
    provider.retry_attempts = 1
    session = FakeSession(FakeReasoningOnlyResponse())
    provider._session = session

    async def run():
        with pytest.raises(RuntimeError):
            await provider.generate_chat_completion([{"role": "user", "content": "hi"}])

    asyncio.run(run())
    assert len(session.payloads) == 1


def test_reasoning_only_not_promoted_for_non_deepseek_models():
    # Regression: commit 010b0db promoted reasoning_content->content for ALL
    # models when content was null. For a cut-off/interrupted reasoning model
    # (grok, ollama-native, minimax-m3) that sent the chain-of-thought to
    # Discord as the user-visible reply. Non-deepseek models must NOT have
    # reasoning promoted — it falls through to the empty-response path instead
    # (leaking the scratchpad beats no answer at all, never sending it).
    provider = OpenAICompatibleProvider(
        "http://example.test",
        "grok-4.6",
        10,
        0.5,
        empty_response_retries=0,
    )
    provider.available = True
    session = FakeSession(FakeReasoningOnlyResponse())
    provider._session = session
    provider.retry_attempts = 1  # no retries: assert the single-shot behavior

    async def run():
        # Non-deepseek reasoning-only with no tool_calls must NOT be promoted
        # to content. It falls through to the empty-response path and raises.
        with pytest.raises(RuntimeError):
            await provider.generate_chat_completion([{"role": "user", "content": "hi"}])

    asyncio.run(run())
    assert len(session.payloads) == 1


def test_403_region_error_skips_to_fallback_without_retry():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "deepseek-v4-flash",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        fallback_api_key="fk",
    )
    provider.available = True
    provider._cooldown_seconds = 60
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                403,
                '{"type":"error","error":{"type":"RegionError","message":"China opt in"}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.urls == [
        "http://primary.test/v1/chat/completions",
        "http://fallback.test/v1/chat/completions",
    ]
    assert session.payloads[1]["model"] == "fallback-model"


def test_video_parts_are_not_attached():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "deepseek-v4-flash",
        10,
        0.5,
        vision_model="mimo-v2.5",
    )
    provider.available = True
    session = FakeSession()
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "look"}],
            media=[
                {"b64": "vid", "mime_type": "video/mp4"},
                {"b64": "img", "mime_type": "image/png"},
            ],
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    content = session.payloads[0]["messages"][0]["content"]
    types = [p.get("type") for p in content if isinstance(p, dict)]
    assert "image_url" in types
    assert "video_url" not in types
    assert session.payloads[0]["model"] == "mimo-v2.5"



def test_partial_media_delivery_explains_omitted_parts():
    provider = OpenAICompatibleProvider("https://media.example/v1", "model", 4096)
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    messages = [{"role": "user", "content": "What is on the screen and in the audio?"}]
    result = asyncio.run(provider.generate_response(
        messages,
        media=[{"b64": "voice", "mime_type": "audio/wav"}],
        images=["image"],
        allow_media_degrade=False,
    ))
    assert result == "ok"
    sent = provider._session.payloads[0]["messages"]
    assert any(part["type"] == "image_url" for part in sent[0]["content"])
    notice = sent[-1]
    assert notice["role"] == "system"
    assert "1 supplied media part(s) were not delivered" in notice["content"]
    assert "1 supplied media part(s) were delivered" in notice["content"]
    assert "voice" not in str(sent)
    assert messages[0]["content"] == "What is on the screen and in the audio?"


def test_direct_text_only_provider_warns_that_no_attachment_was_delivered():
    provider = OpenAICompatibleProvider("https://media.example/v1", "model", 4096)
    provider.available = True
    provider._session = FakeSequenceSession([FakeResponse()])
    result = asyncio.run(provider.generate_response(
        [{"role": "user", "content": "Transcribe this."}],
        media=[{"b64": "voice", "mime_type": "audio/wav"}],
    ))
    assert result == "ok"
    sent = provider._session.payloads[0]["messages"]
    notice = sent[-1]
    assert notice["role"] == "system"
    assert "0 supplied media part(s) were delivered" in notice["content"]
    assert "voice" not in str(sent)


# ---- deterministic 4xx handling: failover and media fallback ----


def test_openrouter_image_unsupported_routes_to_another_endpoint():
    """404 'No endpoints found that support image input' must not kill the turn."""
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "text-only-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                404,
                '{"error":{"message":"No endpoints found that support image input","code":404}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "look"}],
            media=[{"b64": "img", "mime_type": "image/png"}],
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert len(session.payloads) == 2
    # Second attempt went to a different endpoint, still carrying the image.
    assert session.urls[0] != session.urls[1]
    parts = session.payloads[1]["messages"][0]["content"]
    assert any(p.get("type") == "image_url" for p in parts if isinstance(p, dict))


def test_media_unsupported_everywhere_falls_back_to_text_only():
    """When no endpoint accepts the image, answer the text instead of failing."""
    provider = OpenAICompatibleProvider("http://primary.test/v1", "text-only-model", 10, 0.5)
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                404,
                '{"error":{"message":"No endpoints found that support image input"}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "what is this"}],
            media=[{"b64": "img", "mime_type": "image/png"}],
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert len(session.payloads) == 2
    retried = session.payloads[1]["messages"][0]["content"]
    assert isinstance(retried, str)
    assert "what is this" in retried
    assert "attachment(s) omitted" in retried


def test_unhandled_4xx_fails_over_instead_of_raising():
    """404 model-unavailable on primary used to kill the turn outright."""
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "dead-slug",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                404,
                '{"error":{"message":"This model is unavailable for free.","code":404}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert len(session.payloads) == 2
    assert session.payloads[1]["model"] == "fallback-model"


def test_unhandled_4xx_single_endpoint_still_raises():
    """With nowhere to fail over to, the error must surface."""
    provider = OpenAICompatibleProvider("http://primary.test/v1", "dead-slug", 10, 0.5)
    provider.available = True
    session = FakeSession(FakeErrorResponse(404, '{"error":{"message":"gone"}}'))
    provider._session = session

    async def run():
        with pytest.raises(RuntimeError, match="Provider API error: 404"):
            await provider.generate_chat_completion([{"role": "user", "content": "hi"}])

    asyncio.run(run())
    assert len(session.payloads) == 1


def test_sse_ttft_skips_role_keepalive_and_usage_frames(monkeypatch):
    """TTFT is the first generated delta, not the role opener or usage trailer."""
    import providers
    from providers import _read_sse_response

    frames = [
        {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
        {"choices": [{"index": 0, "delta": {"content": ""}}]},
        {"choices": [{"index": 0, "delta": {"content": "Hel"}}]},
        {"choices": [{"index": 0, "delta": {"content": "lo"}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 8,
                "completion_tokens": 2,
                "total_tokens": 10,
            },
        },
    ]
    blob = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    blob += "data: [DONE]\n\n"
    stamps = []

    def fake_counter():
        stamps.append(10.0 + 0.5 * len(stamps))
        return stamps[-1]

    monkeypatch.setattr(providers.time, "perf_counter", fake_counter)

    class Resp:
        content = _FakeAsyncStream([blob.encode("utf-8")])

    merged = asyncio.run(_read_sse_response(Resp()))
    assert merged["__first_token_s__"] == 10.0
    assert merged["__last_token_s__"] == 10.5
    assert merged["choices"][0]["message"]["content"] == "Hello"
    assert merged["usage"]["completion_tokens"] == 2
    assert len(stamps) == 2


def test_sse_ttft_counts_gemini_reasoning_details(monkeypatch):
    import providers
    from providers import _read_sse_response, _sse_delta_has_output

    assert _sse_delta_has_output(
        {"reasoning_details": [{"type": "reasoning.text", "text": "hmm"}]}
    )
    assert not _sse_delta_has_output({"role": "assistant"})

    frames = [
        {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "reasoning_details": [
                            {"type": "reasoning.text", "text": "plan"}
                        ]
                    },
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {"content": "ok"}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    blob = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    blob += "data: [DONE]\n\n"
    stamps = []

    def fake_counter():
        stamps.append(5.0 + len(stamps))
        return stamps[-1]

    monkeypatch.setattr(providers.time, "perf_counter", fake_counter)

    class Resp:
        content = _FakeAsyncStream([blob.encode("utf-8")])

    merged = asyncio.run(_read_sse_response(Resp()))
    assert merged["__first_token_s__"] == 5.0
    assert merged["__last_token_s__"] == 6.0
    assert merged["choices"][0]["message"]["content"] == "ok"


def test_reasoning_effort_none_is_learned_and_resent_as_off():
    provider = OpenAICompatibleProvider(
        "http://reasoning.test/v1", "picky-reasoning-model", 10, 0.5
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                400,
                '{"error":{"message":"Invalid option: expected one of \\"off\\"|\\"low\\"","type":"invalid_request_error","param":"reasoning_effort"}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}], disable_reasoning=True
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.payloads[0]["reasoning_effort"] == "none"
    assert session.payloads[1]["reasoning_effort"] == "off"


def test_stream_options_rejected_is_learned_and_resent():
    provider = OpenAICompatibleProvider("http://primary.test/v1", "picky-model", 10, 0.5)
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                400,
                '{"error":{"message":"unknown field stream_options"}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert session.payloads[0]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in session.payloads[1]


@pytest.mark.parametrize("stream", [False, True])
def test_provider_retains_request_local_cache_metrics_from_json_and_sse(stream):
    class CacheResponse(FakeResponse):
        def __init__(self, cached):
            self.cached = cached
            super().__init__()
            body = self._json_body()
            frames = [
                {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]},
                {"choices": [], "usage": body["usage"]},
            ]
            blob = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
            self.content = _FakeAsyncStream([blob.encode()])

        def _json_body(self):
            usage = {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105}
            if self.cached is not None:
                usage["prompt_tokens_details"] = {"cached_tokens": self.cached, "cache_write_tokens": 10}
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": usage}

    provider = OpenAICompatibleProvider("http://primary.test/v1", "cache-model", 10, 0.5)
    provider.available = True
    provider._session = FakeSequenceSession([CacheResponse(80), CacheResponse(0), CacheResponse(None)])

    async def run():
        results = [await provider.generate_response([{"role": "user", "content": "hi"}], stream=stream)
                   for _ in range(3)]
        assert [r.usage.get("cached_tokens") for r in results] == [80, 0, None]
        assert [r.timing.get("cached_tokens") for r in results] == [80, 0, None]
        assert all(r.usage["total_tokens"] == 105 for r in results)
        assert results[0].usage["cache_write_tokens"] == 10
        assert results[0].timing["cache_write_tokens"] == 10
        assert "cached_tokens" not in provider._last_usage
        assert "cached_tokens" not in provider._last_timing

    asyncio.run(run())


def test_chat_payload_omits_temperature():
    provider = OpenAICompatibleProvider("http://primary.test/v1", "plain-model", 10, 0.9)
    provider.available = True
    session = FakeSequenceSession([FakeResponse()])
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert "temperature" not in session.payloads[0]


def test_media_incapable_endpoint_is_remembered_across_calls():
    """A text-only fallback shouldn't be re-offered images on every turn."""
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="text-only-fallback",
        vision_base_url="http://vision.test/v1",
        vision_model="vision-model",
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                404,
                '{"error":{"message":"No endpoints found that support image input"}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session
    # Pretend the vision endpoint is the one that answered second.
    provider._media_incapable.add("fallback")

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "look"}],
            media=[{"b64": "img", "mime_type": "image/png"}],
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    # Never routed the image to the known text-only fallback.
    assert all("fallback.test" not in url for url in session.urls)


def test_media_incapable_is_learned_from_a_404():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="text-only-fallback",
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                404,
                '{"error":{"message":"No endpoints found that support image input"}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        await provider.generate_chat_completion(
            [{"role": "user", "content": "look"}],
            media=[{"b64": "img", "mime_type": "image/png"}],
        )

    asyncio.run(run())
    assert "primary" in provider._media_incapable


def test_failover_extension_survives_the_last_attempt():
    """A deterministic 4xx on the FINAL attempt must still fail over.

    The retry loop bumps ``max_attempts`` when it decides to hand the call to
    another endpoint. That bump was written against a ``for attempt in
    range(1, max_attempts + 1)`` loop, whose bounds are snapshotted at entry —
    so the extension did nothing and the turn died with "Provider call failed
    after retries" while a healthy fallback sat idle.
    """
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        retry_attempts=1,  # the failure IS the last attempt
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                404,
                '{"error":{"message":"This model is unavailable for free."}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session

    async def run():
        message = await provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}]
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert len(session.urls) == 2
    assert "fallback.test" in session.urls[1]


def test_media_strip_retry_survives_the_last_attempt():
    """When every endpoint refuses the attachments on the final attempt,
    the text-only retry must actually run instead of dropping the turn."""
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        retry_attempts=1,
    )
    provider.available = True
    session = FakeSequenceSession(
        [
            FakeErrorResponse(
                400,
                '{"error":{"message":"unknown variant `image_url`, expected `text`"}}',
            ),
            FakeResponse(),
        ]
    )
    provider._session = session
    rows = [{"role": "user", "content": "what is this"}]

    async def run():
        message = await provider.generate_chat_completion(
            rows,
            media=[{"b64": "img", "mime_type": "image/png"}],
        )
        assert message["content"] == "ok"

    asyncio.run(run())
    assert rows == [{"role": "user", "content": "what is this"}]
    assert len(session.payloads) == 2
    # Second attempt carries plain text, no image parts.
    retried = session.payloads[1]["messages"][-1]["content"]
    assert isinstance(retried, str)
    assert "attachment(s) omitted" in retried


def test_retry_loop_cannot_spin_forever_on_endless_deterministic_400s():
    """The while loop must still terminate when every reply is a fresh 400."""
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1",
        "primary-model",
        10,
        0.5,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model",
        retry_attempts=3,
    )
    provider.available = True

    class EndlessErrorSession(FakeSession):
        def post(self, url, json=None, timeout=None, headers=None):
            self.urls.append(url)
            self.payloads.append(copy.deepcopy(json))
            return FakeErrorResponse(400, '{"error":{"message":"nope"}}')

    session = EndlessErrorSession()
    provider._session = session

    async def run():
        with pytest.raises(RuntimeError):
            await provider.generate_chat_completion([{"role": "user", "content": "hi"}])

    asyncio.run(run())
    assert len(session.urls) <= 3 + 2 * len(provider._endpoints) + 2


GEMINI_PROMPT_BLOCK = (
    "The prompt could not be submitted. The prompt contains sensitive words that "
    "violate Google's (https://policies.google.com/terms/generative-ai/use-policy). "
    "Try rephrasing the prompt. If you think this was an error, "
    "(https://ai.google.dev/gemini-api/docs/troubleshooting)."
)


def test_policy_block_text_detected_and_normal_replies_are_not():
    """Gemini hands the prompt block back as a 200 body; Maxwell relayed it."""
    assert _is_policy_block_text(GEMINI_PROMPT_BLOCK)
    assert _is_policy_block_text("the prompt could not be submitted")
    # Ordinary replies, including plain model refusals, must not trip it.
    assert not _is_policy_block_text("yo whats good")
    assert not _is_policy_block_text("I cannot fulfill this request.")
    assert not _is_policy_block_text("")


def test_content_policy_http_error_detected_without_false_positives():
    assert _is_content_policy_block(400, GEMINI_PROMPT_BLOCK)
    assert _is_content_policy_block(400, '{"blockReason":"PROHIBITED_CONTENT"}')
    # Adjacent 400s that have their own handlers must not be swallowed here.
    assert not _is_content_policy_block(400, "maximum context length is 8192 tokens")
    assert not _is_content_policy_block(400, "DEGRADED function cannot be invoked")
    assert not _is_content_policy_block(400, "unknown variant `image_url`")
    assert not _is_content_policy_block(429, GEMINI_PROMPT_BLOCK)


def test_policy_block_fails_over_once_and_never_returns_the_notice():
    """One shot at the blocked model, then the fallback answers.

    Regression: the notice was posted to Discord verbatim, and the blocked
    endpoint was retried instead of being handed straight to the fallback.
    """
    provider = OpenAICompatibleProvider(
        base_url="http://primary.test",
        model="gemini-3.7-flash-low",
        max_tokens=256,
        temperature=0.7,
        fallback_base_url="http://fallback.test",
        fallback_model="grok-4.6",
        retry_attempts=3,
    )
    provider.available = True

    calls = []

    class _BlockedResponse(FakeResponse):
        def _json_body(self):
            return {
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": GEMINI_PROMPT_BLOCK,
                        },
                        "finish_reason": "stop",
                    }
                ]
            }

    class _AnswerResponse(FakeResponse):
        def _json_body(self):
            return {
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "real answer"},
                        "finish_reason": "stop",
                    }
                ]
            }

    class PolicyBlockSession(FakeSession):
        def post(self, url, json=None, timeout=None, headers=None, **kwargs):
            assert kwargs.get("allow_redirects") is False
            calls.append(url)
            self.urls.append(url)
            self.payloads.append(copy.deepcopy(json))
            return _BlockedResponse() if "primary.test" in url else _AnswerResponse()

    provider._session = PolicyBlockSession()

    async def run():
        return await provider.generate_chat_completion(
            [{"role": "user", "content": "something spicy"}]
        )

    message = asyncio.run(run())

    assert message["content"] == "real answer"
    assert not _is_policy_block_text(message["content"])
    assert sum("primary.test" in u for u in calls) == 1, calls
    assert sum("fallback.test" in u for u in calls) == 1, calls


def test_audio_attaches_as_input_audio_when_enabled():
    provider = OpenAICompatibleProvider(
        "http://example.test", "omni-model", 10, 0.5, enable_audio_input=True
    )
    provider.available = True
    session = FakeSession()
    provider._session = session

    async def run():
        await provider.generate_chat_completion(
            [{"role": "user", "content": "[User attached media]"}],
            media=[{"b64": "AAA", "mime_type": "audio/mpeg3"}],
        )

    asyncio.run(run())
    parts = session.payloads[0]["messages"][0]["content"]
    audio = [p for p in parts if isinstance(p, dict) and p.get("type") == "input_audio"]
    assert audio == [
        {"type": "input_audio", "input_audio": {"data": "AAA", "format": "mp3"}}
    ]


def test_audio_is_not_attached_when_disabled():
    provider = OpenAICompatibleProvider(
        "http://example.test", "text-model", 10, 0.5, enable_audio_input=False
    )
    provider.available = True
    session = FakeSession()
    provider._session = session

    async def run():
        await provider.generate_chat_completion(
            [{"role": "user", "content": "listen to this"}],
            media=[{"b64": "AAA", "mime_type": "audio/mpeg"}],
        )

    asyncio.run(run())
    content = session.payloads[0]["messages"][0]["content"]
    assert content == "listen to this"


def test_fragmented_byok_json_preserves_usage_and_cost():
    """HTTP chunks are not complete JSON documents."""
    from aiohttp import web

    async def run():
        async def handler(request):
            response = web.StreamResponse(
                headers={"Content-Type": "application/json"}
            )
            await response.prepare(request)
            await response.write(b'{"choices":')
            await asyncio.sleep(0.01)
            await response.write(
                b'[{"message":{"content":"complete reply"}}],'
                b'"usage":{"prompt_tokens":3,"completion_tokens":2,'
                b'"total_tokens":5,"cost":0.002}}'
            )
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_post("/v1/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        provider = OpenAICompatibleProvider(
            f"http://127.0.0.1:{port}/v1", "model", 10, 0.5,
            retry_attempts=1, empty_response_retries=0,
            policy=ProviderPolicy(sensitive_credentials=True),
        )
        provider.available = True
        try:
            result = await provider.generate_response(
                [{"role": "user", "content": "hello"}]
            )
            assert result == "complete reply"
            assert result.usage == {
                "prompt_tokens": 3, "completion_tokens": 2,
                "total_tokens": 5, "cost_usd": 0.002,
            }
        finally:
            await provider.close()
            await runner.cleanup()

    asyncio.run(run())


@pytest.mark.parametrize("extra_bytes", [0, 1])
def test_bounded_json_response_enforces_exact_byte_boundary(extra_bytes):
    from types import SimpleNamespace
    from providers import _read_json_response_limited

    body = b'{"content":"complete"}'

    async def run():
        content = asyncio.StreamReader()
        content.feed_data(body + b" " * extra_bytes)
        content.feed_eof()
        response = SimpleNamespace(content=content, charset="utf-8")
        if extra_bytes:
            with pytest.raises(RuntimeError, match="size limit"):
                await _read_json_response_limited(response, len(body))
        else:
            assert await _read_json_response_limited(response, len(body)) == {
                "content": "complete"
            }

    asyncio.run(run())


@pytest.mark.parametrize(
    "tail",
    [
        "",
        'data: {"error":{"message":"generation failed"}}\n\ndata: [DONE]\n\n',
        "data: {bad json}\n\ndata: [DONE]\n\n",
        "data: null\n\ndata: [DONE]\n\n",
        'data: {"choices":[null]}\n\ndata: [DONE]\n\n',
    ],
)
def test_sse_failed_stream_never_returns_partial_tool_calls(tail):
    from types import SimpleNamespace
    from providers import _read_sse_response

    frame = {
        "choices": [{
            "index": 0,
            "delta": {
                "content": "partial reply",
                "tool_calls": [{
                    "index": 0, "id": "call-1", "type": "function",
                    "function": {"name": "send_message", "arguments": '{"text":'},
                }],
            },
        }]
    }
    blob = f"data: {json.dumps(frame)}\n\n{tail}".encode()
    response = SimpleNamespace(content=_FakeAsyncStream([blob]))

    async def run():
        with pytest.raises((RuntimeError, TypeError)):
            await _read_sse_response(response)

    asyncio.run(run())


def test_sse_finished_response_can_end_without_done_sentinel():
    from types import SimpleNamespace
    from providers import _read_sse_response

    frame = {
        "choices": [{
            "index": 0, "delta": {"content": "complete"}, "finish_reason": "stop",
        }]
    }
    response = SimpleNamespace(
        content=_FakeAsyncStream([f"data: {json.dumps(frame)}\n\n".encode()])
    )
    result = asyncio.run(_read_sse_response(response))
    assert result["choices"][0]["message"]["content"] == "complete"


@pytest.mark.parametrize("other_index", [1, 1_000_000])
def test_sse_does_not_merge_unsolicited_choices(other_index):
    from types import SimpleNamespace
    from providers import _read_sse_response

    frame = {
        "choices": [
            {"index": 0, "delta": {"content": "correct"}, "finish_reason": "stop"},
            {
                "index": other_index, "delta": {"content": "wrong answer"},
                "finish_reason": "stop",
            },
        ]
    }
    response = SimpleNamespace(content=_FakeAsyncStream([
        f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode()
    ]))
    result = asyncio.run(_read_sse_response(response))
    assert result["choices"][0]["message"]["content"] == "correct"


@pytest.mark.parametrize("output_cap", [1, 512, 2048])
def test_learned_output_cap_isolates_override_and_resends_last_attempt(output_cap):
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1", "normal-model", 8192, 0.9,
        retry_attempts=1,
    )
    provider.available = True
    session = FakeSequenceSession([
        FakeErrorResponse(400, f"maximum output tokens ({output_cap})"),
        FakeResponse(), FakeResponse(), FakeResponse(),
    ])
    provider._session = session

    async def run():
        for model in ("small-model", None, "small-model"):
            result = await provider.generate_response(
                [{"role": "user", "content": "hello"}], model=model
            )
            assert result == "ok"

    asyncio.run(run())
    assert 1 <= session.payloads[1]["max_tokens"] <= output_cap
    assert session.payloads[2]["model"] == "normal-model"
    assert session.payloads[2]["max_tokens"] == 8192
    assert session.payloads[3]["max_tokens"] == session.payloads[1]["max_tokens"]


def test_output_cap_from_failed_primary_does_not_limit_fallback():
    provider = OpenAICompatibleProvider(
        "http://primary.test/v1", "primary-model", 8192, 0.9,
        fallback_base_url="http://fallback.test/v1",
        fallback_model="fallback-model", retry_attempts=3,
    )
    provider.available = True
    session = FakeSequenceSession([
        FakeErrorResponse(400, "maximum output tokens (512)"),
        FakeErrorResponse(503, "overloaded"), FakeResponse(),
    ])
    provider._session = session

    async def run():
        result = await provider.generate_response(
            [{"role": "user", "content": "hello"}]
        )
        assert result == "ok"

    asyncio.run(run())
    assert session.payloads[1]["max_tokens"] <= 512
    assert session.payloads[2]["model"] == "fallback-model"
    assert session.payloads[2]["max_tokens"] == 8192


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan"), "1e309"])
def test_malformed_usage_does_not_discard_successful_generation(value):
    class UsageResponse(FakeResponse):
        def __init__(self):
            frame = {
                "choices": [{
                    "index": 0, "delta": {"content": "complete"},
                    "finish_reason": "stop",
                }],
                "usage": {
                    "prompt_tokens": "3", "completion_tokens": value,
                    "cost": value, "cost_details": {"total": 0.002},
                },
            }
            self.content = _FakeAsyncStream([
                f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode()
            ])

    provider = OpenAICompatibleProvider(
        "http://primary.test/v1", "model", 10, 0.5, retry_attempts=1,
    )
    provider.available = True
    session = FakeSession(UsageResponse())
    provider._session = session
    result = asyncio.run(provider.generate_response(
        [{"role": "user", "content": "hello"}]
    ))
    assert result == "complete"
    assert result.usage == {
        "prompt_tokens": 3, "completion_tokens": 0,
        "total_tokens": 3, "cost_usd": 0.002,
    }
    assert len(session.payloads) == 1


@pytest.mark.parametrize("reason", [
    "invalid option for reasoning_effort",
    '{"type":"extra_forbidden","loc":["body","max_completion_tokens"]}',
    '{"type":"extra_forbidden","loc":["body","reasoning_effort"]}',
])
def test_luna_rejects_invalid_chat_contract_without_replaying_or_dropping_cap(reason):
    from maxwell_core.providers.errors import ProviderInvalidRequestError

    provider = OpenAICompatibleProvider("https://api.openai.com/v1", "gpt-6-luna", 512)
    provider.available = True
    session = FakeSequenceSession([FakeErrorResponse(400, reason), FakeResponse()])
    provider._session = session
    with pytest.raises(ProviderInvalidRequestError):
        asyncio.run(provider.generate_chat_completion(
            [{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "lookup"}}],
        ))
    assert len(session.payloads) == 1
    assert session.payloads[0]["reasoning_effort"] == "none"
    assert session.payloads[0]["max_completion_tokens"] == 512

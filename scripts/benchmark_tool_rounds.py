"""Offline synthetic Luna chat payloads with and without a schema hint.

Uses the bundled tool fixture and network guard in prompt_size_report.
Point TIKTOKEN_CACHE_DIR at an existing o200k_base cache for token counts.
No requests are sent. Generated calls, answers and outcomes are fixtures.
"""

from datetime import datetime, timezone
import json
import os
from unittest.mock import AsyncMock, patch

from prompt_size_report import main, make_message


def recorded_turn(tool, arguments, text):
    call_id = "call_" + tool
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool, "arguments": compact(arguments)},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": f"Tool {tool}: {text}"},
    ]


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def counts(payloads, encoding):
    strings = list(map(compact, payloads))
    return {
        "bytes": sum(len(s.encode("utf-8")) for s in strings),
        "tokens": [len(encoding.encode_ordinary(s)) for s in strings]
        if encoding
        else None,
    }


async def report(MaxwellBot, bot, discord):
    from bot_parts.tool_calls import _loaded_native_tools
    from bot_parts.tool_hints import PLAYBACK, candidate
    from bot_parts.luna import Luna, MODEL
    from providers import OpenAICompatibleProvider
    from tooling.schemas import set_plugin_result_tools

    encoding = None
    if CACHE:
        import tiktoken

        os.environ["TIKTOKEN_CACHE_DIR"] = CACHE
        encoding = tiktoken.get_encoding("o200k_base")
    provider = OpenAICompatibleProvider("https://api.openai.com/v1", MODEL, 4096)
    set_plugin_result_tools({"music_info", "music_control"})
    results = {}
    for text, args, result, answer in (
        ("List channels", {}, "#general, #art", "You can see #general and #art."),
        (
            "How many songs are left in the queue?",
            {"action": "queue"},
            "2 queued songs",
            "Two songs are left.",
        ),
    ):
        message = make_message(discord, "guild member non-admin")
        message.content = text
        message.mentions = [bot.user]
        with patch("maxwell_core.prompts.conversation.datetime") as date:
            date.now.return_value = datetime(2026, 1, 1, 12, 2, tzinfo=timezone.utc)
            messages = await MaxwellBot._build_messages(bot, message, text)
        name, question = candidate(text)
        token = _loaded_native_tools.set(set())
        try:
            base = MaxwellBot._build_openai_tools(bot, message=message)
            _loaded_native_tools.get().add(name)
            loaded = MaxwellBot._build_openai_tools(bot, message=message)
        finally:
            _loaded_native_tools.reset(token)
        assert loaded[:-1] == base and loaded[-1]["function"]["name"] == name
        load = recorded_turn("load_tools", {"names": [name]}, "Loaded " + name)
        lookup = recorded_turn(name, args, result)
        send = recorded_turn("send_message", {"content": answer}, "sent")[0]

        def chat(tail, tools, messages=messages):
            return provider._request_payload(
                provider._endpoints[0], messages + tail, tools=tools
            )

        samples = {
            "lazy": (
                [chat([], base), chat(load, loaded), chat(load + lookup, loaded)],
                [load[0], lookup[0], send],
            ),
            "hit": ([chat([], loaded), chat(lookup, base)], [lookup[0], send]),
            "no_lookup": ([chat([], base)], [send]),
            "miss": ([chat([], loaded)], [send]),
        }
        rows = {
            key: {
                "chat_in": counts(inputs, encoding),
                "chat_out": counts(outputs, encoding),
            }
            for key, (inputs, outputs) in samples.items()
        }
        if question:
            client = Luna(PLAYBACK, key_env="MAXWELL_TOOL_HINTS_KEY")
            post = AsyncMock(return_value={})
            with patch.object(client, "_post", post):
                await client.probability({"question": question})
            rows["decision_in"] = counts(
                [{"model": MODEL, **post.await_args.args[1]}], encoding
            )
        results[name] = rows
    print(
        json.dumps(
            {"tokenizer": encoding.name if encoding else None, "fixtures": results},
            indent=2,
        )
    )


if __name__ == "__main__":
    CACHE = os.environ.get("TIKTOKEN_CACHE_DIR")
    main(report)

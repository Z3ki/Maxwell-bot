"""Explicit environment isolation for subprocess-based tests."""

import os

# config.py deliberately loads the operator's real .env into os.environ at
# import time (override=True). Subprocess-based tests must not inherit those
# values or they observe the operator's provider settings instead of the
# shipped defaults they assert on.
_CONFIG_LEAKED_PREFIXES = (
    "AI_", "AUTONOMY_", "AVATAR_", "BG_", "BOT_", "CF_", "DATA_DIR", "DISCORD_",
    "EMBED_", "ENABLE_", "GEMINI_", "GPT_", "LOG_LEVEL", "LOGS_", "MAXWELL_",
    "MEMORY_", "MISTRAL_", "NVIDIA_", "OLLAMA_", "OPENAI_COMPAT_", "POLLINATIONS_",
    "REM_", "TAVILY_",
)


def clean_env(**overrides):
    """A child-process env with config.py's .env leak removed."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(_CONFIG_LEAKED_PREFIXES)
    }
    env.update(overrides)
    return env

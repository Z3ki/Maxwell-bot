"""Provider-neutral binary decisions. No generation, credentials or actions here."""

from collections import deque
from dataclasses import dataclass
import time
from typing import Protocol


@dataclass(frozen=True, slots=True)
class Predicate:
    name: str
    instructions: str


class Decider(Protocol):
    """An adapter bound to one code-owned predicate, independent of chat routing."""

    async def probability(self, evidence: dict) -> float | None: ...


def probability(value: object) -> float | None:
    # Includes rejecting bool, NaN, infinities and coercible strings.
    if type(value) in (int, float) and 0 <= value <= 1:
        return float(value)
    return None


def reserve(calls: deque[float], limit: int) -> bool:
    """Called synchronously on the event loop, before each paid attempt."""
    now = time.monotonic()
    while calls and calls[0] <= now - 3600:
        calls.popleft()
    if len(calls) >= limit:
        return False
    calls.append(now)
    return True

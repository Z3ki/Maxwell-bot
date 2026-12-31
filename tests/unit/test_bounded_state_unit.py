"""Per-channel state dicts evict their oldest keys past their cap."""

from bot_parts.common import BoundedStateDict, _PER_CHANNEL_STATE_CAPS


def test_bounded_state_dict_evicts_oldest_past_cap():
    state = BoundedStateDict(4)
    for i in range(6):
        state[i] = i
    assert len(state) <= 4
    assert 0 not in state
    assert 5 in state


def test_bounded_state_dict_seeds_and_evicts():
    state = BoundedStateDict(2, {1: 1, 2: 2, 3: 3})
    assert len(state) == 2
    assert 3 in state


def test_caps_are_positive():
    assert all(cap > 0 for cap in _PER_CHANNEL_STATE_CAPS.values())

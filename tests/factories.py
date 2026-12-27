"""Shared doubles for message admission tests.

Ad-hoc ``SimpleNamespace`` bots broke the moment the mixin grew a new method
(the bot ping gate). Build the surface once here so old doubles cannot drift
from the real mixin surface.
"""

from types import SimpleNamespace


def make_stub_bot(**overrides):
    """A bot-shaped object with the attributes admission helpers read."""
    bot = SimpleNamespace(
        user=SimpleNamespace(id=9),
        _control={
            "reply_to_bots": True,
            "reply_mentions": True,
            "reply_groups": True,
        },
        _dm_replies_allowed=lambda _message: True,
        _directly_addressed=lambda message: bool(getattr(message, "mentions", None)),
        _is_same_user_interrupt=lambda _message: False,
    )
    bot.__dict__.update(overrides)
    return bot


def make_stub_message(**overrides):
    """A message-shaped object with the fields admission helpers read."""
    message = SimpleNamespace(
        id=101,
        author=SimpleNamespace(id=11, bot=False),
        channel=SimpleNamespace(id=22),
        guild=SimpleNamespace(id=33),
        mentions=[],
        webhook_id=None,
    )
    message.__dict__.update(overrides)
    return message

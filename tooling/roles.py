"""Discord role ordering, hierarchy checks and moves."""

import contextlib
import re

import discord

from tooling.permissions import _find_role, _is_guild_owner, _member_top_position


def _role_blocked(me, role) -> str:
    if int(getattr(role, "position", 0) or 0) >= _member_top_position(me):
        return (
            f"Error: role {getattr(role, 'name', role)} is equal/higher than "
            "my top role (hierarchy)"
        )
    return ""


def _role_is_everyone(role, guild) -> bool:
    if role is None:
        return False
    checker = getattr(role, "is_default", None)
    if callable(checker):
        with contextlib.suppress(Exception):
            if bool(checker()):
                return True
    rid = getattr(role, "id", None)
    gid = getattr(guild, "id", None) if guild is not None else None
    return rid is not None and gid is not None and rid == gid


def _same_role(left, right) -> bool:
    if left is None or right is None:
        return False
    if left is right:
        return True
    lid, rid = getattr(left, "id", None), getattr(right, "id", None)
    return lid is not None and lid == rid


def _role_ref(role) -> str:
    name = getattr(role, "name", None) or "role"
    return f"{name} ({getattr(role, 'id', '?')})"


def _parse_role_placement(position=None, above=None, below=None):
    """Return (kind, value, error). kind is position|above|below or None."""
    pos_text = None if position is None else str(position).strip()
    if pos_text == "":
        pos_text = None
    above_text = str(above or "").strip() or None
    below_text = str(below or "").strip() or None
    specified = [
        name
        for name, present in (
            ("position", pos_text is not None),
            ("above", above_text is not None),
            ("below", below_text is not None),
        )
        if present
    ]
    if len(specified) > 1:
        return None, None, "Error: use only one of position, above, or below"
    if not specified:
        return None, None, ""
    if pos_text is not None:
        if isinstance(position, bool) or not re.fullmatch(r"-?\d+", pos_text):
            return None, None, "Error: position must be a whole number"
        return "position", int(pos_text), ""
    if above_text is not None:
        return "above", above_text, ""
    return "below", below_text, ""


def _plan_role_move(
    guild,
    me,
    moving,
    *,
    position=None,
    above=None,
    below=None,
    actor=None,
):
    """Compute the new position of ``moving`` below the bot's top role.

    Returns (changes, summary, error). ``changes`` is ``[]`` on error or
    no-op, otherwise a single ``(moving, new_position)`` entry. Discord
    shifts the other roles itself; sending them too would include managed
    and Server Booster roles, which Discord refuses to reposition (403).
    Positions are ranks with @everyone at 0, so ``new_position`` is the
    moved role's 1-based slot in the movable band. Higher position = higher
    in Server Settings > Roles.
    """
    kind, value, err = _parse_role_placement(position, above, below)
    if err:
        return [], "", err
    if kind is None:
        return [], "", (
            "Error: provide position, above, or below to reorder a role"
        )
    if _role_is_everyone(moving, guild):
        return [], "", "Error: the @everyone role cannot be moved"
    bot_ceiling = _member_top_position(me)
    ceiling = bot_ceiling
    # The asker's own top role is a second ceiling. Otherwise someone with
    # manage_roles can drag a lower role above themselves when the bot sits higher.
    if actor is not None and not _is_guild_owner(guild, actor):
        ceiling = min(ceiling, _member_top_position(actor))
    whose = "your" if ceiling < bot_ceiling else "my"
    moving_pos = int(getattr(moving, "position", 0) or 0)
    if moving_pos >= ceiling:
        if whose == "your":
            return [], "", (
                f"Error: role {getattr(moving, 'name', moving)} is equal or higher "
                "than your top role (hierarchy)"
            )
        blocked = _role_blocked(me, moving)
        return [], "", blocked or (
            "Error: role is equal/higher than my top role (hierarchy)"
        )
    ordered = sorted(
        getattr(guild, "roles", None) or [],
        key=lambda role: (
            int(getattr(role, "position", 0) or 0),
            int(getattr(role, "id", 0) or 0),
        ),
    )
    movable = [
        role
        for role in ordered
        if not _role_is_everyone(role, guild)
        and int(getattr(role, "position", 0) or 0) < ceiling
    ]
    if not any(_same_role(role, moving) for role in movable):
        return [], "", (
            f"Error: {_role_ref(moving)} is outside the range I can reorder "
            "(must sit below my top role)"
        )
    rest = [role for role in movable if not _same_role(role, moving)]
    insert_at = 0
    relation = ""
    if kind == "position":
        pos = int(value)
        if pos < 1:
            return [], "", (
                "Error: position must be at least 1 (@everyone is always 0)"
            )
        if pos >= ceiling:
            return [], "", (
                f"Error: position {pos} is equal/higher than {whose} top role "
                f"(pos {ceiling}); I can only move roles to 1-{max(1, ceiling - 1)}"
            )
        max_pos = len(rest) + 1
        if pos > max_pos:
            return [], "", (
                f"Error: position {pos} is above the highest I can assign "
                f"({max_pos})"
            )
        insert_at = pos - 1
        relation = f"to position {pos}"
    else:
        target, find_err = _find_role(guild, value)
        if find_err:
            return [], "", find_err
        if _same_role(target, moving):
            return [], "", (
                "Error: a role cannot be placed above or below itself"
            )
        target_pos = int(getattr(target, "position", 0) or 0)
        if kind == "above":
            if _role_is_everyone(target, guild):
                insert_at = 0
                relation = "immediately above @everyone"
            elif target_pos >= ceiling:
                return [], "", (
                    f"Error: {_role_ref(target)} is equal/higher than {whose} top "
                    "role; I cannot place a role above it"
                )
            else:
                idx = next(
                    (
                        i
                        for i, item in enumerate(rest)
                        if _same_role(item, target)
                    ),
                    None,
                )
                if idx is None:
                    return [], "", (
                        f"Error: {_role_ref(target)} is not in the range I "
                        "can reorder around"
                    )
                insert_at = idx + 1
                relation = f"immediately above {_role_ref(target)}"
        elif _role_is_everyone(target, guild):
            return [], "", "Error: nothing can sit below @everyone"
        elif target_pos >= ceiling:
            if target_pos == ceiling:
                insert_at = len(rest)
                relation = f"immediately below {_role_ref(target)}"
            else:
                return [], "", (
                    f"Error: {_role_ref(target)} is above {whose} top role; "
                    "I cannot place a role immediately below it"
                )
        else:
            idx = next(
                (
                    i
                    for i, item in enumerate(rest)
                    if _same_role(item, target)
                ),
                None,
            )
            if idx is None:
                return [], "", (
                    f"Error: {_role_ref(target)} is not in the range I "
                    "can reorder around"
                )
            insert_at = idx
            relation = f"immediately below {_role_ref(target)}"
    new_pos = insert_at + 1
    current_pos = next(
        i for i, item in enumerate(movable, start=1) if _same_role(item, moving)
    )
    guild_name = getattr(guild, "name", None) or "this server"
    if current_pos == new_pos:
        summary = (
            f"{_role_ref(moving)} is already {relation} in {guild_name}"
        )
        return [], summary, ""
    summary = (
        f"Moved {_role_ref(moving)} {relation} in {guild_name} "
        f"(now pos {new_pos}; higher number is higher in "
        "Server Settings > Roles)"
    )
    return [(moving, new_pos)], summary, ""


async def _move_role_hierarchy(
    guild,
    me,
    role,
    *,
    position=None,
    above=None,
    below=None,
    reason: str = "",
    actor=None,
) -> str:
    changes, summary, err = _plan_role_move(
        guild,
        me,
        role,
        position=position,
        above=above,
        below=below,
        actor=actor,
    )
    if err:
        return err
    if not changes:
        return summary
    mover = getattr(guild, "edit_role_positions", None)
    if not callable(mover):
        return "Error: this Discord library cannot reorder role positions"
    # Only the moved role: Discord shifts the rest, and a full-band payload
    # that includes managed/booster roles is rejected with 403 (50013).
    moved, new_pos = changes[0]
    payload = {discord.Object(id=int(moved.id)): int(new_pos)}
    try:
        await mover(payload, reason=reason)
    except discord.Forbidden:
        return (
            f"Error: Discord denied reordering {_role_ref(role)} "
            "(manage_roles or hierarchy)"
        )
    except Exception as e:
        return f"Error reordering role: {e}"
    return summary

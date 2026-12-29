"""Discord chess players, turns and board delivery."""

import contextlib
import logging
import os
import re
from io import BytesIO

import discord
from discord import File

from maxwell.identity import identity_values, process_name

logger = logging.getLogger(__name__)


# Chess is optional: if python-chess is missing the chess_* tools will not be
# registered, but nothing else breaks. __CHESS_IMPORTED__ gates the tool classes.
try:  # noqa: E402
    import chess as _chess  # noqa: F401

    from tooling.chess_game import (
        ChessManager as _ChessManager,
        annotate_legal_moves as _chess_annotate_legal_moves,
        choose_bot_move as _chess_choose_bot_move,
        board_ascii as _chess_board_ascii,
        get_manager as _chess_get_manager,
        position_notes as _chess_position_notes,
        render_board_png as _chess_render_board_png,
    )

    __CHESS_IMPORTED__ = True
except ModuleNotFoundError as _chess_err:  # pragma: no cover - missing optional dep
    if _chess_err.name != "chess":
        raise  # An unrelated broken import is a programming error, not a missing chess dependency.
    __CHESS_IMPORTED__ = False
    _ChessManager = None
    _chess_annotate_legal_moves = None
    _chess_choose_bot_move = None
    _chess_board_ascii = None
    _chess_get_manager = None
    _chess_position_notes = None
    _chess_render_board_png = None
    _chess = None
    logger.warning("chess tools disabled: python-chess not importable (%s)", _chess_err)


_CHESS_MENTION_RE = re.compile(r"<@!?(\d+)>")


def _chess_bot_name(bot=None) -> str:
    """Live people-facing name for this process (Maxwell, a nick, …)."""
    user = getattr(bot, "user", None) if bot is not None else None
    name = getattr(bot, "bot_name", None) if bot is not None else None
    name = str(
        name
        or getattr(user, "display_name", None)
        or getattr(user, "name", None)
        or process_name(bot)
        or identity_values().get("bot_name", "")
        or ""
    ).strip()
    return name or process_name(bot) or "Bot"


def _chess_user_label(user) -> str:
    return (
        str(
            getattr(user, "display_name", None)
            or getattr(user, "global_name", None)
            or getattr(user, "name", None)
            or getattr(user, "id", "")
            or "player"
        ).strip()
        or "player"
    )


def _chess_user_names(user) -> list[str]:
    names = []
    for attr in ("display_name", "global_name", "name", "nick"):
        val = getattr(user, attr, None)
        if val:
            names.append(str(val))
    uid = getattr(user, "id", None)
    if uid is not None:
        names.append(str(uid))
    return names


def _chess_is_self(bot, user) -> bool:
    if user is None:
        return False
    bot_user = getattr(bot, "user", None) if bot is not None else None
    uid = str(getattr(user, "id", "") or "")
    bot_id = str(getattr(bot_user, "id", "") or "")
    if uid and bot_id and uid == bot_id:
        return True
    needle = _chess_user_label(user).strip().lower()
    return bool(needle) and needle == _chess_bot_name(bot).lower()


def _chess_lookup_id(bot, message, uid: str):
    """Sync cache lookup only — never fetch over the network from a tool helper."""
    try:
        uid_int = int(uid)
    except (TypeError, ValueError):
        return None
    channel = getattr(message, "channel", None)
    guild = getattr(message, "guild", None) or getattr(channel, "guild", None)
    for obj in (guild, bot):
        if obj is None:
            continue
        for meth in ("get_member", "get_user"):
            fn = getattr(obj, meth, None)
            if not callable(fn):
                continue
            with contextlib.suppress(Exception):
                found = fn(uid_int)
                if found is not None:
                    return found
    return None


def _chess_resolve_player(message, opponent, bot) -> tuple[str, str]:
    """Who this bot is playing: ``(user_id, display_name)``.

    ``opponent`` is a mention, snowflake, or display name. Blank means the
    asker, unless the message @mentioned exactly one other human — then that
    person is the opponent.
    """
    author = getattr(message, "author", None)
    mentions = [u for u in (getattr(message, "mentions", None) or []) if u is not None]
    raw = str(opponent or "").strip()

    def _from_user(user):
        if user is None:
            raise ValueError("no opponent")
        if _chess_is_self(bot, user):
            raise ValueError(
                f"cannot play against {_chess_bot_name(bot)} — pick a human opponent"
            )
        if getattr(user, "bot", False):
            raise ValueError("bot opponents are not supported in chess; pick a human opponent")
        uid = str(getattr(user, "id", "") or "")
        if not uid:
            raise ValueError("opponent has no user id")
        return uid, _chess_user_label(user)

    if not raw:
        author_id = str(getattr(author, "id", "") or "")
        others = [
            u
            for u in mentions
            if not _chess_is_self(bot, u)
            and not getattr(u, "bot", False)
            and str(getattr(u, "id", "") or "") != author_id
        ]
        if len(others) == 1:
            return _from_user(others[0])
        return _from_user(author)

    mention = _CHESS_MENTION_RE.fullmatch(raw)
    if mention:
        uid = mention.group(1)
        for user in mentions:
            if str(getattr(user, "id", "") or "") == uid:
                return _from_user(user)
        found = _chess_lookup_id(bot, message, uid)
        if found is not None:
            return _from_user(found)
        raise ValueError("could not verify that opponent is human; mention a user visible in this server")

    if raw.isdigit() and len(raw) >= 15:
        for user in mentions:
            if str(getattr(user, "id", "") or "") == raw:
                return _from_user(user)
        found = _chess_lookup_id(bot, message, raw)
        if found is not None:
            return _from_user(found)
        raise ValueError("could not verify that opponent is human; mention a user visible in this server")

    needle = raw.lstrip("@").strip().lower()
    pool: list = list(mentions)
    if author is not None:
        pool.append(author)
    channel = getattr(message, "channel", None)
    guild = getattr(message, "guild", None) or getattr(channel, "guild", None)
    getter = getattr(guild, "get_member_named", None) if guild is not None else None
    if callable(getter):
        with contextlib.suppress(Exception):
            named = getter(raw.lstrip("@"))
            if named is not None:
                pool.append(named)
    members = list(getattr(guild, "members", None) or []) if guild is not None else []
    if members and len(members) <= 500:
        pool.extend(members)
    pool.extend(list(getattr(channel, "recipients", None) or []))

    matches = []
    seen: set[str] = set()
    for user in pool:
        uid = str(getattr(user, "id", "") or "") or str(id(user))
        if uid in seen:
            continue
        names = [n.lower() for n in _chess_user_names(user)]
        if needle in names or any(
            n.startswith(needle) and len(needle) >= 3 for n in names
        ):
            seen.add(uid)
            matches.append(user)

    if len(matches) == 1:
        return _from_user(matches[0])
    if len(matches) > 1:
        labels = ", ".join(_chess_user_label(u) for u in matches[:8])
        raise ValueError(
            f"opponent '{raw}' is ambiguous ({labels}). Use a mention or user id."
        )
    raise ValueError(
        f"could not find opponent '{raw}'. Mention them, pass their user id, "
        "or omit opponent to play the person who asked."
    )


def _chess_is_bot_resign(who: str, bot=None) -> bool:
    token = str(who or "").strip().lower().lstrip("@")
    if token in {"bot", "engine", "ai", "me"}:
        return True
    name = _chess_bot_name(bot).lower()
    aliases = {name}
    if name == "maxwell":
        aliases.add("max")
    return token in aliases


def _chess_color_name(color) -> str:
    return "white" if _chess and color == _chess.WHITE else "black"


def _chess_render_safe(game) -> bytes | None:
    """Render the board PNG, or None if Pillow/chess rendering is unavailable.

    The board is oriented for the human player: if they're on black, black sits
    at the bottom so the image reads like their own board, not the standard
    white-at-the-bottom view. Callers degrade to a text-only result rather than
    failing the whole tool.
    """
    try:
        perspective = (
            "black"
            if _chess and getattr(game, "player_color", None) == _chess.BLACK
            else "white"
        )
        return _chess_render_board_png(game.board, perspective=perspective)
    except Exception as exc:  # pragma: no cover - non-fatal
        logger.warning("chess board render failed: %s", exc)
        return None


def _chess_state_text(game, bot_name: str | None = None) -> str:
    """Compact position + legal moves for the model, without image payloads.

    When it is Maxwell's turn this is his entire view of the position, because
    he now picks the move himself instead of delegating to the search. A bare
    SAN list is not enough for that: the annotations say what each move
    captures, whether it checks or mates, and whether the piece lands on a
    square where it is simply taken.
    """
    name = str(bot_name or "").strip() or process_name() or "Bot"
    lines: list[str] = []
    lines.append("CHESS POSITION (FEN; no image needed):")
    lines.append(f"FEN: {game.fen}")
    last_move = game.history_san[-1] if game.history_san else "none"
    lines.append(f"Last move (SAN): {last_move}")
    lines.append(
        f"{name}={_chess_color_name(game.bot_color)} · "
        f"{game.player_name}={_chess_color_name(game.player_color)}"
    )
    result = game.result
    if result:
        lines.append(f"GAME OVER: {result}")
        return "\n".join(lines)

    lines.append(f"To move: {game.turn_label}")
    who = name if game.bot_turn else game.player_name
    lines.append(f"It is {who}'s move.")

    if game.bot_turn:
        # Maxwell's own turn: give him the annotated position, all of it. The
        # legal list is not truncated here — a move he cannot see is a move he
        # cannot play, and in a sharp position the cut-off 49th move is
        # sometimes the only one that does not lose.
        notes: list[str] = []
        annotated: list[str] = []
        if _chess_position_notes is not None:
            with contextlib.suppress(Exception):
                notes = list(_chess_position_notes(game.board))
        if _chess_annotate_legal_moves is not None:
            with contextlib.suppress(Exception):
                annotated = list(_chess_annotate_legal_moves(game.board))
        if notes:
            lines.append("")
            lines.append("POSITION:")
            lines.extend(f"  • {note}" for note in notes)
        moves = annotated or game.legal_san
        lines.append("")
        lines.append(f"YOUR LEGAL MOVES ({len(moves)}) — play exactly one of these:")
        lines.extend(f"  {item}" for item in moves)
        lines.append("")
        lines.append(
            "Pick the move yourself and pass it as chess_move(move='<SAN>'). "
            "Read the tags before choosing: take free material, answer threats "
            "to your own pieces, and do not play a move tagged LOSES THE PIECE "
            "unless you can show it wins more back. Play to win."
        )
    else:
        legal = game.legal_san
        lines.append(f"Legal moves for them ({len(legal)}): {', '.join(legal)}")
    return "\n".join(lines)


def _chess_save_png(bot, game, png: bytes) -> str | None:
    """Best-effort write of the board PNG to data/exports/chess for reuse."""
    try:
        if not png:
            return None
        data_dir = os.path.abspath(
            getattr(getattr(bot, "config", None), "DATA_DIR", "data") or "data"
        )
        out_dir = os.path.join(data_dir, "exports", "chess")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{game.game_id}.png")
        with open(path, "wb") as fh:
            fh.write(png)
        return path
    except Exception as exc:  # pragma: no cover - non-fatal
        logger.warning("Could not persist chess board png: %s", exc)
        return None


async def _chess_post_board(bot, message, game) -> bool:
    """Render once and post the player's board; return whether it was sent."""
    png = _chess_render_safe(game)
    if not png:
        return False
    _chess_save_png(bot, game, png)
    try:
        file = File(BytesIO(png), filename=f"chess-{game.game_id}.png")
        await message.channel.send(file=file)
        return True
    except discord.Forbidden:
        logger.warning(
            "Cannot post chess board in %s — missing permissions",
            getattr(message.channel, "id", "?"),
        )
    except discord.HTTPException as exc:
        logger.warning("Failed to post chess board: %s", exc)
    return False


async def _chess_record(bot, message, text: str) -> None:
    """Record a small chess line to channel memory so the model keeps continuity."""
    try:
        mem = getattr(bot, "memory", None)
        if mem is not None and hasattr(mem, "add_to_channel_memory"):
            channel_id = str(getattr(message.channel, "id", "") or "")
            item = {"author": "Tool", "content": text, "is_tool": True}
            writer = getattr(bot, "add_message_to_memory", None)
            if callable(writer):
                await writer(channel_id, item, message)
            else:
                item["guild_id"] = str(getattr(getattr(message, "guild", None), "id", "") or "")
                await mem.add_to_channel_memory(channel_id, item)
    except Exception as e:  # pragma: no cover
        # Memory write is best-effort; never fail the tool over it.
        logger.debug("Failed to record tool output in channel memory: %s", e)


# game_id -> consecutive illegal/absent moves on Maxwell's own turn. Maxwell
# picks his own moves now, so the failure mode to protect against is a game
# wedged forever because he keeps naming a move that is not legal. After
# _CHESS_MAX_MISSES tries the local search plays one move so the game advances;
# the counter resets on every successful move.
_CHESS_MISSES: dict[str, int] = {}
_CHESS_MAX_MISSES = 3


def _chess_note_miss(game_id: str) -> int:
    key = str(game_id or "")
    if not key:
        return 0
    count = _CHESS_MISSES.get(key, 0) + 1
    _CHESS_MISSES[key] = count
    if len(_CHESS_MISSES) > 256:
        for stale in list(_CHESS_MISSES)[:128]:
            _CHESS_MISSES.pop(stale, None)
    return count


def _chess_clear_misses(game_id: str) -> None:
    _CHESS_MISSES.pop(str(game_id or ""), None)


def _chess_miss_count(game_id: str) -> int:
    return _CHESS_MISSES.get(str(game_id or ""), 0)


def _chess_game_result(
    game,
    *,
    posted: bool,
    bot_name: str | None = None,
) -> str:
    """Text-only model result; board delivery stays in the Discord helper."""
    text = _chess_state_text(game, bot_name=bot_name)
    if posted:
        text += "\nBoard image posted to the channel."
    return text

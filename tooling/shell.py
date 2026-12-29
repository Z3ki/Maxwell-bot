"""Shell input validation and sandbox image management."""

import asyncio
import contextlib
import os
import re
from typing import Any


# Bash heredoc opener at an unquoted `<<`. Models almost always write the
# redirect on the same line as the delimiter (`cat << 'EOF' > file.py`); a
# here-string (`<<<`) is not a heredoc. Optional `<<-` (tab-stripped body)
# is accepted. Callers must only apply this at unquoted `<<` positions —
# a raw substring/regex search false-positives on `python3 -c "...<<Main"`.
_HEREDOC_OPENER_RE = re.compile(
    r"""
    <<(?!<)
    -?
    [ \t]*
    (?:
        '([A-Za-z_][A-Za-z0-9_-]*)'
      | "([A-Za-z_][A-Za-z0-9_-]*)"
      | \\?([A-Za-z_][A-Za-z0-9_-]*)
    )
    """,
    re.VERBOSE,
)


def _heredoc_token(match: re.Match) -> str:
    return match.group(1) or match.group(2) or match.group(3)


def _line_bounds(text: str, idx: int) -> tuple[int, int]:
    start = text.rfind("\n", 0, idx) + 1
    end = text.find("\n", idx)
    if end < 0:
        end = len(text)
    return start, end


def _heredoc_closer_span(
    command: str, body_start: int, delimiter: str
) -> tuple[bool, int | None, int]:
    """Return `(closed, closer_line_start, index_after_heredoc)`."""
    n = len(command)
    if body_start >= n:
        return False, None, n
    pos = body_start
    while pos <= n:
        nl = command.find("\n", pos)
        line_end = n if nl < 0 else nl
        if command[pos:line_end].strip() == delimiter:
            after = n if nl < 0 else nl + 1
            return True, pos, after
        if nl < 0:
            return False, None, n
        pos = nl + 1
    return False, None, n


def _scan_bash_heredocs(command: str) -> tuple[list[dict[str, Any]], bool]:
    """Find real bash heredocs, ignoring `<<` inside quotes or comments.

    Single quotes, double quotes, and `#` comments are not heredoc contexts.
    Here-strings (`<<<`) are skipped. Once an opener is accepted, its body is
    literal text (so `<<` inside the body does not open a nested heredoc).
    """
    text = str(command or "")
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    arith_depth = 0
    blocks: list[dict[str, Any]] = []
    saw_unparsed = False

    while i < n:
        c = text[i]

        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == '"':
                in_double = False
            i += 1
            continue

        # Unquoted command text (including inside backticks / $()).
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        # Arithmetic expansion `$(( ... ))`. A `<<` here is the left-shift
        # operator, never a heredoc opener; without this the shift was reported
        # as an unparseable heredoc and the whole command was rejected.
        if c == "$" and text.startswith("((", i + 1):
            arith_depth += 1
            i += 3
            continue
        if c == ")" and arith_depth > 0 and text.startswith("))", i):
            arith_depth -= 1
            i += 2
            continue
        if c == "'":
            in_single = True
            i += 1
            continue
        if c == '"':
            in_double = True
            i += 1
            continue
        if c == "#" and (i == 0 or text[i - 1] in " \t\n;&|(){}"):
            nl = text.find("\n", i)
            i = n if nl < 0 else nl
            continue
        if arith_depth > 0:
            i += 1
            continue
        if c == "<" and i + 1 < n and text[i + 1] == "<":
            if i + 2 < n and text[i + 2] == "<":
                i += 3
                continue
            match = _HEREDOC_OPENER_RE.match(text, i)
            line_start, line_end = _line_bounds(text, i)
            opener_text = text[line_start:line_end].strip()
            if not match:
                saw_unparsed = True
                i += 2
                continue
            delimiter = _heredoc_token(match)
            body_start = n if line_end >= n else line_end + 1
            closed, closer_start, after = _heredoc_closer_span(
                text, body_start, delimiter
            )
            blocks.append(
                {
                    "delimiter": delimiter,
                    "opener_text": opener_text,
                    "body_start": body_start,
                    "closer_start": closer_start,
                    "after": after,
                    "closed": closed,
                }
            )
            i = after
            continue
        i += 1

    return blocks, saw_unparsed


def _heredoc_delimiter(line: str) -> str | None:
    """Return the heredoc delimiter token if `line` opens a heredoc."""
    blocks, _ = _scan_bash_heredocs(line)
    if not blocks:
        return None
    return str(blocks[0]["delimiter"])


def _strip_heredoc_blocks(command: str) -> str:
    """Return `command` with heredoc bodies removed.

    A heredoc looks like `... << 'EOF'` (or `<< "EOF"` / `<<EOF` / `<<-EOF`)
    followed by lines of literal content ending with a line containing only
    the delimiter. Redirects and pipes after the delimiter on the opener line
    (`cat << 'EOF' > file`, `python3 - <<'PY' | tee out.py`) are part of the
    command, not the body. Stripping the body lets us validate the remaining
    (non-heredoc) parts as a single line.
    """
    text = str(command or "")
    blocks, _ = _scan_bash_heredocs(text)
    if not blocks:
        return text.rstrip("\n")
    out: list[str] = []
    prev = 0
    for block in blocks:
        body_start = int(block["body_start"])
        out.append(text[prev:body_start])
        if block["closed"]:
            closer_start = int(block["closer_start"])
            after = int(block["after"])
            out.append(text[closer_start:after])
            prev = after
        else:
            prev = len(text)
            break
    out.append(text[prev:])
    return "".join(out).rstrip("\n")


def _unterminated_heredoc_error(command: str) -> str | None:
    """Explain a newline violation caused by a malformed heredoc.

    Return a targeted hint when a heredoc was never closed so the caller
    is told exactly what to fix.
    """
    blocks, saw_unparsed_opener = _scan_bash_heredocs(command)
    for block in blocks:
        if not block["closed"]:
            opener = str(block["delimiter"])
            opener_text = str(block["opener_text"])
            return (
                f"heredoc opened with `{opener_text}` but never closed — add a final "
                f"line containing exactly `{opener}` (nothing else, no trailing text)"
            )
    if saw_unparsed_opener:
        return (
            "could not parse the heredoc opener — use `cat << 'EOF' > file` "
            "(quoted delimiter; `> file` on the same line is fine), then the "
            "file body, then a line containing only EOF"
        )
    return None


async def _run_docker_cmd(
    *args: str, timeout: int = 30, output_limit: int | None = None
):
    """Run one `docker` command. Returns ``((stdout, stderr), returncode)``."""
    proc = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        if output_limit is None:
            output = proc.communicate()
        else:
            limit = max(0, int(output_limit))

            async def _read_limited(stream):
                data = bytearray()
                while True:
                    chunk = await stream.read(4096)
                    if not chunk:
                        break
                    if len(data) < limit:
                        data.extend(chunk[: limit - len(data)])
                return bytes(data)

            output = asyncio.gather(
                _read_limited(proc.stdout),
                _read_limited(proc.stderr),
                proc.wait(),
            )
            result = await asyncio.wait_for(output, timeout=timeout)
            return (result[0], result[1]), result[2]
        return await asyncio.wait_for(output, timeout=timeout), proc.returncode
    except (asyncio.TimeoutError, asyncio.CancelledError):
        # 2026-07-21: also catch CancelledError. If the parent
        # task is cancelled (channel lock timeout, bot shutdown,
        # ,cancel command), proc.communicate() raises CancelledError
        # and the old `except TimeoutError` did not match — the
        # subprocess was left running, eventually filling the
        # stdout/stderr pipes and wedging the container.
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.communicate()
            await proc.wait()
        raise


# Image used by the shell sandbox. Built from docker/Dockerfile on first use.
SANDBOX_IMAGE_NAME = "maxwell-shell"
SANDBOX_DOCKERFILE_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "docker")
)


async def _ensure_sandbox_image(image: str = SANDBOX_IMAGE_NAME) -> None:
    """Build the sandbox image if it is not present. Idempotent."""
    try:
        (_stdout, _stderr), code = await _run_docker_cmd(
            "image", "inspect", image, timeout=15
        )
    except FileNotFoundError as exc:
        raise RuntimeError("docker is not installed or not on PATH") from exc
    except asyncio.TimeoutError as exc:
        raise RuntimeError("docker did not respond") from exc
    if code == 0:
        return
    (_stdout, stderr), build_code = await _run_docker_cmd(
        "build", "-t", image, SANDBOX_DOCKERFILE_DIR, timeout=900
    )
    if build_code != 0:
        raise RuntimeError(
            stderr.decode(errors="replace").strip() or "docker build failed"
        )

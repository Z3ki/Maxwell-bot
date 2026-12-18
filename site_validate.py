"""Static checks for a generated site, with no browser and no JS execution.

create_site and edit_site publish whatever the model wrote. A 200 response
hides a missing script, an unclosed brace, and a button that does nothing.
This module reads the files already on disk (or an in-memory bundle) and
returns problems the model can fix with edit_site before calling the page done.

It does not run page script. Runtime console errors stay in site_test, which
drives a real browser when one is installed.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse

# Playbook returned by the site_guide tool. Kept off the standing system
# prompt so ordinary Discord turns do not pay for it.
SITE_GUIDE = """\
Build the real page or app on the first pass. Call this once, then create_site or edit_site.

Shape
- Pick one job: landing page, game, calculator, dashboard, or tool. Finish that job.
- Prefer index.html + style.css + app.js when there is real behavior. One HTML file is enough when the page is small.
- On an existing site, edit_site action=list or read, then replace or patches. Do not create_site again to change a line.
- patches is a list of {path, find, replace, all} applied together. find must match the file exactly.

Interaction
- Every button, input, and key does something visible. No empty onclick, no href="#" navigation, no "Loading…" div whose script never fills it.
- A game needs input, rules, a win or lose state, and a way to restart. A calculator computes and shows the result. A dashboard shows real rows. A tool validates input and renders the output on the page.
- Put the data in the page. Do not fetch a backend you did not deploy with site_server.

Layout
- Start with <!DOCTYPE html>, a <title>, and <meta name="viewport" content="width=device-width, initial-scale=1">.
- It has to work on a phone and a desktop: fluid width, no sideways scroll, controls big enough to tap, text you can read, a visible focus state.
- Invent a distinct look. Do not repeat a generic purple-gradient card page unless the user asked for that.
- Visible text uses real line breaks or <br>. Never the two characters backslash and n.

Files and APIs
- script, link, and img URLs are relative files you actually write (style.css, app.js, images/x.png). /style.css means the site root.
- Static page: no backend. Public shared notes: create_site backend=true and follow the KV guide it returns. KV is world-writable. Never put secrets or private data there.
- Accounts, custom routes, WebSockets, secrets, or SQLite: site_server. Listen on 0.0.0.0:$PORT. Define routes without the /bot/<name>/api prefix. In the page, use the apiBase from that tool's contract: new URL(mount, location.origin), then fetch(new URL("notes", apiBase)). Never fetch("/api/...") and never localhost.
- Read secrets from environment variables in the backend, never from HTML or JS.

Before you say it works
- edit_site action=check. Fix every problem (syntax, missing file, empty page, dead controls). Suggestions are the responsive nits.
- site_test once. Fix console errors, failed requests, and a page that did not render, then test once more.
- Send the URL only after that. If a problem remains, say what is broken.
"""

_MAX_SCAN_BYTES = 500_000
_MAX_ISSUES = 12
_SKIP_REF_PREFIXES = (
    "data:",
    "javascript:",
    "mailto:",
    "tel:",
    "blob:",
    "#",
)
_JS_TYPES = frozenset(
    {"", "text/javascript", "application/javascript", "module", "text/js"}
)
_LINK_LOCAL_RELS = frozenset(
    {"stylesheet", "icon", "apple-touch-icon", "manifest", "preload", "modulepreload"}
)
_LOADING_RE = re.compile(
    r"^(?:loading|initiali[sz]ing|please wait|starting|booting|connecting|one moment)[.!\u2026\s]*$",
    re.IGNORECASE,
)
_BEHAVIOR_RE = re.compile(
    r"addEventListener|\bonclick\b|\boninput\b|\bonchange\b|\bonsubmit\b|"
    r"\bonkeydown\b|\bonkeyup\b|\bonpointerdown\b|requestAnimationFrame|"
    r"\bsetInterval\b|\bsetTimeout\b"
)
_CSS_URL_RE = re.compile(r"url\(\s*([^)]+)\)", re.IGNORECASE)
_CSS_IMPORT_RE = re.compile(
    r"@import\s+(?:url\(\s*)?['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)
_NON_VALUE_WORDS = frozenset(
    {
        "await",
        "break",
        "case",
        "catch",
        "class",
        "const",
        "continue",
        "debugger",
        "default",
        "delete",
        "do",
        "else",
        "enum",
        "export",
        "extends",
        "finally",
        "for",
        "function",
        "if",
        "import",
        "in",
        "instanceof",
        "let",
        "new",
        "of",
        "return",
        "switch",
        "throw",
        "try",
        "typeof",
        "var",
        "void",
        "while",
        "with",
        "yield",
    }
)
_TEXT_SUFFIXES = frozenset(
    {".html", ".htm", ".js", ".mjs", ".cjs", ".css", ".svg", ".json", ".txt", ".md"}
)


@dataclass(frozen=True)
class SiteIssue:
    severity: str  # "error" or "warn"
    path: str
    message: str


def js_syntax_error(source: str) -> str | None:
    """First definite JavaScript syntax problem, or None.

    A scanner, not an interpreter: strings, comments, templates, and regex
    literals are skipped so braces inside them do not count. Ambiguous
    minified bundles should be skipped by the caller.
    """
    s = source or ""
    if s.startswith("#!"):
        nl = s.find("\n")
        s = "" if nl < 0 else s[nl + 1 :]
    n = len(s)
    i = 0
    modes = ["code"]
    openers: list[str] = []
    last_value = False

    def at(idx: int) -> str:
        return f"line {s.count(chr(10), 0, idx) + 1}"

    while i < n:
        mode = modes[-1]
        c = s[i]
        if mode == "template":
            if c == "\\":
                if i + 1 >= n:
                    return f"unclosed template string ({at(i)})"
                i += 2
                continue
            if c == "`":
                modes.pop()
                last_value = True
                i += 1
                continue
            if c == "$" and i + 1 < n and s[i + 1] == "{":
                modes.append("code")
                openers.append("${")
                last_value = False
                i += 2
                continue
            i += 1
            continue

        if c in " \t\r\n":
            i += 1
            continue
        if c == "/" and i + 1 < n and s[i + 1] == "/":
            nl = s.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue
        if c == "/" and i + 1 < n and s[i + 1] == "*":
            end = s.find("*/", i + 2)
            if end < 0:
                return f"unclosed block comment ({at(i)})"
            i = end + 2
            continue
        if c in "'\"":
            end = _consume_quoted(s, i, c)
            if end is None:
                return f"unclosed string ({at(i)})"
            i = end
            last_value = True
            continue
        if c == "`":
            modes.append("template")
            i += 1
            continue
        if s.startswith(("++", "--"), i):
            i += 2
            if not last_value:
                last_value = False
            continue
        if c == "/":
            if not last_value:
                end = _consume_regex(s, i)
                if end is None:
                    return f"unclosed regex literal ({at(i)})"
                i = end
                last_value = True
                continue
            i += 2 if i + 1 < n and s[i + 1] == "=" else 1
            last_value = False
            continue
        if c.isdigit() or (c == "." and i + 1 < n and s[i + 1].isdigit()):
            i = _consume_number(s, i)
            last_value = True
            continue
        if c.isalpha() or c in "_$" or ord(c) > 127:
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] in "_$" or ord(s[j]) > 127):
                j += 1
            word = s[i:j]
            i = j
            if word.startswith("#"):
                last_value = True
            else:
                last_value = word not in _NON_VALUE_WORDS
            continue
        if c == "#":
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] in "_$" or ord(s[j]) > 127):
                j += 1
            if j == i + 1:
                return f"stray '#' ({at(i)})"
            i = j
            last_value = True
            continue
        if c == ".":
            if s.startswith("...", i):
                i += 3
                last_value = False
                continue
            i += 1
            continue
        if c in "([{":
            openers.append(c)
            last_value = False
            i += 1
            continue
        if c in ")]":
            want = "(" if c == ")" else "["
            if not openers or openers[-1] != want:
                return f"unexpected '{c}' ({at(i)})"
            openers.pop()
            last_value = True
            i += 1
            continue
        if c == "}":
            if not openers:
                return f"unexpected '}}' ({at(i)})"
            top = openers.pop()
            if top == "${":
                if len(modes) < 2 or modes[-1] != "code":
                    return f"unexpected '}}' ({at(i)})"
                modes.pop()
                i += 1
                continue
            if top != "{":
                return f"unexpected '}}' ({at(i)})"
            last_value = True
            i += 1
            continue
        if c in ":;,?":
            last_value = False
            i += 1
            continue
        if c in "=+-*%<>!&|^~":
            last_value = False
            i += 1
            continue
        return f"unexpected {c!r} ({at(i)})"

    if modes[-1] == "template":
        return "unclosed template string (end of file)"
    if len(modes) != 1:
        return "unclosed template expression (end of file)"
    if openers:
        kind = openers[-1]
        label = {"(": ")", "[": "]", "{": "}", "${": "}"}.get(kind, kind)
        return f"unclosed '{kind}' — missing '{label}' (end of file)"
    return None


def css_syntax_error(source: str) -> str | None:
    """Unclosed CSS string, comment, or brace. None when the block balances."""
    s = source or ""
    n = len(s)
    i = 0
    depth = 0
    while i < n:
        c = s[i]
        if c in " \t\r\n":
            i += 1
            continue
        if c == "/" and i + 1 < n and s[i + 1] == "*":
            end = s.find("*/", i + 2)
            if end < 0:
                return f"unclosed comment (line {s.count(chr(10), 0, i) + 1})"
            i = end + 2
            continue
        if c in "'\"":
            end = _consume_quoted(s, i, c)
            if end is None:
                return f"unclosed string (line {s.count(chr(10), 0, i) + 1})"
            i = end
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth < 0:
                return f"unexpected '}}' (line {s.count(chr(10), 0, i) + 1})"
        i += 1
    if depth > 0:
        return f"unclosed '}}' — {depth} brace(s) still open (end of file)"
    return None


def analyze_files(
    files: dict[str, str],
    *,
    slug: str,
    skip_contents: set[str] | None = None,
) -> list[SiteIssue]:
    """Check an in-memory site. Keys are site-relative paths.

    ``skip_contents`` names files that exist but were not scanned (too large
    or binary). They still count as present for asset references.
    """
    skipped = skip_contents or set()
    present = {key.replace("\\", "/").lstrip("/") for key in files}
    issues: list[SiteIssue] = []
    if "index.html" not in present and "index.htm" not in present:
        issues.append(
            SiteIssue("error", "index.html", "missing entrypoint index.html")
        )

    js_blobs: list[str] = []
    html_behavior = False
    dead_buttons: list[tuple[str, int]] = []

    for rel in sorted(present):
        if len(issues) >= _MAX_ISSUES:
            break
        if rel in skipped:
            continue
        suffix = Path(rel).suffix.lower()
        text = files.get(rel)
        if text is None:
            text = ""
        if suffix in {".js", ".mjs", ".cjs"}:
            js_blobs.append(text)
            if not _minified(text):
                err = js_syntax_error(text)
                if err:
                    issues.append(SiteIssue("error", rel, f"JavaScript syntax: {err}"))
            continue
        if suffix == ".css":
            err = css_syntax_error(text)
            if err:
                issues.append(SiteIssue("error", rel, f"CSS syntax: {err}"))
            _missing_refs(issues, rel, _css_refs(text), rel, present, slug)
            continue
        if suffix not in {".html", ".htm"}:
            continue
        page = _HtmlPage()
        try:
            page.feed(text)
            page.close()
        except Exception as exc:
            issues.append(SiteIssue("error", rel, f"HTML could not be read ({exc})"))
            continue
        if page.truncated or _tag_dangling(text):
            issues.append(
                SiteIssue(
                    "error",
                    rel,
                    "file looks truncated (a tag or script never closes)",
                )
            )
        for idx, script in enumerate(page.scripts, 1):
            if script["src"]:
                _missing_refs(issues, rel, [script["src"]], rel, present, slug, kind="script")
            body = script["body"]
            if body.strip():
                js_blobs.append(body)
                if not _minified(body):
                    err = js_syntax_error(body)
                    if err:
                        label = "inline script" if len(page.scripts) == 1 else f"inline script {idx}"
                        issues.append(
                            SiteIssue("error", rel, f"{label}: JavaScript syntax: {err}")
                        )
        for style in page.styles:
            err = css_syntax_error(style)
            if err:
                issues.append(SiteIssue("error", rel, f"inline style: CSS syntax: {err}"))
            _missing_refs(issues, rel, _css_refs(style), rel, present, slug)
        _missing_refs(issues, rel, page.assets, rel, present, slug)
        if page.handler_attrs:
            html_behavior = True
        if rel in {"index.html", "index.htm"}:
            issues.extend(_entrypoint_issues(rel, text, page))
        if page.dead_buttons:
            dead_buttons.append((rel, page.dead_buttons))

    combined = "\n".join(js_blobs)
    if dead_buttons and not html_behavior and not _BEHAVIOR_RE.search(combined):
        where, count = dead_buttons[0]
        extra = sum(n for _, n in dead_buttons)
        issues.append(
            SiteIssue(
                "error",
                where,
                f"{extra} button(s) do nothing — no click handler and no form. "
                "Wire them or remove them.",
            )
        )
    return _dedupe(issues)[:_MAX_ISSUES]


def analyze_directory(site_dir: str, slug: str) -> list[SiteIssue]:
    """Read text files under site_dir and check them. Never raises on one bad file."""
    base = Path(site_dir)
    files: dict[str, str] = {}
    skipped: set[str] = set()
    if not base.is_dir():
        return [SiteIssue("error", "index.html", "site directory is missing")]
    count = 0
    for path in sorted(base.rglob("*")):
        if count >= 80:
            break
        if not path.is_file() or path.name.endswith(".tmp") or path.name.startswith("."):
            continue
        try:
            rel = path.relative_to(base).as_posix()
        except ValueError:
            continue
        if any(part.startswith(".") or part == ".." for part in Path(rel).parts):
            continue
        suffix = Path(rel).suffix.lower()
        if suffix not in _TEXT_SUFFIXES and suffix != "":
            # Images and fonts still count as present files.
            files[rel] = ""
            count += 1
            continue
        try:
            blob = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in blob[:1024] or len(blob) > _MAX_SCAN_BYTES:
            files[rel] = ""
            skipped.add(rel)
        else:
            files[rel] = blob.decode("utf-8", errors="replace")
        count += 1
    # Presence checks need the real names even when contents were skipped.
    return analyze_files(files, slug=slug, skip_contents=skipped)


def format_issues(issues: list[SiteIssue]) -> str:
    """Tool-result block. Always names the verdict so silence is not a pass."""
    errors = [item for item in issues if item.severity == "error"]
    warns = [item for item in issues if item.severity != "error"]
    lines: list[str] = []
    if errors:
        lines.append(
            f"CHECK: {len(errors)} problem(s). Fix with edit_site before you say this works:"
        )
        lines.extend(f"  • {item.path}: {item.message}" for item in errors[:_MAX_ISSUES])
    else:
        lines.append("CHECK: no syntax, missing-file, or empty-page problems.")
    if warns:
        lines.append("Suggestions:")
        lines.extend(f"  • {item.path}: {item.message}" for item in warns[:6])
    return "\n".join(lines)


def format_directory_check(site_dir: str, slug: str) -> str:
    return format_issues(analyze_directory(site_dir, slug))


def _entrypoint_issues(rel: str, text: str, page: "_HtmlPage") -> list[SiteIssue]:
    found: list[SiteIssue] = []
    if not text.strip():
        found.append(SiteIssue("error", rel, "entrypoint is empty"))
        return found
    if "<" not in text:
        found.append(SiteIssue("error", rel, "entrypoint has no HTML tags"))
        return found
    visible = _visible_text(text)
    has_script = any(part.strip() for part in (s["body"] for s in page.scripts)) or any(
        s["src"] for s in page.scripts
    )
    if _LOADING_RE.match(visible) and not has_script:
        found.append(
            SiteIssue(
                "error",
                rel,
                "page is only a loading shell and no script mounts the app",
            )
        )
    elif not visible and not has_script and not page.media:
        found.append(
            SiteIssue(
                "error",
                rel,
                "entrypoint has no visible content and no script",
            )
        )
    if page.is_document and not page.has_viewport:
        found.append(
            SiteIssue(
                "warn",
                rel,
                'add <meta name="viewport" content="width=device-width, initial-scale=1"> '
                "so the layout fits phones",
            )
        )
    return found


def _missing_refs(
    issues: list[SiteIssue],
    label: str,
    refs: list[str],
    page_rel: str,
    present: set[str],
    slug: str,
    *,
    kind: str = "file",
) -> None:
    for raw in refs:
        if len(issues) >= _MAX_ISSUES:
            return
        resolved = resolve_site_ref(page_rel, raw, slug)
        if resolved is None:
            continue
        if resolved == "..":
            issues.append(
                SiteIssue("error", label, f"{raw!r} escapes the site directory")
            )
            continue
        if _present(resolved, present):
            continue
        noun = "script" if kind == "script" or resolved.endswith((".js", ".mjs", ".cjs")) else "file"
        if noun == "file" and resolved.endswith(".css"):
            noun = "stylesheet"
        issues.append(
            SiteIssue(
                "error",
                label,
                f"missing local {noun} {resolved} (referenced as {raw.strip()!r})",
            )
        )


def resolve_site_ref(page_rel: str, raw: str, slug: str) -> str | None:
    """Site-relative path, None to skip, or '..' when the ref escapes the site."""
    text = (raw or "").strip()
    if not text or text.lower().startswith(_SKIP_REF_PREFIXES):
        return None
    if text.startswith("//"):
        return None
    parsed = urlparse(text)
    if parsed.scheme in {"http", "https"}:
        path = unquote(parsed.path or "")
        marker = f"/bot/{slug}/"
        if marker not in path:
            return None
        rel = path.split(marker, 1)[1]
    else:
        path = unquote((parsed.path or text).split("#", 1)[0].split("?", 1)[0])
        if not path or path.startswith("#"):
            return None
        if path.startswith("/"):
            marker = f"/bot/{slug}/"
            if marker in path:
                rel = path.split(marker, 1)[1]
            elif path.startswith("/api/"):
                return None
            else:
                rel = path.lstrip("/")
        else:
            base = posixpath.dirname(page_rel.replace("\\", "/"))
            rel = posixpath.normpath(posixpath.join(base, path))
            if rel == ".":
                return None
    rel = rel.strip("/")
    if not rel:
        return None
    parts = [part for part in rel.split("/") if part and part != "."]
    if any(part == ".." or part.startswith(".") for part in parts):
        return ".."
    return "/".join(parts)


class _HtmlPage(HTMLParser):
    """Pull scripts, stylesheets, asset URLs, and dead buttons out of one page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.scripts: list[dict[str, str]] = []
        self.styles: list[str] = []
        self.assets: list[str] = []
        self.media = False
        self.has_viewport = False
        self.is_document = False
        self.handler_attrs = False
        self.dead_buttons = 0
        self.truncated = False
        self._form = 0
        self._script: dict[str, str] | None = None
        self._style: list[str] | None = None
        self._skip_script_body = False

    def handle_decl(self, decl: str) -> None:
        if "doctype" in str(decl or "").lower():
            self.is_document = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, close=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, close=True)

    def handle_endtag(self, tag: str) -> None:
        name = (tag or "").lower()
        if name == "form" and self._form:
            self._form -= 1
        if name == "script" and self._script is not None:
            self.scripts.append(self._script)
            self._script = None
            self._skip_script_body = False
        if name == "style" and self._style is not None:
            self.styles.append("".join(self._style))
            self._style = None

    def handle_data(self, data: str) -> None:
        if self._script is not None and not self._skip_script_body:
            self._script["body"] += data
        if self._style is not None:
            self._style.append(data)

    def close(self) -> None:
        super().close()
        if self._script is not None or self._style is not None:
            self.truncated = True

    def _start(self, tag: str, attrs: list[tuple[str, str | None]], *, close: bool) -> None:
        name = (tag or "").lower()
        attr = {str(key or "").lower(): ("" if value is None else str(value)) for key, value in attrs}
        if name in {"html", "head", "body"}:
            self.is_document = True
        if name == "meta" and attr.get("name", "").lower() == "viewport":
            self.has_viewport = True
        if name == "form" and not close:
            self._form += 1
        for key, value in attr.items():
            if key.startswith("on") and value.strip() and value.strip() not in {"void(0)", "return false"}:
                self.handler_attrs = True
        if name == "script":
            src = attr.get("src", "").strip()
            kind = attr.get("type", "").strip().lower()
            self._script = {"src": src, "body": "", "type": kind}
            self._skip_script_body = bool(kind) and kind not in _JS_TYPES
            if close:
                self.scripts.append(self._script)
                self._script = None
            return
        if name == "style" and not close:
            self._style = []
            return
        if name == "link":
            rels = set(attr.get("rel", "").lower().split())
            href = attr.get("href", "").strip()
            if href and (not rels or rels & _LINK_LOCAL_RELS):
                if rels & {"preconnect", "dns-prefetch", "canonical", "alternate"} and not (
                    rels & _LINK_LOCAL_RELS
                ):
                    return
                self.assets.append(href)
            return
        if name in {"img", "source", "video", "audio", "embed", "iframe", "track"}:
            self.media = True
            for key in ("src", "poster"):
                if attr.get(key, "").strip():
                    self.assets.append(attr[key].strip())
            return
        if name in {"canvas", "svg", "object"}:
            self.media = True
        if name == "button":
            button_type = attr.get("type", "").lower()
            in_form = self._form > 0 or bool(attr.get("form"))
            onclick = attr.get("onclick", "").strip()
            wired = bool(onclick) and onclick not in {"void(0)", "return false", "#"}
            if not wired and not (in_form and button_type != "button"):
                self.dead_buttons += 1


def _css_refs(text: str) -> list[str]:
    refs = [match.group(1).strip().strip("'\"") for match in _CSS_URL_RE.finditer(text or "")]
    refs.extend(match.group(1).strip() for match in _CSS_IMPORT_RE.finditer(text or ""))
    return [ref for ref in refs if ref]


def _present(rel: str, present: set[str]) -> bool:
    if rel in present:
        return True
    if rel.endswith("/index.html"):
        return rel[: -len("index.html")].rstrip("/") in present
    folder = rel.rstrip("/") + "/index.html"
    return folder in present


def _visible_text(html: str) -> str:
    without = re.sub(r"<script\b[^>]*>.*?</script>", " ", html or "", flags=re.I | re.S)
    without = re.sub(r"<style\b[^>]*>.*?</style>", " ", without, flags=re.I | re.S)
    without = re.sub(r"<[^>]+>", " ", without)
    return " ".join(without.split())


def _tag_dangling(text: str) -> bool:
    stripped = (text or "").rstrip()
    if not stripped:
        return False
    if stripped.endswith("<"):
        return True
    return bool(re.search(r"<[A-Za-z!/][^>\n]*$", stripped))


def _minified(text: str) -> bool:
    lines = (text or "").splitlines() or [text or ""]
    return max((len(line) for line in lines), default=0) > 4000


def _dedupe(issues: list[SiteIssue]) -> list[SiteIssue]:
    seen: set[tuple[str, str, str]] = set()
    out: list[SiteIssue] = []
    for item in issues:
        key = (item.severity, item.path, item.message)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _consume_quoted(source: str, start: int, quote: str) -> int | None:
    i = start + 1
    n = len(source)
    while i < n:
        c = source[i]
        if c == "\\":
            if i + 1 >= n:
                return None
            i += 2
            continue
        if c == "\n":
            return None
        if c == quote:
            return i + 1
        i += 1
    return None


def _consume_number(source: str, start: int) -> int:
    i = start
    n = len(source)
    if source[i] == "0" and i + 1 < n and source[i + 1] in "xXoObB":
        i += 2
        while i < n and (source[i].isalnum() or source[i] == "_"):
            i += 1
        return i
    saw_exp = False
    saw_dot = source[i] == "."
    while i < n:
        c = source[i]
        if c.isdigit() or c == "_":
            i += 1
            continue
        if c == "." and not saw_dot and not saw_exp:
            saw_dot = True
            i += 1
            continue
        if c in "eE" and not saw_exp:
            saw_exp = True
            i += 1
            if i < n and source[i] in "+-":
                i += 1
            continue
        break
    return i


def _consume_regex(source: str, start: int) -> int | None:
    """start points at the opening slash. Returns the index after the flags."""
    i = start + 1
    n = len(source)
    in_class = False
    while i < n:
        c = source[i]
        if c == "\n":
            return None
        if c == "\\":
            if i + 1 >= n:
                return None
            i += 2
            continue
        if c == "[" and not in_class:
            in_class = True
        elif c == "]" and in_class:
            in_class = False
        elif c == "/" and not in_class:
            i += 1
            while i < n and source[i].isalpha():
                i += 1
            return i
        i += 1
    return None

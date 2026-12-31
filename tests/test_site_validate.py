"""Static site checks, multi-file patches, and the on-demand site playbook."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from maxwell.sites import validate as site_validate
from bot_tools import CreateSiteTool, EditSiteTool, SiteGuideTool
from plugins.sites.impl import SiteGuideTool as RegisteredGuide


PAGE = (
    "<!DOCTYPE html><html><head>"
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    "<title>t</title></head><body><h1>hi</h1></body></html>"
)

APP_HTML = """<!DOCTYPE html>
<html><head>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tip</title>
<link rel="stylesheet" href="style.css">
</head><body>
<h1>Tip</h1>
<button id="go" type="button">Calculate</button>
<p id="out"></p>
<script src="app.js"></script>
</body></html>
"""

APP_CSS = (
    "body { font: 16px/1.4 sans-serif; margin: 1rem; }\nbutton { min-height: 44px; }\n"
)

APP_JS = """\
const out = document.querySelector("#out");
document.querySelector("#go").addEventListener("click", () => {
  const n = Number(document.querySelector("#bill")?.value);
  out.textContent = Number.isFinite(n) ? (n * 1.2).toFixed(2) : "Enter a number";
});
"""


def test_js_scanner_accepts_real_app_code():
    sample = """
    const items = [1, 2, 3];
    function add(a, b) { return a + b; }
    const html = `<li>${items.map(n => `<b>${n}</b>`).join("")}</li>`;
    const re = /https?:\\/\\/[^\\s]+/gi;
    const div = (1 + 2) / 3;
    const tmpl = `a ${ /}/.test("}") ? "}" : "{" } b`;
    return /a{1,2}/;
    """
    assert site_validate.js_syntax_error(sample) is None
    assert site_validate.js_syntax_error(APP_JS) is None
    assert site_validate.js_syntax_error("const x = 1;") is None
    assert site_validate.js_syntax_error("1") is None


@pytest.mark.parametrize(
    "source, snippet",
    [
        ("function () { return 1;", "unclosed"),
        ('const x = "hi', "unclosed string"),
        ("const y = `oops ${name", "unclosed"),
        ("/* never ends", "unclosed block comment"),
        ("const z = {", "unclosed"),
        ("const n = (1 + 2;", "unclosed"),
    ],
)
def test_js_scanner_reports_definite_breaks(source, snippet):
    err = site_validate.js_syntax_error(source)
    assert err is not None
    assert snippet in err


def test_css_scanner_balances_braces_and_strings():
    assert site_validate.css_syntax_error(APP_CSS) is None
    assert site_validate.css_syntax_error("body { content: 'a}b'; }") is None
    assert "unclosed" in (site_validate.css_syntax_error("body { color: red") or "")
    assert "unclosed string" in (
        site_validate.css_syntax_error('a { content: "oops }') or ""
    )


def test_finished_app_bundle_is_clean():
    issues = site_validate.analyze_files(
        {"index.html": APP_HTML, "style.css": APP_CSS, "app.js": APP_JS},
        slug="tip",
    )
    assert issues == []


def test_missing_script_empty_page_and_dead_button_are_problems():
    missing = site_validate.analyze_files(
        {"index.html": APP_HTML, "style.css": APP_CSS},
        slug="tip",
    )
    assert any("missing local script app.js" in item.message for item in missing)

    empty = site_validate.analyze_files(
        {"index.html": "<!DOCTYPE html><html><body></body></html>"},
        slug="empty",
    )
    assert any("no visible content" in item.message for item in empty)

    shell = site_validate.analyze_files(
        {"index.html": "<html><body>Loading…</body></html>"},
        slug="shell",
    )
    assert any("loading shell" in item.message for item in shell)

    dead = site_validate.analyze_files(
        {
            "index.html": (
                "<!DOCTYPE html><html><head>"
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                "</head><body><button type='button'>Go</button></body></html>"
            )
        },
        slug="dead",
    )
    assert any("do nothing" in item.message for item in dead)


def test_submit_button_canvas_drawing_and_root_absolute_assets_are_ok():
    form = (
        "<!DOCTYPE html><html><head>"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "</head><body><form><button>Save</button></form></body></html>"
    )
    assert site_validate.analyze_files({"index.html": form}, slug="form") == []

    canvas = """<!DOCTYPE html><html><body>
<canvas id="c"></canvas>
<script>
const c = document.getElementById('c').getContext('2d');
c.fillStyle = '#c45c26';
c.fillRect(10, 10, 80, 80);
</script>
</body></html>"""
    issues = site_validate.analyze_files({"index.html": canvas}, slug="dots")
    assert not any(item.severity == "error" for item in issues)

    rooted = (
        "<!DOCTYPE html><html><head>"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<link rel="stylesheet" href="/style.css">'
        '<script src="/bot/demo/app.js"></script>'
        "</head><body><h1>Hi</h1></body></html>"
    )
    assert (
        site_validate.analyze_files(
            {"index.html": rooted, "style.css": "a{}", "app.js": "1"},
            slug="demo",
        )
        == []
    )


def test_relative_assets_resolve_from_the_page_directory():
    html = '<html><body><img src="photo.png"><script src="../app.js"></script></body></html>'
    issues = site_validate.analyze_files(
        {"about/index.html": html, "index.html": "<h1>home</h1>", "app.js": "1"},
        slug="demo",
    )
    assert any("photo.png" in item.message for item in issues)
    assert not any(
        item.message.endswith("app.js") or "script app.js" in item.message
        for item in issues
    )


def test_refs_that_escape_the_site_are_rejected():
    html = '<html><body><script src="../secret.js"></script><h1>x</h1></body></html>'
    issues = site_validate.analyze_files({"index.html": html}, slug="demo")
    assert any("escapes" in item.message for item in issues)


def test_external_urls_and_minified_bundles_are_not_false_errors():
    html = (
        '<html><head><script src="https://cdn.example/lib.js"></script></head>'
        "<body><h1>ok</h1></body></html>"
    )
    assert not any(
        item.severity == "error"
        for item in site_validate.analyze_files({"index.html": html}, slug="demo")
    )
    huge = "function ok(){return 1;}" + ("x" * 5000)
    # A long line is treated as a bundle and not rejected on scanner quirks.
    assert (
        site_validate.analyze_files(
            {
                "index.html": "<h1>ok</h1><script src='vendor.js'></script>",
                "vendor.js": huge,
            },
            slug="demo",
        )
        == []
    )


def test_viewport_is_a_suggestion_not_a_failed_check():
    html = "<!DOCTYPE html><html><head><title>t</title></head><body><h1>hi</h1></body></html>"
    text = site_validate.format_issues(
        site_validate.analyze_files({"index.html": html}, slug="t")
    )
    assert "no syntax, missing-file, or empty-page problems" in text
    assert "viewport" in text
    assert "problem(s)" not in text


def test_unscanned_large_files_stay_present_without_an_empty_page_error():
    issues = site_validate.analyze_files(
        {"index.html": "", "app.js": ""},
        slug="big",
        skip_contents={"index.html", "app.js"},
    )
    assert issues == []


def test_directory_check_reads_files_on_disk(tmp_path):
    root = tmp_path / "demo"
    root.mkdir()
    (root / "index.html").write_text(
        "<h1>hi</h1><script src='missing.js'></script>", encoding="utf-8"
    )
    report = site_validate.format_directory_check(str(root), "demo")
    assert "missing.js" in report
    assert "problem(s)" in report


def test_guide_is_on_demand_and_the_standing_prompt_stays_short():
    guide = site_validate.SITE_GUIDE
    assert "viewport" in guide
    assert "patches" in guide
    assert "site_test" in guide
    manifest = json.loads(Path("plugins/sites/plugin.json").read_text(encoding="utf-8"))
    prompt = manifest["prompt"]["text"]
    names = {tool["name"] for tool in manifest["tools"]}
    assert {"site_guide", "site_test", "edit_site"} <= names
    assert len(prompt) < 1200
    assert "site_guide" in prompt and "action=check" in prompt
    assert "purple-gradient" not in prompt
    assert len(guide) > len(prompt)


@pytest.fixture
def bot(tmp_path):
    site_dir = tmp_path / "public" / "bot"
    data_dir = tmp_path / "data"
    site_dir.mkdir(parents=True)
    data_dir.mkdir()
    control = {}
    return SimpleNamespace(
        config=SimpleNamespace(
            MAXWELL_SITE_DIR=str(site_dir),
            MAXWELL_PUBLIC_BASE_URL="https://maxwell.example.com",
            DATA_DIR=str(data_dir),
        ),
        _sites={},
        _load_sites=lambda quiet=True: None,
        _is_admin=lambda _uid: False,
        _control=control,
        control=control,
        tools={},
    )


def _msg(uid=42, name="tester"):
    return SimpleNamespace(author=SimpleNamespace(id=uid, display_name=name))


def run(coro):
    return asyncio.run(coro)


def test_create_site_reports_a_broken_script_and_still_publishes(bot, tmp_path):
    html = "<!DOCTYPE html><html><body><h1>Calc</h1><script>function ( {</script></body></html>"
    out = run(CreateSiteTool(bot).execute(_msg(), name="calc", title="Calc", body=html))
    assert out.startswith("Site created:")
    assert "JavaScript syntax" in out
    assert "problem(s)" in out
    assert "site_test" not in out
    page = tmp_path / "public" / "bot" / "calc" / "index.html"
    assert "function (" in page.read_text(encoding="utf-8")


def test_check_action_and_multipart_patches_preserve_other_bytes(bot, tmp_path):
    run(
        CreateSiteTool(bot).execute(
            _msg(),
            name="patchy",
            title="Patchy",
            body=PAGE.replace("<h1>hi</h1>", "<h1>one</h1><p>keep</p>"),
            files={
                "app.js": "const label = 'one';\nconst extra = 1;\n",
                "style.css": "a{}",
            },
        )
    )
    edit = EditSiteTool(bot)
    patched = run(
        edit.execute(
            _msg(),
            name="patchy",
            action="patches",
            patches=[
                {
                    "path": "index.html",
                    "find": "<h1>one</h1>",
                    "replace": "<h1>two</h1>",
                },
                {"path": "app.js", "find": "'one'", "replace": "'two'"},
            ],
        )
    )
    assert patched.startswith("Patched ")
    assert "index.html" in patched and "app.js" in patched
    root = tmp_path / "public" / "bot" / "patchy"
    assert "<h1>two</h1>" in (root / "index.html").read_text(encoding="utf-8")
    assert "<p>keep</p>" in (root / "index.html").read_text(encoding="utf-8")
    assert (root / "app.js").read_text(
        encoding="utf-8"
    ) == "const label = 'two';\nconst extra = 1;\n"
    assert (root / "style.css").read_text(encoding="utf-8") == "a{}"

    missed = run(
        edit.execute(
            _msg(),
            name="patchy",
            action="replace",
            patches=[{"path": "app.js", "find": "not-there", "replace": "x"}],
        )
    )
    assert missed.startswith("Error:")
    assert "not-there" not in (root / "app.js").read_text(encoding="utf-8")
    assert "const label = 'two';" in (root / "app.js").read_text(encoding="utf-8")

    report = run(edit.execute(_msg(uid=99), name="patchy", action="check"))
    assert report.startswith("https://maxwell.example.com/bot/patchy/")
    assert "CHECK:" in report


def test_patches_reject_escape_and_a_partial_apply(bot, tmp_path):
    run(CreateSiteTool(bot).execute(_msg(), name="safe", title="Safe", body=PAGE))
    edit = EditSiteTool(bot)
    escaped = run(
        edit.execute(
            _msg(),
            name="safe",
            action="patches",
            patches=[{"path": "../../etc/passwd", "find": "x", "replace": "y"}],
        )
    )
    assert escaped.startswith("Error:")
    assert "unsafe" in escaped or "supported" in escaped

    both = run(
        edit.execute(
            _msg(),
            name="safe",
            action="replace",
            find="<h1>hi</h1>",
            replace="<h1>no</h1>",
            patches=[
                {"path": "index.html", "find": "<h1>hi</h1>", "replace": "<h1>no</h1>"}
            ],
        )
    )
    assert both.startswith("Error:")
    assert (
        "<h1>hi</h1>"
        in (tmp_path / "public" / "bot" / "safe" / "index.html").read_text()
    )

    half = run(
        edit.execute(
            _msg(),
            name="safe",
            action="patches",
            patches=[
                {
                    "path": "index.html",
                    "find": "<h1>hi</h1>",
                    "replace": "<h1>new</h1>",
                },
                {"path": "index.html", "find": "DOES-NOT-EXIST", "replace": "x"},
            ],
        )
    )
    assert half.startswith("Error:")
    assert (
        "<h1>hi</h1>"
        in (tmp_path / "public" / "bot" / "safe" / "index.html").read_text()
    )


def test_site_guide_needs_no_slug_and_descriptions_fit():
    text = run(SiteGuideTool(SimpleNamespace()).execute(_msg()))
    assert text == site_validate.SITE_GUIDE
    assert RegisteredGuide is SiteGuideTool
    bot = SimpleNamespace(
        config=SimpleNamespace(
            MAXWELL_SITE_DIR="public/bot",
            MAXWELL_PUBLIC_BASE_URL="https://maxwell.example.com",
        )
    )
    from bot_tools import SiteTestTool

    for tool in (
        CreateSiteTool(bot),
        EditSiteTool(bot),
        SiteGuideTool(bot),
        SiteTestTool(bot),
    ):
        assert len(tool.get_description()) < 1024


def test_replace_still_patches_one_file(bot, tmp_path):
    run(CreateSiteTool(bot).execute(_msg(), name="one", title="One", body=PAGE))
    out = run(
        EditSiteTool(bot).execute(
            _msg(),
            name="one",
            action="replace",
            find="<h1>hi</h1>",
            replace="<h1>yo</h1>",
        )
    )
    assert out.startswith("Patched index.html")
    assert "CHECK:" in out
    assert (
        "<h1>yo</h1>"
        in (tmp_path / "public" / "bot" / "one" / "index.html").read_text()
    )

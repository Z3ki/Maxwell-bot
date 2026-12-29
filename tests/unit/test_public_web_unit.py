"""Keep the static command guide, links and deployment routes in sync."""

from html.parser import HTMLParser
from pathlib import Path
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from plugins.maxwell_extras.command_suite import command_definitions
from plugins.maxwell_extras.user_install_features import modern_user_install_commands
from plugins.web_dashboard.ui import command_definition as dashboard_command
from maxwell.usage.commands import HELP_COMMAND, USAGE_COMMAND

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "web"


class Page(HTMLParser):
    def __init__(self, path):
        super().__init__()
        self.nodes = []
        self.feed(path.read_text(encoding="utf-8"))
        self.close()
        ids = [node["id"] for node in self.nodes if "id" in node]
        self.ids = set(ids)
        assert len(self.ids) == len(ids), f"Duplicate id on {path}"

    def handle_starttag(self, tag, attrs):
        self.nodes.append(dict(attrs))


def test_public_pages_have_resolvable_links_and_controls():
    pages = {
        "/" + path.relative_to(WEB).as_posix().removesuffix("index.html"): Page(path)
        for path in WEB.rglob("index.html")
        if path.parent.name != "dashboard"
    }
    for route, page in pages.items():
        for node in page.nodes:
            for key in (
                "aria-controls",
                "aria-labelledby",
                "data-copy-target",
                "data-copy-status",
                "for",
            ):
                if key in node:
                    assert set(node[key].split()) <= page.ids, (route, node[key])
            for key in ("href", "src"):
                if not node.get(key):
                    continue
                target = urlsplit(urljoin(route, node[key]))
                if target.scheme or target.netloc or target.path == "/dashboard/":
                    continue
                if target.path.startswith("/assets/"):
                    assert (WEB / target.path.lstrip("/")).is_file(), target.path
                else:
                    assert target.path in pages, (route, node[key])
                    if target.fragment:
                        assert target.fragment in pages[target.path].ids, node[key]


def test_install_route_and_least_privilege_invites():
    caddy = (ROOT / "examples/Caddyfile.example").read_text(encoding="utf-8")
    paths = next(
        line.split()[2:]
        for line in caddy.splitlines()
        if line.strip().startswith("@public_pages path ")
    )
    assert {"/install", "/install/*"} <= set(paths)
    assert not {"/*", "/api/*", "/dashboard/*"}.intersection(paths)

    for relative in ("index.html", "guide/index.html", "install/index.html"):
        routes = set()
        for node in Page(WEB / relative).nodes:
            link = urlsplit(node.get("href", ""))
            if (link.netloc, link.path) != ("discord.com", "/oauth2/authorize"):
                continue
            params = parse_qs(link.query)
            assert params["client_id"][0].isdigit()
            scopes = set(params["scope"][0].split())
            if params.get("integration_type") == ["1"]:
                assert scopes == {"applications.commands"}
                routes.add("personal")
            else:
                assert scopes == {"bot", "applications.commands"}
                assert params.get("permissions") == ["0"]
                routes.add("server")
        assert routes == {"personal", "server"}, relative


def test_command_finder_lists_real_commands():
    definitions = [
        *modern_user_install_commands(),
        *command_definitions(),
        dashboard_command(),
        HELP_COMMAND,
        USAGE_COMMAND,
    ]
    available = {row["name"] for row in definitions if row.get("type", 1) == 1}
    home = (WEB / "index.html").read_text(encoding="utf-8")
    finder = home.split('id="commands">', 1)[1].split("</ul>", 1)[0]
    names = re.findall(r"<code>/([a-z_]+)</code>", finder)
    assert len(names) == len(set(names))
    assert set(names) == available

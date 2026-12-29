"""Guard static navigation and the two distinct Discord install flows offline."""

from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

ROOT = Path(__file__).resolve().parents[2] / "web"
ORIGIN = "https://maxwell.z3ki.dev"


class Page(HTMLParser):
    def __init__(self, path):
        super().__init__()
        self.ids = set()
        self.links = []
        self.targets = []
        self.canonical = ""
        self.feed((ROOT / path.strip("/") / "index.html").read_text(encoding="utf-8"))

    def handle_starttag(self, tag, attrs):
        item = dict(attrs)
        if "id" in item:
            assert item["id"] not in self.ids
            self.ids.add(item["id"])
        if item.get("rel") == "canonical":
            self.canonical = item["href"]
        if tag == "a":
            self.links.append(item["href"])
        for key in (
            "aria-controls",
            "data-copy-target",
            "data-copy-status",
            "aria-labelledby",
        ):
            if key in item:
                self.targets.extend(item[key].split())


def test_navigation_and_demo_targets():
    pages = {
        path: Page(path)
        for path in ("/", "/guide/", "/install/", "/privacy/", "/terms/", "/contact/")
    }
    for path, page in pages.items():
        assert page.canonical == ORIGIN + path
        assert set(page.targets) <= page.ids
        for href in page.links:
            link = urlsplit(urljoin(page.canonical, href))
            if (
                link.hostname == "maxwell.z3ki.dev"
                and link.fragment
                and link.path in pages
            ):
                assert link.fragment in pages[link.path].ids, href
    assert {
        "/dashboard/",
        "/guide/",
        "/contact/",
        "/terms/",
        "/privacy/",
        "/install/",
    } <= set(pages["/"].links)


def test_invites_match_onboarding():
    for route in ["/", "/install/", "/guide/"]:
        urls = {
            href
            for href in Page(route).links
            if href.startswith("https://discord.com/oauth2/authorize?")
        }
        assert len(urls) == 2
        client = {"client_id": ["1472755214623703190"]}
        queries = [parse_qs(urlsplit(u).query) for u in urls]
        assert {
            **client,
            "scope": ["bot applications.commands"],
            "permissions": ["0"],
        } in queries
        assert {
            **client,
            "integration_type": ["1"],
            "scope": ["applications.commands"],
        } in queries

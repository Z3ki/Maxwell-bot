"""Public onboarding, share preview, and safe dashboard starter defaults."""

from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image

WEB = Path(__file__).resolve().parents[2] / "web"


class Elements(HTMLParser):
    def __init__(self, relative):
        super().__init__()
        self.elements = []
        self.feed((WEB / relative).read_text(encoding="utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def matching(self, tag, **expected):
        return [
            attrs
            for element_tag, attrs in self.elements
            if element_tag == tag
            and all(attrs.get(key) == val for key, val in expected.items())
        ]


def test_social_preview_matches_canonical_and_dimensions():
    page = Elements("index.html")
    properties = {
        attrs["property"]: attrs["content"]
        for attrs in page.matching("meta")
        if "property" in attrs
    }
    canonical = urlsplit(page.matching("link", rel="canonical")[0]["href"])
    preview = urlsplit(properties["og:image"])
    assert (preview.scheme, preview.netloc) == (canonical.scheme, canonical.netloc)
    assert preview.path.startswith("/assets/")
    assert properties["og:image:alt"]
    with Image.open(WEB / preview.path.lstrip("/")) as image:
        assert image.format == "PNG"
        assert (
            image.size
            == (
                int(properties["og:image:width"]),
                int(properties["og:image:height"]),
            )
            == (1200, 630)
        )


def test_install_has_accessible_copyable_first_prompt():
    page = Elements("install/index.html")
    assert len(page.matching("code", id="first-prompt")) == 1
    assert len(page.matching("p", id="first-prompt-status", role="status")) == 1
    button = page.matching("button", **{"data-copy-target": "first-prompt"})[0]
    assert button["type"] == "button"
    assert button["data-copy-status"] == "first-prompt-status"


def test_premium_dashboard_examples_hidden_until_plan_loads():
    page = Elements("dashboard/index.html")
    examples = [
        attrs for attrs in page.matching("code") if "data-example-feature" in attrs
    ]
    assert {node["data-example-feature"] for node in examples} == {
        "storage",
        "hosting",
        "schedules",
    }
    assert all("hidden" in node for node in examples)
    assert len(page.matching("button", **{"aria-current": "page"})) == 1
    assert page.matching("button", **{"aria-current": "page"})[0]["data-view"] == (
        "overview"
    )

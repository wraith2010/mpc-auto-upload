"""The public site: builds cleanly and carries what Google's review looks for."""

from __future__ import annotations

import importlib.util
import json
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("site_build", ROOT / "site" / "build.py")
site_build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(site_build)

VALUES = {
    "org_name": "Example Church",
    "app_name": "Service Upload",
    "contact_email": "media@example.org",
    "site_url": "https://media.example.org/",
    "custom_domain": "media.example.org",
    "jurisdiction": "the State of Ohio, United States",
    "effective_date": "December 2, 2026",
}

YT_TERMS = "https://www.youtube.com/t/terms"
GOOGLE_PRIVACY = ("https://policies.google.com/privacy", "http://www.google.com/policies/privacy")
REVOKE = "https://security.google.com/settings/security/permissions"


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.hrefs.append(dict(attrs).get("href"))


def links(path: Path) -> list[str]:
    p = Links()
    p.feed(path.read_text(encoding="utf-8"))
    return p.hrefs


@pytest.fixture
def built(tmp_path):
    cfg = tmp_path / "site.json"
    cfg.write_text(json.dumps(VALUES), encoding="utf-8")
    out = tmp_path / "out"
    site_build.build(cfg, out)
    return out


def test_builds_all_pages_with_no_placeholders_left(built):
    for name in ("index.html", "privacy.html", "terms.html", "style.css"):
        assert (built / name).exists()
    for page in built.glob("*.html"):
        text = page.read_text(encoding="utf-8")
        assert "{{" not in text and "TODO" not in text, page.name
        assert "Service Upload" in text and "Example Church" in text
    assert (built / "CNAME").read_text().strip() == "media.example.org"


def test_every_page_links_privacy_terms_and_google_policies(built):
    for page in built.glob("*.html"):
        hrefs = links(page)
        assert "privacy.html" in hrefs and "terms.html" in hrefs, page.name
        assert YT_TERMS in hrefs, page.name
        assert any(g in hrefs for g in GOOGLE_PRIVACY), page.name
        assert "mailto:media@example.org" in hrefs, page.name


def test_privacy_policy_has_youtube_api_disclosures(built):
    text = (built / "privacy.html").read_text(encoding="utf-8")
    assert "YouTube API Services" in text
    assert "agree to be bound by the" in text and YT_TERMS in text
    assert GOOGLE_PRIVACY[1] in text
    assert REVOKE in text
    assert "youtube.upload" in text
    for heading in ("accesses", "stores", "shared", "Cookies", "Contact"):
        assert heading in text


def test_terms_bind_users_to_youtube_terms(built):
    text = (built / "terms.html").read_text(encoding="utf-8")
    assert "agree to be bound by the" in text and YT_TERMS in text
    assert "Ohio" in text


def test_homepage_declares_scope_and_links_policies(built):
    text = (built / "index.html").read_text(encoding="utf-8")
    assert "youtube.upload" in text
    assert 'href="privacy.html"' in text


def test_values_are_html_escaped(tmp_path):
    cfg = tmp_path / "site.json"
    cfg.write_text(json.dumps({**VALUES, "org_name": "St <Mark> & All"}), encoding="utf-8")
    site_build.build(cfg, tmp_path / "out")
    assert "St &lt;Mark&gt; &amp; All" in (tmp_path / "out" / "index.html").read_text(encoding="utf-8")


def test_verification_tag_only_when_configured(tmp_path, built):
    assert "google-site-verification" not in (built / "index.html").read_text(encoding="utf-8")
    cfg = tmp_path / "with-token.json"
    cfg.write_text(json.dumps({**VALUES, "google_site_verification": "abc_123-XYZ"}), encoding="utf-8")
    site_build.build(cfg, tmp_path / "out2")
    head = (tmp_path / "out2" / "index.html").read_text(encoding="utf-8").split("</head>")[0]
    assert '<meta name="google-site-verification" content="abc_123-XYZ">' in head


def test_refuses_to_build_with_todo_values(tmp_path):
    cfg = tmp_path / "site.json"
    cfg.write_text(json.dumps({**VALUES, "contact_email": "TODO: an address"}), encoding="utf-8")
    with pytest.raises(site_build.BuildError, match="fill in contact_email"):
        site_build.build(cfg, tmp_path / "out")


def test_committed_config_builds(tmp_path):
    """The real site.json is complete, so the Pages deploy can build it."""
    site_build.build(ROOT / "site" / "site.json", tmp_path / "out")

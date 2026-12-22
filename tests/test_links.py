"""Every link in the app opens a page, and links to a section find that section."""
import re
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from acb.demo import build
from acb.fx import FixedFx
from acb.web.app import create_app


class Page(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.links, self.ids = [], set()
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.ids.add(a.get("id"))
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("demo", [False, True])
def test_no_dead_links(tmp_path, browser, demo):
    if demo:
        build(tmp_path / "d")
    c = TestClient(create_app(tmp_path / "d", fx=FixedFx("1.35"), browser=browser), headers={"x-acb": "1"})
    pages, queue, kinds, sections = {}, ["/", "/vmware"], {}, []
    while queue:
        path = queue.pop(0)
        if path in pages:
            continue
        r = c.get(path)
        assert r.status_code == 200, path
        pages[path] = Page(r.text)
        for href in pages[path].links:
            to, _, section = href.partition("#")
            if to and (not to.startswith("/") or to.startswith("//") or re.match(r"/(export|documents/|backup)", to)):
                continue
            if section:
                sections.append((path, to or path, section))
            kind = to.split("?")[0]
            kinds[kind] = kinds.get(kind, 0) + 1
            if to and (kinds[kind] <= 3 or section):
                queue.append(to)
    assert len(pages) > (12 if demo else 6) and sections
    for source, to, section in sections:
        assert section in pages[to].ids, (source, to, section)


def test_a_wrong_address_shows_the_menu_and_a_way_back(tmp_path):
    c = TestClient(create_app(tmp_path / "d", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    for path in ("/health", "/import/gone", "/years/2024/x"):
        r = c.get(path)
        assert r.status_code == 404 and "Page not found" in r.text and "Back to dashboard" in r.text, path
        assert 'class="sidebar"' in r.text
    r = c.get("/api/nothing")
    assert r.status_code == 404 and r.json() == {"error": "Not Found"}


def test_all_clear_tile_is_not_a_link(tmp_path):
    c = TestClient(create_app(tmp_path / "d", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    c.post("/api/txns", json={"row": {"date": "2024-01-10", "kind": "BUY", "symbol": "ACME", "qty": "1", "price": "1"}})
    html = c.get("/").text
    assert ('href="#health"' in html) == ('id="health"' in html)

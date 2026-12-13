"""Security protections of the server edition, each tested by simulating the attack it blocks."""
import base64
import json

from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.web.app import create_app
from acb.web.security import host_allowed

ROW = {"date": "2026-01-05", "kind": "BUY", "symbol": "XYZ", "qty": "1", "price": "10", "currency": "CAD"}


def make(tmp_path, **kw):
    return TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35"), **kw))


# 1. Cross-site request forgery --------------------------------------------------------------------
def test_change_without_page_header_is_refused(tmp_path):
    c = make(tmp_path)
    # what a hostile web page can send without permission: a "simple" text/plain POST
    r = c.post("/api/txns", content=json.dumps({"row": ROW}), headers={"content-type": "text/plain"})
    assert r.status_code == 403
    r = c.post("/api/restore", content=b"PK...")
    assert r.status_code == 403
    assert c.post("/api/txns", json={"row": ROW}, headers={"x-acb": "1"}).status_code == 200


def test_change_from_another_origin_is_refused(tmp_path):
    c = make(tmp_path)
    r = c.post("/api/txns", json={"row": ROW}, headers={"x-acb": "1", "origin": "https://evil.example"})
    assert r.status_code == 403
    r = c.post("/api/txns", json={"row": ROW}, headers={"x-acb": "1", "origin": "http://testserver"})
    assert r.status_code == 200


def test_reading_pages_needs_no_header(tmp_path):
    assert make(tmp_path).get("/").status_code == 200


# 2. DNS rebinding ---------------------------------------------------------------------------------
def test_unknown_host_names_are_refused(tmp_path):
    c = make(tmp_path)
    assert c.get("/", headers={"host": "attacker.example"}).status_code == 400
    for ok in ("localhost:8765", "127.0.0.1:8765", "192.168.1.20:8765", "[::1]:8765", "nas.local:8765"):
        assert c.get("/", headers={"host": ok}).status_code == 200, ok


def test_extra_host_names_can_be_allowed(tmp_path, monkeypatch):
    monkeypatch.setenv("ACB_ALLOWED_HOSTS", "nas.tail1234.ts.net")
    c = make(tmp_path)
    assert c.get("/", headers={"host": "nas.tail1234.ts.net"}).status_code == 200
    assert not host_allowed("evil.example", set())


# 3. Safe responses --------------------------------------------------------------------------------
def test_protective_headers(tmp_path):
    h = make(tmp_path).get("/").headers
    assert h["x-frame-options"] == "DENY" and h["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in h["content-security-policy"] and h["cache-control"] == "no-store"


def test_uploaded_html_is_downloaded_never_rendered(tmp_path):
    c = make(tmp_path, )
    payload = b"<html><script>fetch('/api/txns')</script></html>"
    r = c.post("/api/upload", content=payload, headers={"x-acb": "1", "x-filename": "statement.html"})
    doc = json.loads((tmp_path / "data" / "staging" / f"{r.json()['id']}.json").read_text())["doc"]
    r = c.get(f"/documents/{doc}")
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["content-type"] == "application/octet-stream"


def test_plain_text_documents_are_shown_but_sandboxed(tmp_path):
    c = make(tmp_path)
    r = c.post("/api/upload", content=b"Date,Action\n", headers={"x-acb": "1", "x-filename": "export.csv"})
    doc = json.loads((tmp_path / "data" / "staging" / f"{r.json()['id']}.json").read_text())["doc"]
    r = c.get(f"/documents/{doc}")
    assert r.headers["content-disposition"].startswith("inline")
    assert "sandbox" in r.headers["content-security-policy"]


# 4. Password guessing -----------------------------------------------------------------------------
def test_wrong_passwords_are_rate_limited(tmp_path):
    c = make(tmp_path, password="a-long-pass-phrase")
    auth = lambda p: {"authorization": "Basic " + base64.b64encode(f"me:{p}".encode()).decode()}
    assert c.get("/").status_code == 401                     # no password yet: not counted as a guess
    for _ in range(5):
        assert c.get("/", headers=auth("guess")).status_code == 401
    r = c.get("/", headers=auth("a-long-pass-phrase"))      # even the right password waits out the lockout
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0


def test_right_password_resets_the_counter(tmp_path):
    c = make(tmp_path, password="a-long-pass-phrase")
    auth = lambda p: {"authorization": "Basic " + base64.b64encode(f"me:{p}".encode()).decode()}
    for _ in range(4):
        c.get("/", headers=auth("guess"))
    assert c.get("/", headers=auth("a-long-pass-phrase")).status_code == 200
    for _ in range(4):
        assert c.get("/", headers=auth("guess")).status_code == 401   # counter started again

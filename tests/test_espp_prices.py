"""An ESPP purchase has two prices: the one paid and the market value (the cost). A missing market value is never guessed."""
import json
import re
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.importers import pdf_text
from acb.models import Kind
from acb.web.app import create_app
from acb.web.store import Store
from test_fidelity import LINES

SUMMARY = "Fidelity\nCustom transaction summary\nStock sales\n" + LINES          # 25 ESPP shares, US$100 paid


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_text, "extract_text", lambda p: p.read_text())
    c = TestClient(create_app(tmp_path / "d", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    c.store = Store(tmp_path / "d")
    return c


def add(web, price):
    """Uploads the summary and adds its rows, with this in the ESPP row's Price box."""
    rec = web.post("/api/upload", content=SUMMARY.encode(), headers={"x-filename": "s.pdf"}).json()
    page = web.get(f"/import/{rec['id']}").text
    rows = json.loads(re.search(r'id="rows-json">(.*?)</script>', page, re.S).group(1))["rows"]
    send = [{**r["row"], "_status": r["status"], **({"price": price} if r["row"]["kind"] == "ESPP" else {})} for r in rows]
    assert web.post(f"/api/import/{rec['id']}/accept", json={"rows": send}).json()["added"] == len(rows)
    return page, next(r for r in rows if r["row"]["kind"] == "ESPP"), next(t for t in web.store.txns() if t.kind == Kind.ESPP)


MISSING = "ESPP purchase(s) without their market value"


def test_left_empty_the_price_paid_is_used_for_now_and_said_so(web):
    page, row, t = add(web, "")
    assert row["espp"]["known"] is False and "year-end report of 2024" in row["espp"]["fix"] and not row.get("odd")
    assert "import the Fidelity year-end report" not in page.split('id="rows-json"')[0]             # said once, under the row
    assert t.price == t.paid == 100 and t.fmv is None
    assert MISSING in web.get("/").text
    for view in ("/transactions", "/transactions?view=rows"):
        text = web.get(view).text
        assert "market value missing: the price paid is used for now" in text and "at market value" not in text


def test_the_market_value_typed_in_the_review_is_enough(web):
    _, _, t = add(web, "160")
    assert (t.price, t.paid, t.fmv) == (160, 100, 160)
    assert MISSING not in web.get("/").text and "no market value" not in web.get("/start").text
    for view in ("/transactions", "/transactions?view=rows"):
        assert "paid US$100.00 · market value US$160.00 (38% discount)" in web.get(view).text


def test_typed_later_on_the_transaction(web):
    _, _, t = add(web, "")
    row = {"date": "2024-09-13", "kind": "ESPP", "symbol": "AVGO", "qty": str(t.qty), "price": "160", "amount": str(t.amount), "currency": "USD",
           "account": t.account, "note": t.note}
    assert web.put(f"/api/txns/{t.source}", json={"row": row, "reason": "confirmation"}).status_code == 200
    assert MISSING not in web.get("/").text


def test_a_price_missing_altogether_is_an_error_too(web):
    web.store.add({"date": "2025-03-14", "kind": "ESPP", "symbol": "AAA", "qty": "10", "currency": "USD"})
    assert MISSING in web.get("/").text and "count as costing $0" in web.get("/").text
    assert D(0) == web.store.txns()[0].price

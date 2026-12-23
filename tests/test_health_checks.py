"""Dashboard checks that no other test covers: each one appears when it should, and not otherwise (made-up data only)."""
from datetime import date

import pytest

from acb.fx import FixedFx
from acb.models import Kind as K
from acb.web import services
from acb.web.store import Store
from tests.test_transaction_numbers import sale, stage, take

FX = FixedFx("1.35")


@pytest.fixture
def st(tmp_path):
    return Store(tmp_path / "d")


def add(st, day, kind, qty="0", price="0", source=None, **k):
    st.add({"date": day, "kind": kind, "symbol": "ACME", "qty": str(qty), "price": str(price), "currency": "USD",
            "source": source or f"t:{day}:{kind}:{qty}", **k})


def found(st, words, fx=FX):
    """The dashboard's notices whose title holds these words: [(level, title, detail)]."""
    return [(i["level"], i["title"], i["detail"]) for i in services.health(st, services.snapshot(st, fx)) if words in i["title"]]


def vest(st, day="2025-03-14", qty="60"):
    add(st, day, "VEST", qty, 100, f"schwab-eac:{day}")


def deposit(st, day="2025-03-17", qty="60"):
    add(st, day, "TRANSFER", qty, 0, f"schwab-brk:{day}", note="Journaled Shares from Equity Award Center")


def test_schwab_equity_awards_file_missing(st):
    deposit(st)
    assert found(st, "Schwab Equity Awards file missing")[0][0] == "warn"
    vest(st)
    assert not found(st, "file missing")


def test_schwab_individual_file_missing(st):
    vest(st)
    assert found(st, "Schwab Individual account file missing")[0][0] == "warn"
    deposit(st)
    assert not found(st, "file missing")


@pytest.mark.parametrize("arrived, wrong", [("60", False), ("50", True)])
def test_schwab_vest_and_what_arrived(st, arrived, wrong):
    vest(st)
    deposit(st, qty=arrived)
    deposit(st, "2025-06-16", "10")                      # the file goes on after the vest
    vest(st, "2025-06-13", "10")
    add(st, "2025-07-15", "DIVIDEND", source="schwab-brk:div", amount="5")
    got = found(st, "match what arrived")
    assert bool(got) == wrong and (not wrong or "60 shares received, 50 deposited" in got[0][2]), got


def test_espp_purchase_without_its_market_value(st):
    add(st, "2024-09-13", "ESPP", 20, 150, amount="2000")              # 100 paid, worth 150
    assert not found(st, "without their market value")
    add(st, "2025-03-14", "ESPP", 20, 100, amount="2000")              # valued at the price paid
    (one,) = found(st, "without their market value")
    assert one[0] == "error" and one[1].startswith("1 ESPP") and "2025-03-14" in one[2] and "reports the discount twice" in one[2]


def test_rows_before_the_opening_balance(st):
    add(st, "2024-01-02", "BUY", 10, 50)
    assert not found(st, "on or before the opening balance")
    add(st, "2024-06-30", "OPENING", 100, 0, amount="5000")
    (one,) = found(st, "on or before the opening balance")
    assert one[0] == "error" and one[1].startswith("ACME: 1 transaction(s)")


def test_sell_to_cover_without_its_sale(st):
    add(st, "2025-03-14", "VEST", 100, 100, sell_to_cover_qty="40", lot="A1@2025-03-14", note="RSU award A1; 40 sold to cover at $99.50")
    assert found(st, "sell-to-cover vest(s) without a matching")[0][0] == "warn"
    add(st, "2025-03-17", "SELL", 40, "99.50", account="Schwab Individual")
    assert not found(st, "sell-to-cover vest(s) without a matching")


def test_estimated_exchange_rate(st):
    class Waiting(FixedFx):
        def is_provisional(self, currency, d):
            return d >= date(2025, 3, 14)

        def rate_date(self, currency, d):
            return date(2025, 3, 13)

    add(st, "2025-03-13", "BUY", 10, 100)
    assert not found(st, "estimated exchange rate", Waiting("1.35"))
    add(st, "2025-03-14", "BUY", 5, 100)
    assert found(st, "estimated exchange rate", Waiting("1.35"))[0][:2] == ("warn", "1 transaction(s) use an estimated exchange rate")


def test_espp_purchase_rebuilt_from_sales_next_to_the_whole_one(st):
    from acb.importers import fidelity
    add(st, "2024-09-13", "ESPP", 25, 160, "fidelity:espp-rebuilt", note=f"{fidelity.REBUILT} (25 shares sold)")
    assert not found(st, "counted twice")
    add(st, "2024-09-13", "ESPP", 56, 160, "fidelity:ye:espp:1", note=f"{fidelity.YEAR_END}: 56 sh bought, market value US$160/sh")
    assert found(st, "counted twice or left out") and services.fix_duplicates(st) == 1
    assert [t.qty for t in st.txns()] == [56] and not found(st, "counted twice")


def test_a_trade_from_an_earlier_version_keeps_its_number(st, monkeypatch):
    """Rows imported before the app kept transaction numbers: the number is read again from the file itself."""
    add(st, "2022-01-03", "BUY", 1000, 50)
    take(st, stage(st, monkeypatch, sale("1A1AAA"), "a.pdf"))
    txns = st.txns()
    from acb import dedupe
    for t in txns:
        t.note = t.note.split(f" | {dedupe.NUMBER_NOTE}")[0].split(dedupe.NUMBER_NOTE)[0]
    st._save(txns)
    assert not any(dedupe.number_of(t) for t in st.txns())
    assert ["1A1AAA" in dedupe.number_of(t) for t in st.with_numbers(st.txns()) if t.kind == K.SELL] == [True]
    rec = stage(st, monkeypatch, sale("1A1BBB"), "b.pdf")
    assert [r["status"] for r in rec["rows"]] == ["new"]
    take(st, rec)
    assert sum(t.qty for t in st.txns() if t.kind == K.SELL) == 60


def test_the_break_even_price_is_explained(st):
    """C$135 a share at 1.35 is US$100: the title says what it is (no mouse on a tablet), hovering says how it's estimated."""
    from fastapi.testclient import TestClient
    from acb.web.app import create_app
    add(st, "2024-01-02", "BUY", 10, 100)
    page = " ".join(TestClient(create_app(st.root, FX)).get("/").text.split())
    text = "Estimate of your current break-even price: selling above it is a capital gain, below it a capital loss, before fees."
    assert "Break-even<br>(≈ US$)</th>" in page and page.count(text) == 2 and "(1.3500), so it moves a little every day." in page
    assert ">US$100.00</span>" in page

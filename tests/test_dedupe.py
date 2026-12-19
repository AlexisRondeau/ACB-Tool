"""The same real-world event reported by two files (made-up data only)."""
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from acb.models import Kind

from tests.test_fidelity import LINES, _rsu_conf, _sale_conf, _stage

EAC = Path(__file__).parent / "fixtures" / "EquityAwardsCenter_Transactions_20260101000000.csv"


def _vests(st, sym="ACME"):
    return sorted((t.date, t.qty, t.sell_to_cover_qty, t.source.split(":")[0]) for t in st.txns()
                  if t.kind == Kind.VEST and t.symbol == sym)


def _accept(st, rec):
    if rec["status"] == "staged":
        st.accept(rec["id"], [r["row"] for r in rec["rows"] if r["include"]])


def test_schwab_copy_of_vests_from_another_broker_is_skipped(tmp_path):
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    for day in ("2025-06-13", "2025-09-16"):          # the vests where they happened: 4 shares received each time
        st.add({"date": day, "kind": "VEST", "symbol": "ACME", "qty": "4", "price": "100", "currency": "USD",
                "account": "Fidelity Stock Plan", "source": f"fidelity:rsu:{day}"})
    rec = st.stage(EAC.name, EAC.read_bytes(), "")
    copies = [r for r in rec["rows"] if r["row"]["kind"] == "VEST"]
    assert len(copies) == 2 and not any(r["include"] for r in copies)
    assert all("History copied by Schwab" in r["why"] for r in copies), copies
    _accept(st, rec)
    assert [v[1] for v in _vests(st)] == [D(4), D(4)]
    assert all(v[3] == "fidelity" for v in _vests(st))


def test_vest_from_the_broker_where_it_happened_replaces_schwabs_copy(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    st.add({"date": "2024-06-17", "kind": "VEST", "symbol": "ACME", "qty": "200", "sell_to_cover_qty": "80",
            "price": "50", "currency": "USD", "account": "Schwab Equity Awards", "source": "schwab-eac:copy1",
            "note": "80 sold to cover at 50"})
    rec = _stage(st, monkeypatch, _rsu_conf(), "rsu.pdf")
    assert any("Schwab's copy" in w for w in rec["warnings"]), rec["warnings"]
    vests = _vests(st)
    assert len(vests) == 1 and vests[0][3] == "fidelity", vests
    assert any(d["source"] == "schwab-eac:copy1" for d in st.deleted())


def test_sale_confirmations_from_separate_uploads_complete_one_summary_sale(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    _stage(st, monkeypatch, LINES, "summary.pdf")                 # one summary row: 50 shares on Aug 13, 2024
    rec = _stage(st, monkeypatch, _sale_conf("1", "150.0000", "0.01"), "c1.pdf")
    assert any("holds several orders" in w for w in rec["warnings"])
    _stage(st, monkeypatch, _sale_conf("49", "150.0000", "0.04"), "c2.pdf")
    sells = [t for t in st.txns() if t.kind == Kind.SELL and t.date == date(2024, 8, 13)]
    assert sum(t.qty for t in sells) == 50, [(t.source, t.qty) for t in sells]
    from acb.web.services import duplicates
    assert duplicates(st.txns()) == []


def test_partial_confirmation_leaves_the_rest_in_the_summary_row_at_the_right_price(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    _stage(st, monkeypatch, LINES, "summary.pdf")
    (s,) = [t for t in st.txns() if t.kind == Kind.SELL and t.date == date(2024, 8, 13)]
    total = s.qty * s.price
    _stage(st, monkeypatch, _sale_conf("30", "150.2000", "0.10"), "c.pdf")
    sells = sorted((t for t in st.txns() if t.kind == Kind.SELL and t.date == date(2024, 8, 13)), key=lambda t: t.qty)
    assert [t.qty for t in sells] == [D(20), D(30)]
    assert abs(sum(t.qty * t.price for t in sells) - total) < D("0.01")   # same proceeds as the summary


def test_summary_after_partial_confirmation_keeps_only_the_rest(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    _stage(st, monkeypatch, _sale_conf("30", "150.2000", "0.10"), "c.pdf")
    rec = _stage(st, monkeypatch, LINES, "summary.pdf")
    assert any("already in from trade confirmations" in w for w in rec["warnings"]), rec["warnings"]
    sells = sorted(t.qty for t in st.txns() if t.kind == Kind.SELL and t.date == date(2024, 8, 13))
    assert sells == [D(20), D(30)]


def test_dashboard_lists_duplicates_and_one_click_fixes_them(tmp_path):
    from acb.web.services import duplicates, fix_duplicates
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    add = lambda **r: st.add({"symbol": "ACME", "currency": "USD", "price": "100", **r})
    add(date="2025-03-14", kind="VEST", qty="32", account="Fidelity Stock Plan", source="fidelity:ye:rsu:1")
    add(date="2025-03-17", kind="VEST", qty="50", sell_to_cover_qty="18", account="Schwab Equity Awards",
        source="schwab-eac:1")
    add(date="2025-01-30", kind="SELL", qty="60", note="Fidelity sale: 2 lot(s), proceeds US$6000",
        account="Fidelity Stock Plan", source="fidelity:k:1")
    add(date="2025-01-30", kind="SELL", qty="30", price="110", account="Fidelity Stock Plan", source="fidelity:sale:a")
    add(date="2025-07-08", kind="SELL", qty="2", note="Fidelity sale: 1 lot(s), proceeds US$200",
        account="Fidelity Stock Plan", source="fidelity:k:2")
    add(date="2025-07-08", kind="SELL", qty="2", account="Fidelity Stock Plan", source="fidelity:sale:b")
    assert len(duplicates(st.txns())) == 3
    assert fix_duplicates(st) == 3
    txns = {t.source: t for t in st.txns()}
    assert "schwab-eac:1" not in txns and "fidelity:k:2" not in txns
    s = txns["fidelity:k:1"]
    assert s.qty == 30 and s.price == D("90")                    # 6000 - 30 x 110 = 2700 for the other 30
    assert duplicates(st.txns()) == [] and fix_duplicates(st) == 0


def test_dashboard_notice_and_fix_button(tmp_path):
    from fastapi.testclient import TestClient
    from acb.fx import FixedFx
    from acb.web.app import create_app
    from acb.web.store import Store
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    st = Store(tmp_path / "data")
    st.add({"date": "2025-03-14", "kind": "VEST", "symbol": "ACME", "qty": "32", "price": "100", "currency": "USD",
            "account": "Fidelity Stock Plan", "source": "fidelity:ye:rsu:1"})
    st.add({"date": "2025-03-17", "kind": "VEST", "symbol": "ACME", "qty": "50", "sell_to_cover_qty": "18",
            "price": "100", "currency": "USD", "account": "Schwab Equity Awards", "source": "schwab-eac:1"})
    page = c.get("/").text
    assert "counted twice" in page and "/api/fix-duplicates" in page
    assert c.post("/api/fix-duplicates", json={}).json() == {"ok": True, "fixed": 1}
    assert "counted twice" not in c.get("/").text


BRK = Path(__file__).parent / "fixtures" / "Individual_XXX999_Transactions_20260101-000000.csv"


def _schwab_store(tmp_path, files):
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    for f in files:
        _accept(st, st.stage(f.name, f.read_bytes(), ""))
    return st


def test_deposits_fold_into_the_vest_and_have_no_exchange_rate(tmp_path):
    from fastapi.testclient import TestClient
    from acb.fx import FixedFx
    from acb.web.app import create_app
    _schwab_store(tmp_path, [EAC, BRK])
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    rows = c.get("/transactions?view=rows").text
    assert "Shares deposited from Equity Award Center" not in rows and "→ 10 deposited to" in rows
    assert "Shares deposited from Equity Award Center" in c.get("/transactions?view=rows&kind=TRANSFER").text
    evs = c.get("/transactions").text
    assert "10 deposited to" in evs
    from acb.web import services
    from acb.fx import FixedFx as F
    snap = services.snapshot(__import__("acb.web.store", fromlist=["Store"]).Store(tmp_path / "data"), F("1.35"))
    dep = next(t for t in snap.txns if t.kind == Kind.TRANSFER)
    assert services.rate_info(dep, F("1.35"), snap) is None


def test_schwab_checks_missing_file_and_vest_without_deposit(tmp_path):
    from acb.web.services import schwab_checks
    st = _schwab_store(tmp_path / "a", [BRK])
    assert [c[1] for c in schwab_checks(st.txns())] == ["Schwab Equity Awards file missing"]
    st = _schwab_store(tmp_path / "b", [EAC])
    assert [c[1] for c in schwab_checks(st.txns())] == ["Schwab Individual account file missing"]
    st = _schwab_store(tmp_path / "c", [EAC, BRK])
    (check,) = schwab_checks(st.txns())        # June: 10 deposited for a sell-to-cover vest (ok); Sept: nothing
    assert check[1].startswith("1 Schwab vest(s)") and "Sep 15, 2025: 4 shares received, nothing deposited" in check[2]


def _summary60(st):
    return st.add({"date": "2024-08-13", "kind": "SELL", "symbol": "AVGO", "qty": "60", "price": "220.768667",
                   "currency": "USD", "account": "Fidelity Stock Plan", "source": "fidelity:k:60",
                   "note": "Fidelity sale: 4 lot(s), proceeds US$13,246.12"})


def test_confirmation_for_half_of_a_summary_sale_is_kept(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    _summary60(st)
    rec = _stage(st, monkeypatch, _sale_conf("30", "220.0000", "0.19"), "c.pdf")
    assert [r["status"] for r in rec["rows"]] == ["new"], rec["rows"]
    sells = sorted(t.qty for t in st.txns() if t.kind == Kind.SELL)
    assert sells == [D(30), D(30)]


def test_lost_confirmation_is_found_and_repaired(tmp_path, monkeypatch):
    from acb.web.services import duplicates, fix_duplicates
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    st.add({"date": "2024-08-13", "kind": "SELL", "symbol": "AVGO", "qty": "30", "price": "221.537333",
            "currency": "USD", "account": "Fidelity Stock Plan", "source": "fidelity:k:60",
            "note": "Fidelity sale: 4 lot(s), proceeds US$13,246.12 | 30 shares of this day are in trade "
                    "confirmations, 30 left in this row"})            # what an earlier version left behind
    (line,) = duplicates(st.txns())
    assert "30 sold shares are counted nowhere" in line
    assert fix_duplicates(st) == 1
    (s,) = st.txns()
    assert s.qty == 60 and abs(s.qty * s.price - D("13246.12")) < D("0.01") and "left in this row" not in s.note
    _stage(st, monkeypatch, _sale_conf("30", "220.0000", "0.19"), "c.pdf")    # the confirmation, imported again
    assert sorted(t.qty for t in st.txns()) == [D(30), D(30)] and duplicates(st.txns()) == []

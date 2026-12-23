"""The same made-up events reported by overlapping files, imported in random orders: some files wait for review, some are
uploaded twice, some are reviewed first and some not. The totals must always be right, and a file that waits or is
discarded must not change them. ORDERS=2000 pytest tests/test_any_order.py tries more of them."""
import itertools
import os
import random
from collections import Counter
from decimal import Decimal as D
from pathlib import Path

import pytest

from acb import dedupe
from acb.dedupe import received
from acb.fx import FixedFx
from acb.importers import fidelity
from acb.models import Kind as K
from acb.web import services
from acb.web import store as store_mod
from acb.web.store import Store
from tests import test_etrade as TE
from tests.test_audit import eac
from tests.test_fidelity import LINES, _espp_conf, _rsu_conf, _sale_conf, _year_end

FX = FixedFx("1.35")
ORDERS = int(os.environ.get("ORDERS", "60"))
BOUGHT = {"date": "2022-01-03", "kind": "BUY", "symbol": "AVGO", "qty": "1000", "price": "50", "currency": "USD", "source": "seed:1"}
VESTS = (("G1", "100", "54", "46"), ("G2", "100", "54", "46"), ("G3", "80", "43", "37"))         # award, vested, for tax, kept


def _lapse(award, vested, tax, kept):
    return [{"Date": "03/17/2025", "Action": "Lapse", "Symbol": "AVGO", "Description": "Restricted Stock Lapse", "Quantity": vested},
            {"AwardDate": "01/01/2024", "AwardId": award.replace("G", "A"), "FairMarketValuePrice": "$150.00", "SalePrice": "",
             "SharesSoldWithheldForTaxes": tax, "NetSharesDeposited": kept, "Taxes": "$1.00"}]


REPORT = "\n".join(
    ["2025 YEAR-END INVESTMENT REPORT", "January 1, 2025 - December 31, 2025", "TEST PARTICIPANT", "Online www.netbenefits.com",
     "Stock Plan Services", "BROADCOM INC COM (AVGO)", "Stock Plans", "Restricted Stock Units - BROADCOM INC RSU",
     "Grant Transaction Details a Transaction Date Grant Date Grant ID"]
    + [f"03/14/2025 12/15/2023 {g} RSU Vesting {q}.00 $150.00 0.00 0.00" for g, q, _, _ in VESTS]
    + [f"03/17/2025 12/15/2023 {g} RSU Distribution {q}.00 150.00 {n}.00 {t}.00" for g, q, t, n in VESTS])


def _vest(award, number):
    return _rsu_conf("100", "54", "AVGO", "MAR/15/2025", "$150.00000", award) + f"REF # 25074-{number}\nPARTICIPANT NO.\n"


def _sale(qty, number):
    return _sale_conf(qty, "150.0000", "0.10") + f"REF # 24226-{number}\n"


FIDELITY = {"conf1.pdf": _vest("G1", "5A5AAA"), "conf2.pdf": _vest("G2", "5A5BBB"),
            "both.pdf": _vest("G1", "5A5AAA") + _vest("G2", "5A5BBB"), "report.pdf": REPORT,
            "schwab": eac([r for v in VESTS for r in _lapse(*v)]),
            "summary.pdf": LINES, "sale30.pdf": _sale("30", "1A1AAA"), "sale20.pdf": _sale("20", "1A1BBB")}
ESPP = {"summary.pdf": LINES, "report24.pdf": _year_end(), "sale30.pdf": _sale("30", "1A1AAA"), "sale20.pdf": _sale("20", "1A1BBB"),
        "espp.pdf": _espp_conf("56", "100.0000", "8,960.00", "5,600.00", "3,360.00", "SEP/13/2024", "AVGO")}
PART2 = TE._conf_ms("12/11/2023", "12/13/2023", "2", "1,000.10", "9.95", "0.03")
PART1 = TE._conf_ms("12/11/2023", "12/13/2023", "1", "1,000.10", "0.00", "0.01")
ETRADE = {"gains": None, "trades.pdf": PART2 + PART1, "part2.pdf": PART2, "part1.pdf": PART1, "benefits": None, "release.pdf": TE.RELEASE}


class Case:
    def __init__(self, tmp_path, monkeypatch, files):
        self.files, self.dir, self.n = dict(files), tmp_path, 0
        if "gains" in files:
            self.files |= {"gains": ("G&L_Expanded2023.xlsx", TE._gl(tmp_path).read_bytes()),
                           "benefits": ("BenefitHistory.xlsx", TE._benefit(tmp_path).read_bytes())}
        monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda p: self.files[Path(p).read_bytes().split(b" ", 1)[1].decode()])

    def store(self):
        self.n += 1
        st = Store(self.dir / f"s{self.n}")
        st.add(dict(BOUGHT))
        return st

    def up(self, st, name):
        f = self.files[name]
        return st.stage(*f, "") if isinstance(f, tuple) else st.stage(name, b"%PDF-1.4 " + name.encode(), "")

    @staticmethod
    def accept(st, rid, look=True):
        """Look: as the pages do, which first finish the files with nothing left to decide."""
        if look and st.may_settle():
            st.settle_waiting()
        rec = st.reclassify(rid) if look else st.staged(rid)
        if rec["status"] == "staged":
            st.accept(rid, [{**r["row"], "_status": r["status"]} for r in rec["rows"] if r["include"]])

    def random_order(self, st, rnd, use):
        todo = use + [f for f in use if rnd.random() < .2]
        rnd.shuffle(todo)
        waiting, steps = [], []
        while todo or waiting:
            x = rnd.random()
            if x < .1:
                st.settle_waiting()
                steps.append("open Import")
            elif todo and (x < .6 or not waiting):
                f, before = todo.pop(), amounts(st)
                rec = self.up(st, f)
                steps.append(f"upload {f}")
                if rec["status"] == "staged":
                    waiting.append((f, rec["id"]))
                assert amounts(st)[0] == before[0], steps               # shares sold: the same until it's accepted
            else:
                f, rid = waiting.pop(rnd.randrange(len(waiting)))
                look = rnd.random() < .7
                self.accept(st, rid, look)
                steps.append(f"{'review and ' if look else ''}accept {f}")
        return steps


def amounts(st):
    t = st.txns()
    return (sum(x.qty for x in t if x.kind == K.SELL), sum(received(x) for x in t if x.kind == K.VEST), sum(x.qty for x in t if x.kind == K.ESPP))


def problems(st):
    return [i["title"] for i in services.health(st, services.snapshot(st, FX)) if i["level"] == "error"]


def sold(st, year):
    return [t for t in st.txns() if t.kind == K.SELL and t.symbol == "AVGO" and t.date.year == year]


def pick(rnd, files, *needed):
    """Most of the files, always with one of each of `needed` (sets of files that hold a whole event)."""
    use = [f for f in files if rnd.random() < .8]
    return use + [f for sets in needed if not any(s <= set(use) for s in sets) for f in sorted(sets[0]) if f not in use]


@pytest.mark.parametrize("part", range(3))
def test_fidelity_and_schwab(tmp_path, monkeypatch, part):
    c = Case(tmp_path, monkeypatch, FIDELITY)
    for n in range(part, ORDERS, 3):
        rnd, st = random.Random(n), c.store()
        use = pick(rnd, FIDELITY, [{"report.pdf"}, {"schwab"}], [{"summary.pdf"}, {"sale30.pdf", "sale20.pdf"}])
        steps = n, c.random_order(st, rnd, use)
        # a vest that only Schwab's copy has isn't counted, but it's always shown as missing
        found = st.fidelity_vests(st.txns())
        assert sum(received(t) for t in st.txns() if t.kind == K.VEST) + sum(map(received, found["missing"])) == 129, steps
        assert not found["differ"] and any("missing" in p for p in problems(st)) == bool(found["missing"]), steps
        if "report.pdf" in use:                                 # Fidelity's report has them all
            assert not found["missing"], steps
        assert sum(t.qty for t in sold(st, 2024)) == 50, steps
        assert abs(sum(t.qty * t.price for t in sold(st, 2024)) - 7500) < D("0.01"), steps
        if {"conf1.pdf", "conf2.pdf"} <= set(use) or "both.pdf" in use:
            assert sum(t.source.startswith("fidelity:rsu:") for t in st.txns()) == 2, steps
        assert [p for p in problems(st) if "market value" not in p and "missing" not in p] == [], steps


@pytest.mark.parametrize("part", range(2))
def test_fidelity_espp(tmp_path, monkeypatch, part):
    c = Case(tmp_path, monkeypatch, ESPP)
    for n in range(part, ORDERS, 2):
        rnd, st = random.Random(n), c.store()
        use = pick(rnd, ESPP, [{"report24.pdf"}, {"espp.pdf"}], [{"summary.pdf"}])
        steps = n, c.random_order(st, rnd, use)
        rows = [t for t in st.txns() if t.kind == K.ESPP and str(t.date) == "2024-09-13"]
        assert sum(t.qty for t in rows) == 56 and {t.price for t in rows} == {D(160)}, steps
        assert sum(t.qty for t in sold(st, 2024)) == 50 and problems(st) == [], steps


@pytest.mark.parametrize("part", range(2))
def test_etrade(tmp_path, monkeypatch, part):
    c = Case(tmp_path, monkeypatch, ETRADE)
    for n in range(part, ORDERS, 2):
        rnd, st = random.Random(n), c.store()
        use = pick(rnd, ETRADE, [{"gains"}, {"trades.pdf"}, {"part1.pdf", "part2.pdf"}], [{"release.pdf"}])
        steps = n, c.random_order(st, rnd, use)
        rows = [t for t in sold(st, 2023) if str(t.date) == "2023-12-11"]
        assert sum(t.qty for t in rows) == 30, steps
        if "trades.pdf" in use or {"part1.pdf", "part2.pdf"} <= set(use):
            assert sum(t.fees for t in rows) == D("9.99"), steps
        assert [t.price for t in st.txns() if t.kind == K.VEST] == [D("150.25")], steps
        assert [p for p in problems(st) if "twice" in p] == [], steps


@pytest.mark.parametrize("part", range(3))
def test_etrade_fidelity_and_schwab_together(tmp_path, monkeypatch, part):
    """Oldest broker first, newest first or shuffled: the same shares, cost and dates."""
    c = Case(tmp_path, monkeypatch, ESPP | FIDELITY | ETRADE)
    brokers = {"E": ["benefits", "release.pdf", "gains", "trades.pdf"], "S": ["schwab"],
               "F": ["summary.pdf", "report24.pdf", "report.pdf", "espp.pdf", "conf1.pdf", "conf2.pdf", "sale30.pdf", "sale20.pdf"]}
    by_broker = [[f for b in p for f in brokers[b]] for p in itertools.permutations("EFS")]
    seen = {}
    for n in range(part, ORDERS, 3):
        rnd, st = random.Random(n), c.store()
        use = by_broker[n] if n < len(by_broker) else rnd.sample(by_broker[0], len(by_broker[0]))
        if n % 2:
            for f in use:
                c.accept(st, c.up(st, f)["id"])
        else:
            for rid in [c.up(st, f)["id"] for f in use]:
                c.accept(st, rid)
        rows = Counter()                                        # (a purchase or sale can be in one row or two)
        for t in st.txns():
            rows[t.kind.name, t.symbol, t.date, round(t.price, 2)] += t.qty
        res = services.snapshot(st, FX).results
        seen[repr((sorted(rows.items(), key=str), [(s, r.shares.normalize(), round(r.acb, 2)) for s, r in sorted(res.items())]))] = use
    assert len(seen) == 1, list(seen.values())


def test_a_missing_market_value_is_the_same_whichever_file_came_first(tmp_path, monkeypatch):
    lapse = _lapse("G1", "100", "54", "46")
    lapse[0]["Date"] = "09/16/2024"                             # a vest 3 days after the purchase
    c = Case(tmp_path, monkeypatch, {"summary.pdf": LINES, "schwab": eac(lapse)})
    acb = set()
    for order in (("summary.pdf", "schwab"), ("schwab", "summary.pdf")):
        st = c.store()
        for f in order:
            c.accept(st, c.up(st, f)["id"])
        assert problems(st) == ["1 ESPP purchase(s) without their market value"], order
        acb.add(services.snapshot(st, FX).results["AVGO"].acb)
    assert len(acb) == 1


# ---------------------------------------------------------------- the shortest way to each mistake that was found
def test_equal_vests_of_two_awards_both_waiting(tmp_path, monkeypatch):
    """The confirmation of one was taken for the other, and that one was lost."""
    c = Case(tmp_path, monkeypatch, FIDELITY)
    for conf in ("conf1.pdf", "conf2.pdf"):
        for order in ((conf, "report.pdf"), ("report.pdf", conf)):
            for first in order:
                st = c.store()
                ids = {f: c.up(st, f)["id"] for f in order}
                for f in (first, *(f for f in order if f != first)):
                    c.accept(st, ids[f])
                assert sorted((t.lot.split("@")[0], received(t)) for t in st.txns() if t.kind == K.VEST) == [
                    ("G1", 46), ("G2", 46), ("G3", 37)], (order, first)


def test_a_sale_confirmation_changes_nothing_until_accepted(tmp_path, monkeypatch):
    c = Case(tmp_path, monkeypatch, FIDELITY)
    st = c.store()
    c.accept(st, c.up(st, "summary.pdf")["id"])
    before = st.journal_path.read_bytes()
    rec = c.up(st, "sale20.pdf")
    (row,) = rec["rows"]
    assert row["include"] and row["completes"] and "nothing is counted twice" in row["why"] and st.journal_path.read_bytes() == before
    st.discard(rec["id"])
    assert st.journal_path.read_bytes() == before
    for f in ("sale20.pdf", "sale20.pdf", "sale30.pdf", "sale20.pdf"):
        c.accept(st, c.up(st, f)["id"])
    assert sorted(int(t.qty) for t in sold(st, 2024)) == [20, 30] and problems(st) == ["1 ESPP purchase(s) without their market value"]


@pytest.mark.parametrize("confirmed, left, twice", [(("20", "30"), "10", 10), (("20",), "10", -20), (("30",), "30", 10)])
def test_sales_cut_down_wrongly_by_earlier_versions_are_found_and_fixed(tmp_path, monkeypatch, confirmed, left, twice):
    c = Case(tmp_path, monkeypatch, FIDELITY)
    st = c.store()
    c.accept(st, c.up(st, "summary.pdf")["id"])
    (s,) = sold(st, 2024)
    st.update_many([(s.source, {"qty": left, "note": f"{s.note} | {50 - int(left)} {dedupe.REDUCED}, {left} left in this row"}, "as before")])
    txns = st.txns()
    for i, q in enumerate(confirmed):
        txns += fidelity.parse_sale_confirmation(_sale(q, f"1A1AA{i}"), "c.pdf")[0]
    st._save(txns)
    assert sum(t.qty for t in sold(st, 2024)) == 50 + twice
    assert "1 transaction(s) counted twice or left out" in problems(st)
    assert services.fix_duplicates(st) == 1
    assert sum(t.qty for t in sold(st, 2024)) == 50 and abs(sum(t.qty * t.price for t in sold(st, 2024)) - 7500) < D("0.01")
    assert services.duplicates(st.txns()) == [] and services.fix_duplicates(st) == 0


def test_a_vest_lost_by_an_earlier_version_is_found_and_added(tmp_path, monkeypatch):
    c = Case(tmp_path, monkeypatch, FIDELITY)
    awards = lambda st: sorted((t.lot.split("@")[0], received(t)) for t in st.txns() if t.kind == K.VEST)
    said = lambda st: [p for p in problems(st) if "not counted" in p]

    def damaged():
        st = c.store()
        c.accept(st, c.up(st, "conf1.pdf")["id"])
        c.accept(st, c.up(st, "report.pdf")["id"])
        assert len(awards(st)) == 3 and not said(st)
        st._save([t for t in st.txns() if not t.lot.startswith("G2@")])            # taken for G1's confirmation
        return st

    st = damaged()
    assert said(st) == ["1 imported transaction is not counted"] and st.add_missed_trades() == 1
    assert awards(st) == [("G1", 46), ("G2", 46), ("G3", 37)] and not said(st) and st.add_missed_trades() == 0
    st = damaged()
    st.add_missed_trades(keep_out=True)
    assert len(awards(st)) == 2 and not said(st)
    for answer in ("add", "schwab"):                                               # Schwab's copy has it too: counted once
        st = damaged()
        c.accept(st, c.up(st, "schwab")["id"])
        assert len(awards(st)) == 2 and said(st) and len(st.fidelity_vests(st.txns())["missing"]) == 1
        assert (st.add_missed_trades() if answer == "add" else st.settle_fidelity_vests("missing", True)) == 1
        assert sum(q for _, q in awards(st)) == 129 and not said(st) and not st.fidelity_vests(st.txns())["missing"]
    st = c.store()                                                                 # you deleted it: your decision
    c.accept(st, c.up(st, "report.pdf")["id"])
    st.delete(next(t.source for t in st.txns() if t.lot.startswith("G2@")), "not mine")
    assert len(awards(st)) == 2 and not said(st)

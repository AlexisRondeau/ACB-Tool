"""Vests that happened at Fidelity come from Fidelity's files, not from the copy in Schwab's Equity Awards file. One that
Fidelity's files don't have is shown as missing, never dropped without a word. Made-up data."""
import itertools
import os
import random

import pytest
from fastapi.testclient import TestClient

from acb import deposits
from acb.importers import schwab
from acb.models import Kind as K
from acb.web import quickstart, services
from acb.web.app import create_app
from acb.web.events import events
from tests.test_any_order import FX, Case, _lapse
from tests.test_audit import eac
from tests.test_fidelity import _rsu_conf

ORDERS = int(os.environ.get("ORDERS", "60"))
IND = ('"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
       '"{day}","Stock Plan Activity","AVGO","BROADCOM INC","{qty}","","",""\n')


def lapse(day, award, vested, tax, kept):
    row, detail = _lapse(award, vested, tax, kept)
    return [row | {"Date": day}, detail]


def conf(day, award, vested, tax, number):
    return _rsu_conf(vested, tax, "AVGO", day, "$150.00000", award) + f"REF # 25074-{number}\nPARTICIPANT NO.\n"


# Fidelity: September and December 2024 (two grants) and March 2025. Schwab: the same, dated the next Monday, and its own of June 2025.
COPIES = [lapse("09/16/2024", "G1", "60", "20", "40"), lapse("12/16/2024", "G1", "50", "20", "30"),
          lapse("12/16/2024", "G2", "45", "20", "25"), lapse("03/17/2025", "G1", "100", "54", "46")]
OWN = lapse("06/16/2025", "G1", "80", "43", "37")
SCHWAB = eac([r for x in [*COPIES, OWN] for r in x])
FILES = {"sep.pdf": conf("SEP/15/2024", "G1", "60", "20", "1A1AAA"), "dec1.pdf": conf("DEC/15/2024", "G1", "50", "20", "1A1BBB"),
         "dec2.pdf": conf("DEC/15/2024", "G2", "45", "20", "1A1CCC"), "mar.pdf": conf("MAR/15/2025", "G1", "100", "54", "1A1DDD"),
         "schwab": SCHWAB, "individual": ("Individual_XXX1_Transactions_1.csv", IND.format(day="06/17/2025", qty="37").encode())}
FIDELITY = ["sep.pdf", "dec1.pdf", "dec2.pdf", "mar.pdf"]


@pytest.fixture
def case(tmp_path, monkeypatch):
    return Case(tmp_path, monkeypatch, FILES)


def load(c, *files):
    st = c.store()
    for f in files:
        c.accept(st, c.up(st, f)["id"])
    return st


def vests(st):
    return sorted((t.date.isoformat(), int(t.qty), t.source.split(":")[0]) for t in st.txns() if t.kind == K.VEST)


def said(st, level="error"):
    return [i for i in services.health(st, services.snapshot(st, FX)) if i["level"] == level and any(x in i["title"] for x in ("Fidelity vest", "agree", "Schwab lists"))]


def settle(st, what, schwab_):
    assert st.settle_fidelity_vests(what, schwab_)


ALL = [("2024-09-15", 40, "fidelity"), ("2024-12-15", 25, "fidelity"), ("2024-12-15", 30, "fidelity"), ("2025-03-15", 46, "fidelity"),
       ("2025-06-16", 37, "schwab-eac")]


@pytest.mark.parametrize("last", [["individual", "schwab"], ["schwab", "individual"]])
def test_a_vest_that_fidelitys_files_dont_have_is_missing_then_added(case, last):
    st = load(case, "sep.pdf", "dec1.pdf", "mar.pdf", *last)
    assert vests(st) == [v for v in ALL if v[1] != 25]                   # Schwab's copy of December's second grant isn't counted
    (item,) = said(st)
    assert item["title"] == "1 Fidelity vest is missing" and "Dec 16, 2024: 25 AVGO shares." in item["detail"]
    row = next(f for f in quickstart.files(st, ["fidelity"])[0]["files"] if f["format"] == "fidelity-rsu-confirmation")
    assert [(d.isoformat(), n) for d, n, _ in row["left"]] == [("2024-12-16", 1)] and row["not_counted"] == 1
    years = {y: [i["title"] for i in services.checklist(st, services.snapshot(st, FX), y) if i["level"] == "error"] for y in (2023, 2024)}
    assert item["title"] in years[2024] and item["title"] not in years[2023]

    rec = case.up(st, "dec2.pdf")                                        # the file it asks for: nothing to review
    assert rec["status"] == "accepted" and rec["outcome"]["title"] == "1 missing vest added"
    assert vests(st) == ALL and not said(st)
    assert not any(r["include"] for r in case.up(st, "schwab")["rows"]) and vests(st) == ALL and not said(st)      # again: nothing new


def test_cant_get_the_confirmation(case):
    st = load(case, "sep.pdf", "dec1.pdf", "mar.pdf", "individual", "schwab")
    settle(st, "missing", True)
    assert ("2024-12-16", 25, "schwab-eac") in vests(st) and not said(st) and not said(st, "warn")
    assert not any(r["include"] for r in case.up(st, "schwab")["rows"]) and ("2024-12-16", 25, "schwab-eac") in vests(st) and not said(st)
    case.accept(st, case.up(st, "dec2.pdf")["id"])                       # found after all: it takes the copy's place
    assert vests(st) == ALL and not said(st)


def test_nothing_is_missing(case):
    st = load(case, "sep.pdf", "dec1.pdf", "mar.pdf", "individual", "schwab")
    settle(st, "missing", False)
    assert not said(st) and len(vests(st)) == 4
    case.up(st, "schwab")
    assert not said(st) and len(vests(st)) == 4


def test_other_shares_for_the_same_vest_are_asked_never_called_missing(tmp_path, monkeypatch):
    c = Case(tmp_path, monkeypatch, FILES | {"schwab": eac([r for x in [lapse("09/16/2024", "G1", "60", "22", "38"), *COPIES[1:], OWN] for r in x])})
    for schwab_, n in ((False, 5), (True, 6)):
        st = load(c, *FIDELITY, "individual", "schwab")
        (item,) = said(st)
        assert "don't agree on 1 vest" in item["title"] and vests(st) == ALL
        assert "Schwab: 38 AVGO shares on Sep 16, 2024. Fidelity: 40 AVGO shares on Sep 15, 2024." in item["detail"]
        settle(st, "differ", schwab_)
        assert len(vests(st)) == n and not said(st) and not said(st, "warn")


def test_a_grant_fully_withheld_for_tax_is_left_out_without_a_question(tmp_path, monkeypatch):
    zero = lapse("09/16/2024", "G2", "10", "10", "0")
    c = Case(tmp_path, monkeypatch, FILES | {"schwab": eac([r for x in [*COPIES, zero, OWN] for r in x])})
    st = load(c, *FIDELITY, "individual", "schwab")
    assert vests(st) == ALL and not said(st)


def test_data_already_in_the_app_changes_only_when_you_say_so(tmp_path, monkeypatch):
    c = Case(tmp_path, monkeypatch, FILES)
    def earlier(zero):                                                   # an earlier version counted Schwab's copies
        st = load(c, *FIDELITY, "individual", "schwab")
        if zero < 1:
            st.delete(next(t.source for t in st.txns() if t.qty == 25), "test")
        st.add({"date": "2024-12-16", "kind": "VEST", "symbol": "AVGO", "qty": 25 * (1 - zero), "price": "150", "currency": "USD",
                "account": "Schwab Equity Awards", "source": "schwab-eac:old", "lot": "A9@2024-12-16",
                "note": "RSU award A9: 10 vested at FMV 150; 10 withheld for tax, 0 received" if zero else ""})
        return st
    st = earlier(1)
    (item,) = said(st, "info")                                           # a grant that only Schwab lists, and that changes nothing
    assert item["title"] == "Schwab lists a grant that your Fidelity files don't have" and not said(st, "warn") and not said(st)
    assert "Dec 16, 2024: 10 AVGO vested, all withheld for tax, 0 received." in item["detail"]
    acb = lambda: [(r.shares, r.acb) for r in services.snapshot(st, FX).results.values()]
    before = acb()
    settle(st, "empty", False)
    assert vests(st) == ALL and acb() == before and not said(st) and not said(st, "info")
    assert "0 shares received, all withheld for tax" in st.deleted()[-1]["reason"]
    st = earlier(1)
    settle(st, "empty", True)                                            # kept: not asked again
    assert ("2024-12-16", 0, "schwab-eac") in vests(st) and not said(st, "info")
    st = earlier(1)                                                      # Fidelity has it too: the title doesn't say otherwise
    st.add({"date": "2024-12-15", "kind": "VEST", "symbol": "AVGO", "qty": "0", "price": "150", "currency": "USD", "source": "fidelity:rsu:zero"})
    assert said(st, "info")[0]["title"] == "Schwab lists a grant with 0 shares received"

    st = earlier(0)
    assert "Dec 16, 2024: 25 AVGO shares." in said(st, "warn")[0]["detail"] and not said(st)
    settle(st, "counted", False)
    assert said(st)[0]["title"] == "1 Fidelity vest is missing" and not said(st, "warn")
    settle(st, "missing", True)
    assert ("2024-12-16", 25, "schwab-eac") in vests(st) and not said(st) and not said(st, "warn")

    st = earlier(0)
    settle(st, "counted", True)                                          # keep Schwab's: not asked again
    assert ("2024-12-16", 25, "schwab-eac") in vests(st) and not said(st, "warn")


@pytest.mark.parametrize("files, known", [(["schwab", "individual"], True), (["sep.pdf", "schwab"], False), (["sep.pdf", "individual", "schwab"], False)])
def test_schwabs_vests_stay_when_it_isnt_sure_they_happened_at_fidelity(case, monkeypatch, files, known):
    """No Fidelity vest; or for a plan whose move isn't known, no first deposit, or after the last vest of the Fidelity files (the
    Individual file may start late)."""
    if not known:
        monkeypatch.setattr(deposits, "LAST_AT_FIDELITY", {})
    st = load(case, *files)
    assert sum(q for _, q, _ in vests(st)) == sum(q for _, q, _ in ALL) and not said(st)


@pytest.mark.parametrize("moved", [None, [("12/16/2025", "20")], [("12/16/2025", "20"), ("09/16/2025", "30"), ("06/17/2025", "37")]])
@pytest.mark.parametrize("espp", [False, True])
@pytest.mark.parametrize("known", [True, False])
def test_after_the_move_vests_are_only_at_schwab_and_never_flagged(tmp_path, monkeypatch, moved, espp, known):
    """Whatever the Individual file covers (none, only the end, all), even with ESPP purchases still made at Fidelity."""
    if not known:
        monkeypatch.setattr(deposits, "LAST_AT_FIDELITY", {})
    own = [OWN, lapse("06/16/2025", "G3", "10", "10", "0"), lapse("09/15/2025", "G1", "60", "30", "30"), lapse("12/15/2025", "G1", "50", "30", "20")]
    head = IND.split("\n")[0] + "\n"
    rows = "".join(IND.split("\n")[1].format(day=d, qty=q) + "\n" for d, q in moved or [])
    c = Case(tmp_path, monkeypatch, FILES | {"schwab": eac([r for x in [*COPIES, *own] for r in x]),
                                             "individual": ("Individual_XXX1_Transactions_1.csv", (head + rows).encode())})
    st = c.store()
    if espp:
        st.add({"date": "2025-09-15", "kind": "ESPP", "symbol": "AVGO", "qty": "10", "price": "150", "amount": "1000",
                "currency": "USD", "source": "fidelity:espp:1"})
    for f in [*FIDELITY, *(["individual"] if moved else []), "schwab"]:
        c.accept(st, c.up(st, f)["id"])
    assert [v[:2] for v in vests(st) if v[2] == "schwab-eac"] == [("2025-06-16", 0), ("2025-06-16", 37), ("2025-09-15", 30), ("2025-12-15", 20)]
    assert not any(st.fidelity_vests(st.txns()).values())


@pytest.mark.parametrize("known", [True, False])
def test_the_known_move_needs_no_individual_file(case, monkeypatch, known):
    """Broadcom's last vest at Fidelity was on March 15, 2025: Schwab dates it on Monday the 17th."""
    if not known:
        monkeypatch.setattr(deposits, "LAST_AT_FIDELITY", {})
    st = load(case, "sep.pdf", "dec1.pdf", "schwab")
    missing = [t.date.isoformat() for t in st.fidelity_vests(st.txns())["missing"]]
    assert missing == (["2024-12-16", "2025-03-17"] if known else [])
    assert ("2025-06-16", 37, "schwab-eac") in vests(st)


def test_a_vest_bought_in_acbca_or_before_an_opening_balance_isnt_missing(case):
    st = load(case, "sep.pdf", "dec1.pdf", "mar.pdf", "individual", "schwab")
    st.add({"date": "2024-12-15", "kind": "BUY", "symbol": "AVGO", "qty": "25", "price": "150", "currency": "USD", "source": "acbca:1"})
    assert not said(st)
    st = load(case, "sep.pdf", "dec1.pdf", "mar.pdf", "individual", "schwab")
    st.add({"date": "2024-12-31", "kind": "OPENING", "symbol": "AVGO", "qty": "500", "amount": "50000", "currency": "CAD", "source": "o:1"})
    assert not said(st)


@pytest.mark.parametrize("part", range(3))
def test_any_order(case, part):
    """With every file, the same vests whatever the order. With a confirmation missing, the vest is counted from Schwab's copy
    or shown on the Dashboard, and never counted twice."""
    orders = list(itertools.permutations(["F", "schwab", "individual"]))
    for n in range(part, ORDERS, 3):
        rnd, st = random.Random(n), case.store()
        gone = rnd.choice([None, *FIDELITY[:3]])
        fid = [f for f in FIDELITY if f != gone]
        use = [f for x in orders[n] for f in (fid if x == "F" else [x])] if n < len(orders) else rnd.sample([*fid, "schwab", "individual"], len(fid) + 2)
        steps = case.random_order(st, rnd, use)
        got, all_ = sum(q for _, q, _ in vests(st)), sum(q for _, q, _ in ALL)
        found = st.fidelity_vests(st.txns())
        assert not found["differ"], (gone, steps)
        if gone is None:
            assert vests(st) == ALL and not found["missing"] and not found["counted"], steps
        else:
            assert got + sum(int(t.qty) for t in found["missing"]) == all_ and len(found["missing"] + found["counted"]) == 1, (gone, steps)
            if found["counted"]:
                settle(st, "counted", False)
            case.up(st, gone)
            assert vests(st) == ALL and not said(st), (gone, steps)


def test_the_dashboard_button(case, tmp_path):
    st = load(case, "sep.pdf", "dec1.pdf", "mar.pdf", "individual", "schwab")
    web = TestClient(create_app(st.root, FX), headers={"x-acb": "1"})
    assert "1 Fidelity vest is missing" in web.get("/").text
    page = web.get("/import?broker=fidelity").text
    assert "1 vest is only in Schwab's copy and isn't counted yet" in page and "Dec 16, 2024" in page
    assert web.post("/api/fidelity-vests/other/schwab").status_code == 404 == web.post("/api/fidelity-vests/missing/x").status_code
    assert web.post("/api/fidelity-vests/missing/schwab").json()["changed"] == 1
    assert "Fidelity vest is missing" not in web.get("/").text and "taken from Schwab" in web.get("/history").text


def test_shares_withheld_by_fidelity_are_in_the_event(case):
    st = load(case, "dec1.pdf", "dec2.pdf")
    (e,) = [e for e in events(services.snapshot(st, FX)) if e.kind == "vest"]
    assert "95 shares vested" in e.summary and "40 withheld for tax" in e.summary and "55 kept" in e.summary


@pytest.mark.parametrize("net, qty, warned", [("25", 25, False), ("", 25, False), ("0", 0, True)])
def test_an_empty_net_shares_cell_isnt_zero(tmp_path, net, qty, warned):
    p = tmp_path / "EquityAwardsCenter_Transactions_1.csv"
    p.write_bytes(eac(lapse("12/16/2024", "G2", "45", "20", net))[1])
    (t,), warnings = schwab.parse_eac(p)
    assert t.qty == qty and any("doesn't add up" in w for w in warnings) is warned

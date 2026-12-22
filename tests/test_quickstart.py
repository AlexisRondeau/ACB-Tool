"""Quick start guide: steps tick themselves off from the data; the import page shows the chosen brokers' files."""
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.web import quickstart, services
from acb.web.app import create_app
from acb.web.store import Store

FIX = Path(__file__).parent / "fixtures"
EAC = FIX / "EquityAwardsCenter_Transactions_20260101000000.csv"
BRK = FIX / "Individual_XXX999_Transactions_20260101-000000.csv"


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"}), tmp_path / "data"


def snap(data):
    return services.snapshot(Store(data), FixedFx("1.35"))


def steps(data):
    return {s["key"]: s["done"] for s in quickstart.status(Store(data), snap(data))["steps"]}


def import_accept(c, path):
    r = c.post("/api/upload", content=path.read_bytes(), headers={"x-filename": path.name})
    iid = r.json()["id"]
    return iid


def accept(c, data, iid):
    rec = json.loads((data / "staging" / f"{iid}.json").read_text())
    rows = [r["row"] for r in rec["rows"] if r["include"]]
    assert c.post(f"/api/import/{iid}/accept", json={"rows": rows}).status_code == 200


def test_guide_ticks_steps_off_as_the_data_comes_in(client):
    c, data = client
    page = c.get("/start").text
    assert "Quick start" in page and "0 of 6 done" in page and 'name="broker" value="schwab"' in page
    assert c.post("/api/quickstart", json={"brokers": ["nope"]}).status_code == 400
    assert c.post("/api/quickstart", json={"brokers": ["fidelity", "schwab"]}).json()["brokers"] == ["fidelity", "schwab"]
    assert json.loads((data / "quickstart.json").read_text())["brokers"] == ["fidelity", "schwab"]
    page = c.get("/start").text
    assert "1 of 6 done" in page and "Equity Awards history" in page and '<li class="missing">' in page

    # Schwab's two files: waiting for review, then added. Fidelity still missing, so the files step stays open.
    iid = import_accept(c, EAC)
    page = c.get("/start").text
    assert "1 to review" in page and f'href="/import/{iid}?from=start"' in page
    accept(c, data, iid)
    accept(c, data, import_accept(c, BRK))
    s = steps(data)
    assert s["review"] and not s["files"] and not s["check"] and not s["backup"]
    c.post("/api/quickstart", json={"brokers": ["schwab"]})
    assert steps(data)["files"]

    # share count matches the broker -> remembered; a different count does not tick it
    sn = snap(data)
    held = {s: r.shares for s, r in sn.results.items() if r.shares}
    for sym, n in held.items():
        c.get(f"/holdings/{sym}", params={"broker": str(n + 1)})
    assert not steps(data)["check"]
    for sym, n in held.items():
        c.get(f"/holdings/{sym}", params={"broker": str(n)})
    assert steps(data)["check"]
    assert any(e["action"] == "broker.check" for e in Store(data).audit())

    # DRIP: every dividend payer needs an on/off choice
    payers = sorted({t.symbol for t in sn.txns if t.kind.value in ("DIVIDEND", "DRIP")})
    for sym in payers:
        c.post(f"/api/drip/{sym}", json={"on": False, "from": "2020-01-01"})
    assert steps(data)["drip"]

    assert c.get("/backup.zip").status_code == 200
    assert all(steps(data).values())
    assert "All set" in c.get("/start").text and "6 of 6 done" in c.get("/start").text


def test_import_page_has_broker_tabs_and_the_files_still_missing(client):
    c, _ = client
    page = c.get("/import").text
    assert 'data-tabs="broker"' in page and 'data-tab="fidelity"' in page and 'data-panel="etrade"' in page
    assert "Which files do I need?" in page and 'href="/start"' in page
    c.post("/api/quickstart", json={"brokers": ["fidelity"]})
    page = c.get("/import").text
    assert 'data-tab="fidelity" aria-selected="true"' in page and "Custom transaction summary</b>" in page
    assert 'data-tab="schwab" aria-selected="true"' in c.get("/import?broker=schwab").text


def test_welcome_screen_and_menu_lead_to_the_guide(client):
    c, _ = client
    home = c.get("/").text
    assert "Start the quick start guide" in home and 'class="card qs-cta" href="/start"' in home
    assert '<a href="/start"' in home and ">Quick start</span>" in home


def test_side_menu_shows_steps_left_until_the_guide_is_done(tmp_path):
    import re
    from fastapi.testclient import TestClient
    from acb.web.app import create_app
    from acb.fx import FixedFx
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    left = lambda url: re.search(r'class="badge qs-left" title="(\d) of 6 steps left"', c.get(url).text)
    assert left("/").group(1) == "6" and left("/settings").group(1) == "6"
    assert c.post("/api/quickstart", json={"brokers": ["other"]}).status_code == 200
    assert left("/transactions").group(1) == "5" and left("/start").group(1) == "5"   # cache follows the change


def test_etrade_lists_release_confirmations_only_for_releases_without_a_value(tmp_path):
    from datetime import date
    from decimal import Decimal
    from acb.importers import etrade
    from acb.models import Kind, Txn
    from acb.web import quickstart
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    labels = lambda: [f["label"] for f in quickstart.files(st, ["etrade"])[0]["files"]]
    assert not any("Release confirmation" in l for l in labels())
    st._save([Txn(date=date(2022, 2, 1), kind=Kind.VEST, symbol="VMW", qty=Decimal(9), currency="USD", source="x",
                  note=f"E*TRADE RSU release; {etrade.RELEASE_FMV_NOTE} (on the release confirmation)")])
    assert "Release confirmation for the 1 RSU release without a value" in labels()


def test_step_4_can_be_skipped_and_asks_again_for_a_new_security(tmp_path):
    from fastapi.testclient import TestClient
    from acb.web.app import create_app
    from acb.fx import FixedFx
    from acb.web import quickstart, services
    from acb.web.store import Store
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    add = lambda sym: c.post("/api/txns", json={"row": {"date": "2025-01-10", "kind": "BUY", "symbol": sym, "qty": "10",
                                                        "price": "5", "currency": "CAD"}})
    add("AAA")
    st = Store(tmp_path / "data")
    check = lambda: quickstart.status(st, services.snapshot(st, FixedFx("1.35")))["by"]["check"]
    assert not check()["done"] and 'data-qs-skip="1"' in c.get("/start").text
    assert c.post("/api/quickstart", json={"skip_check": True}).status_code == 200
    s = check()
    assert s["done"] and s["skipped"]
    page = c.get("/start").text
    assert "Skipped</span>" in page and 'data-qs-skip="0"' in page
    add("BBB")                                                          # a new security: the step asks again
    s = check()
    assert not s["done"] and s["asks_again"] and "A new security appeared" in " ".join(c.get("/start").text.split())
    c.post("/api/quickstart", json={"skip_check": False})               # undo
    assert not check()["skipped"]


def test_browser_edition_suggests_the_passphrase_lock_as_an_optional_step(tmp_path):
    server = TestClient(create_app(tmp_path / "srv", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    assert "Protect your data" not in server.get("/start").text           # the local server has its own password
    app = create_app(tmp_path / "web", fx=FixedFx("1.35"), browser=True)
    off = TestClient(app, headers={"x-acb-lock": "off"})
    html = off.get("/start").text
    assert "Protect your data with a passphrase (optional)" in html and "Seven steps" in html
    assert 'href="/settings#lock"' in html and 'data-qs-step="lock"' in html
    left = lambda h: int(h.split('class="badge qs-left"')[1].split(">")[1].split("<")[0])
    before = left(html)
    assert off.post("/api/quickstart", json={"skip_lock": True}).json() == {"ok": True}
    html = off.get("/start").text
    assert "Skipped on" in html and left(html) == before - 1
    off.post("/api/quickstart", json={"skip_lock": False})
    on = TestClient(app, headers={"x-acb-lock": "on"})
    html = on.get("/start").text
    assert "Your data in this browser is encrypted" in html and left(html) == before - 1


def test_one_list_of_files_per_broker_on_both_pages(client):
    c, _ = client
    c.post("/api/quickstart", json={"brokers": ["schwab", "questrade"]})
    start, imp = c.get("/start").text, c.get("/import?broker=etrade").text
    for page in (start, imp):
        assert "Equity Awards history" in page and "Must have" in page and "<details class=\"more\">" in page
    assert 'data-tab="fidelity"' not in start and 'data-tab="fidelity"' in imp       # the guide: only the chosen brokers
    assert 'data-tab="etrade" aria-selected="true"' in imp


def _imports(st, *recs):
    st._write_json("imports.json", [{"id": str(n), "doc": "d", "created": f"2026-01-{n + 1:02d}T10:00:00", "added": [], "proposed": 1,
                                     "warnings": [], **r} for n, r in enumerate(recs)])


def test_years_in_and_missing(tmp_path, monkeypatch):
    from acb.web import quickstart as q
    from acb.web.store import Store
    from datetime import date

    class Today(date):
        @classmethod
        def today(cls):
            return cls(2026, 6, 1)
    monkeypatch.setattr(q, "date", Today)
    st = Store(tmp_path / "d")
    summary = lambda y, **k: {"format": "fidelity-netbenefits", "filename": "s.pdf", "status": "accepted", "years": [y] if y else [], **k}
    report = lambda y: summary(y, format="fidelity-year-end")
    files = lambda: {f["format"]: f for f in q.files(st, ["fidelity"])[0]["files"]}
    _imports(st, summary(2023), summary(2026, status="staged"), summary(2024), report(2024))
    f = files()
    assert f["fidelity-netbenefits"]["years"] == [2023, 2024, 2026] and f["fidelity-netbenefits"]["gap_years"] == [2025]
    assert f["fidelity-netbenefits"]["waiting_years"] == [2026] and not f["fidelity-netbenefits"]["complete"]
    assert f["fidelity-year-end"]["gap_years"] == [2023, 2025]                         # 2026's isn't out yet
    _imports(st, summary(2023), summary(2026), summary(None))                          # one can't be placed: no guess
    assert "gap_years" not in files()["fidelity-netbenefits"] and "gap_years" not in files()["fidelity-year-end"]
    assert "no Schwab Equity Awards file" in files()["fidelity-rsu-confirmation"]["only_if"]
    _imports(st, {"format": "schwab-eac", "filename": "e.csv", "status": "accepted", "years": [2025]})
    f = files()["fidelity-rsu-confirmation"]                   # no deposit known: which vests are Schwab's own isn't
    assert "a day or two off" in f["only_if"] and "left" not in f


def test_confirmations_are_recommended_for_the_vests_that_use_schwabs_copy(client, monkeypatch):
    from acb.importers import pdf_text
    from test_fidelity import _rsu_conf
    monkeypatch.setattr(pdf_text, "extract_text", lambda p: p.read_text())
    c, data = client
    st = Store(data)
    vest = lambda day, n, src="schwab-eac:": st.add({"date": day, "kind": "VEST", "symbol": "ACME", "qty": "46", "price": "100",
                                                     "currency": "USD", "source": f"{src}{day}:{n}", "lot": f"A{n}@{day}"})
    vest("2023-12-15", 0, "etrade:")
    for day, n in (("2023-12-18", 1), ("2024-09-16", 2), ("2024-09-16", 3), ("2024-12-16", 4), ("2025-03-17", 5), ("2026-06-15", 6)):
        vest(day, n)
    st.add({"date": "2026-06-16", "kind": "TRANSFER", "symbol": "ACME", "qty": "46", "source": "schwab-brk:1", "note": "Equity Award deposit"})
    _imports(st, {"format": "schwab-eac", "filename": "e.csv", "status": "accepted", "years": [2026]})
    c.post("/api/quickstart", json={"brokers": ["schwab", "fidelity"]})
    row = lambda: next(f for f in quickstart.files(Store(data), ["fidelity"])[0]["files"] if f["format"] == "fidelity-rsu-confirmation")
    days = lambda: [(d.isoformat(), n) for d, n, _ in row()["left"]]
    # not E*TRADE's, not 2025's (its year-end report is asked for instead), not Schwab's own of June 2026
    assert days() == [("2024-09-16", 2), ("2024-12-16", 1)]
    page = c.get("/import?broker=fidelity").text
    assert "Recommended</p>" in page and "3 vests still use Schwab's copy" in page and "Sep 16, 2024 (2 vests)" in page
    assert "Not needed" not in page and "Recommended</p>" in c.get("/start").text
    # a grant fully withheld for tax put no share in the account: nothing to confirm
    st.add({"date": "2024-06-17", "kind": "VEST", "symbol": "ACME", "qty": "0", "price": "100", "currency": "USD",
            "source": "schwab-eac:withheld", "note": "10 vested; 10 withheld for tax"})
    assert "2024-06-17" not in [d.isoformat() for d, _, _ in row()["left"]]
    # each date opens the vests of these days, Schwab's copy and any other, to compare them
    st.add({"date": "2024-12-15", "kind": "VEST", "symbol": "ACME", "qty": "44", "price": "100", "currency": "USD", "source": "fidelity:rsu:near"})
    links = [h for _, _, h in row()["left"]]
    assert links == [f"/transactions?symbol=ACME&year=2024&month={m}&view=rows&kind=VEST" for m in (9, 12)]
    assert all(h.replace("&", "&amp;") in c.get("/import?broker=fidelity").text for h in links)
    shown = c.get(links[1]).text
    assert "2024-12-15" in shown and "2024-12-16" in shown and "2024-09-16" not in shown
    st.delete("fidelity:rsu:near", "test")

    text = _rsu_conf("100", "54", "ACME", "DEC/15/2024", "$100.00000", "G4") + "REF # 24350-AAAAAA\nPARTICIPANT NO.\n"
    c.post("/api/upload", content=text.encode(), headers={"x-filename": "conf.pdf"})
    assert days() == [("2024-09-16", 2)] and row()["state"] == "added"
    assert next(t for t in Store(data).txns() if t.date.isoformat() == "2024-12-15")                  # Fidelity's own date now
    page = c.get("/import?broker=fidelity").text
    assert "2 vests still use Schwab's copy" in page and "Dec 16, 2024" not in page.split("Which files do I need")[1].split("Your data so far")[0]
    for t in Store(data).txns():
        if t.date.isoformat() == "2024-09-16":
            Store(data).delete(t.source, "test")
    assert "Every Fidelity vest now uses Fidelity's own documents" in c.get("/import?broker=fidelity").text and row()["complete"]


def test_the_year_of_a_file():
    from acb.web.quickstart import years_of
    sale, buy = ({"row": {"kind": k, "date": d}} for k, d in (("SELL", "2024-08-20"), ("ESPP", "2022-09-15")))
    assert years_of("fidelity-netbenefits", [buy, sale], "", "x.pdf") == [2024]
    assert years_of("fidelity-netbenefits", [], "", "2025-Custom transaction summary.pdf") == [2025]
    assert years_of("fidelity-netbenefits", [], "", "summary 12345678.pdf") == []
    assert years_of("fidelity-year-end", [buy], "2023 YEAR-END INVESTMENT REPORT January 1, 2023 - December 31, 2023", "x.pdf") == [2023]
    assert years_of("schwab-brokerage", [buy, sale], "", "2026.csv") == [2024]


def test_files_to_review_come_first_then_move_to_their_place(client):
    from acb.web.store import Store
    c, data = client
    base = {"format": "fidelity-netbenefits", "status": "accepted"}
    _imports(Store(data), dict(base, filename="f2023.pdf", years=[2023]), dict(base, filename="f2025.pdf", years=[2025]),
             {"format": "schwab-eac", "filename": "eac.csv", "status": "accepted", "years": [2026]},
             dict(base, filename="f2024.pdf", years=[2024], status="staged"))
    page = c.get("/import").text
    at = page.index
    assert 'id="to-review"' in page and at("1 file waiting for your review") < at("f2024.pdf") < at('id="dropzone"')
    assert at('id="dropzone"') < at("f2025.pdf") < at("f2023.pdf") < at("eac.csv")
    st = Store(data)
    recs = st.imports()
    recs[3]["status"] = "accepted"
    st._write_json("imports.json", recs)
    page = c.get("/import").text
    assert 'id="to-review"' not in page and page.index("f2025.pdf") < page.index("f2024.pdf") < page.index("f2023.pdf")


def test_to_review_labels_open_the_review_and_waiting_files_are_listed(client):
    import re
    from acb.web.store import Store
    c, data = client
    st = Store(data)
    st.add({"date": "2024-01-02", "kind": "BUY", "symbol": "ACME", "qty": "1", "price": "1", "currency": "USD"})
    sale = b'"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n"03/02/2026","Sell","ACME","ACME","1","$2","",""\n'
    first = c.post("/api/upload", content=sale, headers={"x-filename": "Individual_XXX999_Transactions_1.csv"}).json()["id"]
    c.post("/api/quickstart", json={"brokers": ["schwab"]})
    for page, origin in (("/import", "import"), ("/start", "start")):
        html = c.get(page).text
        label = re.search(r'<a class="pill warn" href="([^"]+)">1 to review</a>', html).group(1)
        assert label == f"/import/{first}?from={origin}" and c.get(label).status_code == 200
        assert "#to-review" not in html
    listed = c.get("/import").text.split('id="history"')[1]
    assert "Waiting for your review" in listed and "Individual_XXX999_Transactions_1.csv" in listed and f"/import/{first}?from=import" in listed
    c.post(f"/api/import/{first}/discard")
    listed = c.get("/import").text.split('id="history"')[1]
    assert "Waiting for your review" not in listed and "Discarded" in listed


def test_a_year_to_review_opens_that_years_file(client):
    from acb.web.store import Store
    c, data = client
    base = {"format": "fidelity-year-end", "status": "staged"}
    _imports(Store(data), dict(base, filename="a.pdf", years=[2024]), dict(base, filename="b.pdf", years=[2025]))
    ids = {i["filename"]: i["id"] for i in Store(data).imports()}
    html = c.get("/import?broker=fidelity").text
    assert f'href="/import/{ids["a.pdf"]}?from=import">2024 to review' in html and f'href="/import/{ids["b.pdf"]}?from=import">2025 to review' in html


def test_a_lost_import_record_doesnt_stop_the_pages(client):
    c, data = client
    _imports(Store(data), *[{"format": f, "filename": "x.pdf", "status": "accepted", "years": [2025]} for f in
                            ("fidelity-year-end", "schwab-eac", "fidelity-rsu-confirmation", "fidelity-netbenefits")])
    for url in ("/", "/import", "/start", "/transactions", "/years/2025"):
        assert c.get(url).status_code == 200, url


def test_import_page_goes_from_the_oldest_broker_to_the_newest(client):
    c, data = client
    tabs = lambda: re.findall(r'data-tab="(\w+)" aria-selected="(\w+)"', c.get("/import").text)
    opened = lambda: next(k for k, on in tabs() if on == "true")
    assert [k for k, _ in tabs()] == ["etrade", "fidelity", "schwab", "questrade", "other"] and opened() == "etrade"
    assert "Start with your oldest broker" in c.get("/import").text
    Store(data)._write_json("quickstart.json", {"brokers": ["schwab", "fidelity"]})         # saved by an earlier version
    assert [k for k, _ in tabs()][:2] == ["fidelity", "schwab"] and opened() == "fidelity"
    done = {"status": "accepted", "filename": "x.pdf", "years": [2025]}
    _imports(Store(data), {**done, "format": "fidelity-netbenefits"}, {**done, "format": "fidelity-year-end"})
    assert opened() == "schwab"                                                            # Fidelity is in: the next one

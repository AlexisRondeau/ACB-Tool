from datetime import date

import pytest
from fastapi.testclient import TestClient

from acb.demo import build, generate
from acb.engine import Options, compute, link_sell_to_cover
from acb.fx import FixedFx
from acb.web.app import create_app


def test_demo_portfolio_exercises_every_feature():
    txns = generate()
    assert {t.symbol for t in txns} == {"ACMX", "MPLB", "NRTH"}
    assert not link_sell_to_cover(txns)  # every sell-to-cover vest finds its sale
    res = compute(txns, FixedFx("1.36"), Options(designate_47_3=True, today=date(2026, 11, 27)))
    assert all(not r.warnings for r in res.values())
    acmx = res["ACMX"].dispositions
    assert sum(d.designated_47_3 for d in acmx) >= 10
    assert any(d.denied_loss and not d.designated_47_3 for d in acmx)  # a genuine superficial loss
    kinds = {t.kind.value for t in txns}
    assert {"VEST", "ESPP", "SPLIT", "DRIP", "DIVIDEND", "WITHHOLDING", "ROC", "RCGD", "TRANSFER"} <= kinds


def test_demo_folder_is_marked_and_never_overwrites_real_data(tmp_path):
    real = tmp_path / "data"
    real.mkdir()
    (real / "journal.csv").write_text("date,kind\n")
    with pytest.raises(SystemExit):
        build(real)  # not a demo folder: refuse
    demo = build(tmp_path / "demo-data")
    assert (demo / "DEMO").exists()
    c = TestClient(create_app(demo, fx=FixedFx("1.36")), headers={"x-acb": "1"})
    assert "DEMO MODE" in c.get("/").text
    r = c.get("/export/2025.pdf")
    assert r.status_code == 200 and "DEMO_" in r.headers["content-disposition"]

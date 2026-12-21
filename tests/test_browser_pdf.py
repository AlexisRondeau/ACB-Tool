"""PDF importers read through the browser edition's PDF reader (pypdf, the version scripts/build_web.py bundles).

The PDFs are made up and generated here; table cells are placed close together as in the brokers' PDFs, where
the browser's reader can drop the space between two cells."""
import re
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from acb.importers import fidelity, pdf_text
from test_fidelity import _rsu_conf, _year_end

pymupdf = pytest.importorskip("pymupdf")
ROOT = Path(__file__).resolve().parents[1]


def test_tests_use_the_pdf_reader_version_of_the_browser_edition():
    import pypdf
    bundled = re.search(r'\("pypdf", "([\d.]+)"', (ROOT / "scripts" / "build_web.py").read_text()).group(1)
    pinned = re.search(r'"pypdf==([\d.]+)"', (ROOT / "pyproject.toml").read_text()).group(1)
    assert bundled == pinned == pypdf.__version__, "keep pyproject's dev pin, build_web.py and the installed pypdf equal"


def _pdf(path: Path, lines: list[list[str]]) -> Path:
    """One line per list. A cell starting with "|" follows the previous one with a 1-point gap (a tight table
    column, as after the offering period in Fidelity's year-end report); others leave a normal gap."""
    doc = pymupdf.open()
    page, y = doc.new_page(), 40
    for cells in lines:
        x = 30
        for c in cells:
            tight, c = c.startswith("|"), c.lstrip("|")
            x -= 11 if tight else 0
            page.insert_text((x, y), c, fontsize=7)
            x += pymupdf.get_text_length(c, fontsize=7) + 12
        y += 11
        if y > 800:
            page, y = doc.new_page(), 40
    doc.save(path)
    return path


def _both(path: Path) -> list[str]:
    return [pdf_text.browser_text(path), pdf_text.extract_text(path)]


def test_year_end_report_through_the_browser_reader(tmp_path):
    cells = _year_end(cells=True).split("\n")
    i = cells.index("03/15/2024-09/14/2024")
    lines = [[c] for c in cells[:i]] + [[cells[i], "|" + cells[i + 1]] + cells[i + 2:i + 7]] + [[c] for c in cells[i + 7:]]   # the purchase row as a table row
    for text in _both(_pdf(tmp_path / "ye.pdf", lines)):
        assert fidelity.detect_year_end(text)
        txns, _, rsu = fidelity.parse_year_end(text, "ye.pdf")
        assert [(t.date, t.qty, t.price) for t in txns] == [(date(2024, 9, 13), D(56), D(160))]
        assert rsu[0]["units"] == D(300)


def test_rsu_confirmation_through_the_browser_reader(tmp_path):
    for text in _both(_pdf(tmp_path / "conf.pdf", [[c] for c in _rsu_conf().split("\n") if c])):
        assert fidelity.detect_rsu_confirmation(text)
        (t,), _ = fidelity.parse_rsu_confirmation(text, "conf.pdf")
        assert (t.date, t.qty, t.price) == (date(2024, 6, 14), D(120), D(50))


def test_sale_confirmation_through_the_browser_reader(tmp_path):
    from test_fidelity import _sale_conf
    for text in _both(_pdf(tmp_path / "sale.pdf", [[c] for c in _sale_conf().split("\n") if c])):
        assert fidelity.detect_sale_confirmation(text)
        (t,), _ = fidelity.parse_sale_confirmation(text, "sale.pdf")
        assert (t.date, t.qty, t.price, t.fees) == (date(2024, 8, 20), D(30), D("150.2"), D("0.10"))


def test_newer_year_end_vest_table_through_the_browser_reader(tmp_path):
    from test_fidelity import _year_end_2025
    lines = []
    for row in _year_end_2025().split("\n"):
        m = re.match(r"(\d\d/\d\d/\d{4}) ?(\d\d/\d\d/\d{4}) ?(\S+) (RSU .*)", row)  # dates and grant ID: tight cells
        lines.append([m.group(1), "|" + m.group(2), "|" + m.group(3)] + m.group(4).split(" ") if m else [row])
    for text in _both(_pdf(tmp_path / "ye25.pdf", lines)):
        vests = fidelity.parse_year_end_vests(text, "ye25.pdf")
        assert [(t.date, t.qty, t.price) for t in vests] == [(date(2025, 3, 14), D(37), D(150)), (date(2025, 3, 14), D(46), D(150))]


def test_newer_etrade_trade_confirmation_through_the_browser_reader(tmp_path):
    from acb.importers import etrade
    from test_etrade import _conf_ms
    words = _conf_ms("12/11/2023", "12/13/2023", "52", "999.00", "9.95", "0.42").split()
    lines = [words[i:i + 8] for i in range(0, len(words), 8)]
    for text in _both(_pdf(tmp_path / "conf.pdf", lines)):
        assert etrade.detect_trade_confirmation(text)
        (t,), _ = etrade.parse_trade_confirmation(text, "conf.pdf")
        assert (t.date, t.qty, t.price, t.fees) == (date(2023, 12, 11), D(520), D("99.900"), D("10.37"))


def test_espp_confirmation_through_the_browser_reader(tmp_path):
    from test_fidelity import _espp_conf
    for text in _both(_pdf(tmp_path / "espp.pdf", [[c] for c in _espp_conf().split("\n") if c])):
        assert fidelity.detect_espp_confirmation(text)
        (t,), _ = fidelity.parse_espp_confirmation(text, "espp.pdf")
        assert (t.date, t.qty, t.price, t.amount) == (date(2025, 3, 14), D(40), D("195.54"), D("5576.80"))

"""Uploads and pages stay quick with many rows: the journal is read again only when it changed, and never shared."""
from acb import journal
from acb.web.store import Store

ROW = {"date": "2025-01-02", "kind": "BUY", "symbol": "AAA", "qty": "10", "price": "5", "currency": "USD"}


def test_journal_is_read_once_until_it_changes(tmp_path, monkeypatch):
    st = Store(tmp_path / "d")
    assert st.txns() == []
    st.add(ROW)
    reads, read = [], journal.read
    monkeypatch.setattr(journal, "read", lambda p: reads.append(1) or read(p))
    first = st.txns()
    assert [st.txns() == first for _ in range(5)] == [True] * 5 and len(reads) <= 1
    first[0].symbol = "CHANGED"
    first.clear()
    assert [t.symbol for t in st.txns()] == ["AAA"]                  # a caller's changes stay its own
    p = st.journal_path
    p.write_text(p.read_text().replace("AAA", "BBB"))                # edited in Excel: same size, maybe the same instant
    assert [t.symbol for t in st.txns()] == ["BBB"]
    st.add({**ROW, "symbol": "CCC"})
    assert sorted(t.symbol for t in st.txns()) == ["BBB", "CCC"]
    p.unlink()
    assert st.txns() == []


def test_upload_reads_the_journal_and_the_waiting_files_only_when_changed(tmp_path, monkeypatch):
    from test_fidelity import _rsu_conf
    from acb.importers import pdf_text
    st = Store(tmp_path / "d")
    st.add(ROW)
    monkeypatch.setattr(pdf_text, "extract_text", lambda path: path.read_text())
    conf = lambda day: _rsu_conf("100", "54", "AVGO", f"MAR/{day:02}/2025", "$150.00000", f"G{day}").encode()
    for day in range(1, 9):
        assert st.stage(f"c{day}.pdf", conf(day))["status"] == "staged"
    reads, read, opened, staged = [], journal.read, [], st.staged
    monkeypatch.setattr(journal, "read", lambda p: reads.append(1) or read(p))
    monkeypatch.setattr(st, "staged", lambda i: opened.append(i) or staged(i))
    assert st.stage("c9.pdf", conf(9))["status"] == "staged"
    assert not reads and not opened
    assert len(st._waiting) == 8                                      # (the ninth is met by the next file)

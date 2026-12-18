"""TD Direct Investing monthly statement (made-up numbers; French layout, both PDF text layouts)."""
from datetime import date
from decimal import Decimal as D

from acb.importers import td
from acb.models import Kind

HEAD = ("Placements directs TD Votre relevé de compte de placement 1 décembre 2025 au 31 décembre 2025 "
        "Numéro de compte : 999ZZ9 Type de compte : Transactions directes - É.U. Devise du compte : dollar américain\n"
        "ACTIONS ORDINAIRES ACME CORP (ACME ) 120,00000 SEG 100,000 12 000,00\nOTHER FUND ETF (OTHR ) 10 SEG\n"
        "Activité dans votre compte cette période\nDate Activité Description Quantité Prix ($) Montant ( $) Solde en espèces ($)\n")
ROWS = [("Solde en espèces initial", "15 000,00"),
        ("3 déc.", "Dividendes", "OTHER FUND ETF", "10", "5,00", "15 005,00"),
        ("15 déc.", "Achat", "ACME CORP", "20", "1 100,250", "0,00", "15 005,00"),
        ("15 déc.", "Achat", "ACME CORP HL-123456", "1,50000", "1 100,500", "-23 660,74", "-8 656,74"),
        ("20 déc.", "Vente", "ACME CORP", "2", "1 200,000", "2 395,01", "-6 261,73"),
        ("31 déc.", "Retenue d'impôt", "ACME CORP", "120,00000", "-9,00", "-6 270,73"),
        ("31 déc.", "Dividendes", "ACME CORP", "120,00000", "60,00", "-6 210,73"),
        ("31 déc.", "Solde en espèces final", "-6 210,73 $")]


def _texts():
    yield HEAD + " ".join(" ".join(r) for r in ROWS)            # one long line (pypdf)
    yield HEAD + "\n".join(c for r in ROWS for c in r)            # one cell per line (PyMuPDF)


def test_td_statement_buys_with_commission_sells_and_income():
    for text in _texts():
        assert td.detect(text)
        txns, warnings = td.parse_text(text, "s.pdf")
        buys = [t for t in txns if t.kind == Kind.BUY]
        assert [(t.date, t.symbol, t.qty, t.price, t.fees) for t in buys] == [
            (date(2025, 12, 15), "ACME", D("20"), D("1100.250"), 0),
            (date(2025, 12, 15), "ACME", D("1.50000"), D("1100.500"), D("4.99"))]   # 23660.74 - 22005 - 1650.75
        sell = [t for t in txns if t.kind == Kind.SELL][0]
        assert sell.qty == 2 and sell.price == 1200 and sell.fees == D("4.99")
        inc = {(t.kind, t.symbol): t.amount for t in txns if t.kind in (Kind.DIVIDEND, Kind.WITHHOLDING)}
        assert inc == {(Kind.DIVIDEND, "OTHR"): D("5.00"), (Kind.WITHHOLDING, "ACME"): D("9.00"),
                       (Kind.DIVIDEND, "ACME"): D("60.00")}
        assert all(t.currency == "USD" and t.account == "TD Direct Investing …ZZ9" for t in txns)
        assert len({t.source for t in txns}) == len(txns) and not warnings


def test_statement_period_read_in_french_or_english_with_full_or_short_month_names():
    assert td.period_end("du 1 janvier 2026 au 31 janvier 2026") == (2026, 1)
    assert td.period_end("from January 1, 2026 to January 31, 2026") == (2026, 1)
    assert td.period_end("Period: 1 JANUARY 2026 to 31 JANUARY 2026") == (2026, 1)
    assert [td.period_end(f"au 30 {m} 2025")[1] for m in ("avril", "octobre", "novembre", "décembre", "aout")] == [
        4, 10, 11, 12, 8]
    assert td.period_end("Numéro de compte : 999ZZ9") is None


def test_january_statement_dates_late_december_trades_in_the_year_before():
    head = HEAD.replace("1 décembre 2025 au 31 décembre 2025", "1 janvier 2026 au 31 janvier 2026")
    rows = [r if r[0] != "31 déc." else ("5 janv.",) + r[1:] for r in ROWS]
    txns, warnings = td.parse_text(head + " ".join(" ".join(r) for r in rows), "s.pdf")
    assert {t.date for t in txns} == {date(2025, 12, 3), date(2025, 12, 15), date(2025, 12, 20), date(2026, 1, 5)}
    assert not warnings


EN_HEAD = ("TD Direct Investing Your investment account statement December 1, 2025 to December 31, 2025 "
           "Account number: 999ZZ9 Account type: Direct Trading - U.S. Account currency: U.S. dollar\n"
           "COMMON SHARES ACME CORP (ACME ) 120.00000 SEG 100.000 12,000.00\nOTHER FUND ETF (OTHR ) 10 SEG\n"
           "Activity in your account this period\nDate Activity Description Quantity Price ($) Amount ($) Cash balance ($)\n")
EN_ROWS = [("Opening cash balance", "15,000.00"),
           ("Dec 3", "Dividend", "OTHER FUND ETF", "10", "5.00", "15,005.00"),
           ("Dec 15", "Bought", "ACME CORP", "20", "1,100.250", "0.00", "15,005.00"),
           ("Dec 15", "Bought", "ACME CORP HL-123456", "1.50000", "1,100.500", "-23,660.74", "-8,656.74"),
           ("Dec 20", "Sold", "ACME CORP", "2", "1,200.000", "2,395.01", "-6,261.73"),
           ("Dec 31", "Withholding tax", "ACME CORP", "120.00000", "-9.00", "-6,270.73"),
           ("Dec 31", "Dividend", "ACME CORP", "120.00000", "60.00", "-6,210.73"),
           ("Dec 31", "Closing cash balance", "-6,210.73 $")]


def test_english_statement_reads_the_same_rows():
    for text in (EN_HEAD + " ".join(" ".join(r) for r in EN_ROWS), EN_HEAD + "\n".join(c for r in EN_ROWS for c in r)):
        assert td.detect(text)
        txns, warnings = td.parse_text(text, "s.pdf")
        buys = [t for t in txns if t.kind == Kind.BUY]
        assert [(t.date, t.symbol, t.qty, t.price, t.fees) for t in buys] == [
            (date(2025, 12, 15), "ACME", D("20"), D("1100.250"), 0),
            (date(2025, 12, 15), "ACME", D("1.50000"), D("1100.500"), D("4.99"))]
        sell = [t for t in txns if t.kind == Kind.SELL][0]
        assert sell.qty == 2 and sell.price == 1200 and sell.fees == D("4.99")
        inc = {(t.kind, t.symbol): t.amount for t in txns if t.kind in (Kind.DIVIDEND, Kind.WITHHOLDING)}
        assert inc == {(Kind.DIVIDEND, "OTHR"): D("5.00"), (Kind.WITHHOLDING, "ACME"): D("9.00"),
                       (Kind.DIVIDEND, "ACME"): D("60.00")}
        assert all(t.currency == "USD" for t in txns) and not warnings

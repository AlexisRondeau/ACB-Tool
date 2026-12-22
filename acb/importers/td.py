"""TD Direct Investing (Placements directs TD) monthly account statement PDF.

Reads the "Activity in your account" / "Activité dans votre compte" table: buys, sells, dividends and
withholding tax. Works on both PDF text layouts (one cell per line, or a whole row per line) and
on French number formatting ("14 004,99"). Tickers come from the holdings table ("BROADCOM INC (AVGO)").

TD prints several fills of one order on separate lines with the cash amount only on the last one
(e.g. 20 @ 362.255 and 18.645 @ 362.29, then -14,004.99): the difference between that amount and
quantity x price is the commission, put on the row that carries the amount.
Tested on a French statement; English statements ("1,100.25" numbers) are read the same way, best effort.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date
from decimal import Decimal

from ..models import Kind, Txn
from . import splits

MONTHS = {"janv": 1, "jan": 1, "févr": 2, "fév": 2, "feb": 2, "mars": 3, "mar": 3, "avr": 4, "apr": 4, "mai": 5,
          "may": 5, "juin": 6, "jun": 6, "juil": 7, "jul": 7, "août": 8, "aug": 8, "sept": 9, "sep": 9, "oct": 10,
          "nov": 11, "déc": 12, "dec": 12}
_MON = "|".join(sorted(MONTHS, key=len, reverse=True))
ROW_START = re.compile(rf"(?:(?<=\s)|^)(\d{{1,2}}) ({_MON})\.?\s+|(?:(?<=\s)|^)({_MON})\.? (\d{{1,2}})\s+", re.I)
TYPES = [  # (keyword at the start of the row, kind, numbers expected: qty, [price], amount, balance)
    ("Retenue d'impôt", Kind.WITHHOLDING, 3), ("Retenue d’impôt", Kind.WITHHOLDING, 3),
    ("Withholding tax", Kind.WITHHOLDING, 3), ("Dividendes", Kind.DIVIDEND, 3), ("Dividend", Kind.DIVIDEND, 3),
    ("Achat", Kind.BUY, 4), ("Bought", Kind.BUY, 4), ("Buy", Kind.BUY, 4),
    ("Vente", Kind.SELL, 4), ("Sold", Kind.SELL, 4), ("Sell", Kind.SELL, 4),
]
# Statement period end: "au 31 janvier 2026", "to 31 January 2026" or "to January 31, 2026" (any letter case).
_WORD = r"([A-Za-zÀ-ÿ]+)"
PERIOD_END = re.compile(rf"(?:\bau|\bto|:)\s*(?:(\d{{1,2}})\s+{_WORD}\.?,?\s+(\d{{4}})|{_WORD}\.?\s+(\d{{1,2}}),?\s+(\d{{4}}))")


def month_of(word: str) -> int | None:
    """Month number of a French or English month name, full or short ("janvier", "January", "janv.", "Jan")."""
    w = word.lower().rstrip(".").replace("aout", "août").replace("fev", "fév").replace("dec", "déc")
    return next((MONTHS[k] for k in sorted(MONTHS, key=len, reverse=True) if w.startswith(k)), None)


def period_end(flat: str) -> tuple[int, int] | None:
    """(year, month) the statement ends: rows in a later month belong to the year before (a January statement
    listing late-December trades)."""
    for m in PERIOD_END.finditer(flat):
        word, year = (m.group(2), m.group(3)) if m.group(1) else (m.group(4), m.group(6))
        month = month_of(word)
        if month:
            return int(year), month
    return None


HOLDING = re.compile(r"([A-Z][A-Z0-9&.,'/ -]{2,}?)\s*\(\s*([A-Z][A-Z0-9.]{0,6})\s*\)")


def detect(text: str) -> bool:
    return ("Placements directs TD" in text or "TD Direct Investing" in text) and \
        ("Activité dans votre compte" in text or "Activity in your account" in text)


def _num(groups: list[str]) -> Decimal:
    return Decimal("".join(groups).replace(",", "."))


def _partitions(tokens: list[str], n: int):
    """Ways to read the tokens as n numbers, where a space may be a French thousands separator."""
    if n == 0:
        if not tokens:
            yield []
        return
    for k in range(1, len(tokens) + 1):
        head, rest = tokens[:k], tokens[k:]
        first, more = head[0], head[1:]
        if not re.fullmatch(r"-?(0|[1-9]\d{0,2})(,\d+)?" if more else r"-?\d+(,\d+)?", first):
            break
        if more and ("," in first or not all(re.fullmatch(r"\d{3}(,\d+)?", t) for t in more)
                     or any("," in t for t in more[:-1])):
            continue
        for tail in _partitions(rest, n - 1):
            yield [_num(head)] + tail


_EN_NUM = re.compile(r"-?\(?\$?[\d,]*\.?\d+\)?")


def _en(tok: str) -> Decimal:
    v = Decimal(tok.strip("-()$").replace(",", ""))
    return -v if tok.startswith(("-", "(")) else v


def _numbers(body: str, n: int, english: bool = False) -> tuple[str, list[Decimal]] | None:
    tokens = body.split()
    if english:                                  # "1,100.25": each number is one token
        i = len(tokens)
        while i and _EN_NUM.fullmatch(tokens[i - 1]):
            i -= 1
        if len(tokens) - i < n:
            return None
        return " ".join(tokens[:len(tokens) - n]), [_en(t) for t in tokens[len(tokens) - n:]]
    i = len(tokens)
    while i and re.fullmatch(r"-?[\d,]+", tokens[i - 1]):
        i -= 1
    for start in range(i, len(tokens)):          # the description may itself end with a number
        for nums in _partitions(tokens[start:], n):
            if all(len(str(x).split(".")[-1]) == 2 for x in nums[-2:] if "." in str(x)):
                return " ".join(tokens[:start]), nums
    return None


def parse_text(text: str, filename: str = "") -> tuple[list[Txn], list[str]]:
    flat = re.sub(r"\s+", " ", text)
    end = period_end(flat)
    year, end_month = end or (date.today().year, 12)
    english = "Activity in your account" in flat and "Activité dans votre compte" not in flat
    usd = "dollar américain" in flat or "U.S. dollar" in flat or "US dollar" in flat
    acct = re.search(r"(?:Numéro de compte|Account number)\s*:\s*(\w+)", flat)
    account = f"TD Direct Investing …{acct.group(1)[-3:]}" if acct else "TD Direct Investing"
    names = {name.strip(): sym for name, sym in HOLDING.findall(flat)}
    start = re.search(r"Solde en espèces initial|Opening cash balance", flat)
    stop = re.search(r"Solde en espèces final|Closing cash balance", flat)
    section = flat[start.end():stop.start()] if start and stop and stop.start() > start.end() else ""
    marks = list(ROW_START.finditer(section))
    txns, warnings, skipped, pending = [], [], [], []
    seen: dict[str, int] = {}
    for j, m in enumerate(marks):
        body = section[m.end():marks[j + 1].start() if j + 1 < len(marks) else len(section)].strip()
        day, mon = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
        month = MONTHS[mon.lower()]
        d = date(year - 1 if month > end_month else year, month, int(day))
        if not body:
            continue
        kind = next(((k, n, kw) for kw, k, n in TYPES if body.startswith(kw)), None)
        if not kind:
            skipped.append(f"{d}: {body[:60]}")
            continue
        k, n, kw = kind
        parsed = _numbers(body[len(kw):], n, english)
        if not parsed:
            skipped.append(f"{d}: {body[:60]}")
            continue
        desc, nums = parsed
        base = " ".join(w for w in desc.upper().split() if not re.search(r"\d", w))   # drop "HL-832057"
        sym = next((s for name, s in names.items() if base and (name.upper().endswith(base)
                                                                  or base.startswith(name.upper()))), "")
        key = hashlib.sha1(f"{d}|{body}".encode()).hexdigest()[:12]
        seen[key] = seen.get(key, 0) + 1
        common = dict(date=d, symbol=sym or desc.split(" ")[0].upper(), currency="USD" if usd else "CAD",
                      account=account, source=f"td:{key}:{seen[key] - 1}", note=f"TD: {kw} {desc}")
        if k in (Kind.DIVIDEND, Kind.WITHHOLDING):
            txns.append(Txn(kind=k, amount=abs(nums[1]), dividend_type="foreign" if usd else "", **common))
            continue
        qty, price, amount = nums[0], nums[1], nums[2]
        t = Txn(kind=k, qty=qty, price=price, **common)
        txns.append(t)
        pending.append(t)
        if amount:                                   # the cash amount closes this order: commission = remainder
            gross = sum((p.qty * p.price for p in pending), Decimal(0))
            fees = (gross - abs(amount)) if k == Kind.SELL else (abs(amount) - gross)
            if Decimal(0) <= fees < Decimal(100):
                t.fees = fees.quantize(Decimal("0.01"))
            pending = []
        if not sym:
            warnings.append(f"{d}: no ticker found for '{desc}': check the Symbol.")
    warnings += splits.notes_for(*splits.restate_all(txns))
    if skipped:
        warnings.append("Rows not imported (no ACB effect, or not recognised): " + "; ".join(skipped[:8])
                        + (" …" if len(skipped) > 8 else ""))
    if not section:
        warnings.append(f"{filename}: the activity table wasn't found in this TD statement.")
    elif not end and txns:
        warnings.append(f"The statement period wasn't found, so the rows are dated in {year}: check the dates.")
    return txns, warnings

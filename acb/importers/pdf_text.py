"""Text-based PDF statements/confirmations (no OCR).

Extracts the text locally with PyMuPDF and proposes transactions from lines that look like one
(a date + an action word + numbers). Proposals are deliberately conservative: every row lands in
the review queue next to the extracted text, and the user confirms or corrects it.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..models import ZERO, Kind, Txn

DATE_PATTERNS = [
    (re.compile(r"\b(\d{4}-\d{2}-\d{2})\b"), "%Y-%m-%d"),
    (re.compile(r"\b(\d{2}/\d{2}/\d{4})\b"), "%m/%d/%Y"),
    (re.compile(r"\b([A-Z][a-z]{2} \d{1,2}, \d{4})\b"), "%b %d, %Y"),
    (re.compile(r"\b(\d{1,2} [A-Z][a-z]{2} \d{4})\b"), "%d %b %Y"),
]
ACTIONS = [
    (re.compile(r"\b(sold|sell|sale)\b", re.I), Kind.SELL),
    (re.compile(r"\b(bought|buy|purchase[d]?)\b", re.I), Kind.BUY),
    (re.compile(r"\b(release|lapse|vest(ed|ing)?)\b", re.I), Kind.VEST),
    (re.compile(r"\b(reinvest(ed|ment)?|drip)\b", re.I), Kind.DRIP),
    (re.compile(r"\bdividend\b", re.I), Kind.DIVIDEND),
]
NUMBER = re.compile(r"\(?-?\$?\d[\d,]*\.?\d*\)?")
TICKER = re.compile(r"\b[A-Z]{2,5}\b")
NOT_TICKERS = {"USD", "CAD", "INC", "LTD", "CORP", "THE", "AND", "FOR", "TAX", "FMV", "ESPP", "RSU", "NRA", "DRIP",
               "PDF", "PAGE", "TOTAL", "NET", "FEE", "FEES", "SEC", "ID"}


def browser_text(path: Path) -> str:
    """Text as the browser edition reads it (pure-Python pypdf, the version bundled by scripts/build_web.py)."""
    from pypdf import PdfReader
    return "\n".join((page.extract_text() or "") for page in PdfReader(str(path)).pages)


def extract_text(path: Path) -> str:
    try:
        import pymupdf
    except ImportError:                           # browser edition: pure-Python reader
        return browser_text(path)
    with pymupdf.open(path) as doc:
        return "\n".join(page.get_text() for page in doc)


def _date(line: str) -> date | None:
    for rx, fmt in DATE_PATTERNS:
        m = rx.search(line)
        if m:
            try:
                return datetime.strptime(m.group(1), fmt).date()
            except ValueError:
                continue
    return None


def _numbers(line: str) -> list[Decimal]:
    out = []
    for tok in NUMBER.findall(line):
        clean = tok.replace("$", "").replace(",", "").strip("()")
        if not clean or clean in ("-", "."):
            continue
        try:
            v = Decimal(clean)
        except InvalidOperation:
            continue
        out.append(-v if tok.startswith("(") else v)
    return out


def propose(text: str, default_symbol: str = "") -> list[Txn]:
    proposals, seen = [], {}
    for line in text.splitlines():
        d = _date(line)
        kind = next((k for rx, k in ACTIONS if rx.search(line)), None)
        if not d or not kind:
            continue
        # drop the numbers that are part of the date itself
        date_free = line
        for rx, _ in DATE_PATTERNS:
            date_free = rx.sub(" ", date_free)
        nums = [n for n in _numbers(date_free) if n != 0]
        if not nums:
            continue
        sym = next((t for t in TICKER.findall(date_free) if t not in NOT_TICKERS), default_symbol)
        key = hashlib.sha1(line.encode()).hexdigest()[:12]
        seen[key] = seen.get(key, 0) + 1
        common = dict(date=d, symbol=sym or "?", currency="USD", source=f"pdf:{key}:{seen[key] - 1}",
                      note=f"From PDF line: {line.strip()[:160]}")
        if kind == Kind.DIVIDEND:
            proposals.append(Txn(kind=kind, amount=abs(nums[-1]), **common))
        else:
            qty = abs(nums[0])
            price = abs(nums[1]) if len(nums) > 1 else ZERO
            proposals.append(Txn(kind=kind, qty=qty, price=price, **common))
    return proposals

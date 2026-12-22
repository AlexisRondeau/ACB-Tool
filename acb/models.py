"""Core data types. All money is Decimal; nothing is rounded until reporting."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum

ZERO = Decimal(0)


class Kind(str, Enum):
    OPENING = "OPENING"          # qty = shares, amount = total ACB (in `currency`)
    BUY = "BUY"                  # qty, price, fees
    SELL = "SELL"                # qty, price, fees
    VEST = "VEST"                # RSU lapse: qty shares received, price = FMV at vest
    ESPP = "ESPP"                # qty, price = FMV on purchase date (amount = price actually paid, info only)
    DRIP = "DRIP"                # reinvested dividend: qty, price (dividend income is a separate DIVIDEND row)
    DIVIDEND = "DIVIDEND"        # amount = gross dividend (income, no ACB effect)
    WITHHOLDING = "WITHHOLDING"  # amount = foreign tax withheld (positive) or refunded (negative)
    ROC = "ROC"                  # return of capital: amount reduces ACB
    RCGD = "RCGD"                # reinvested capital-gain ("phantom") distribution: amount increases ACB
    SPLIT = "SPLIT"              # qty = ratio (new shares per old share, e.g. 10 for a 10:1 split)
    TRANSFER = "TRANSFER"        # move between own accounts: no ACB effect


ACQUISITIONS = {Kind.BUY, Kind.VEST, Kind.ESPP, Kind.DRIP}


@dataclass
class Txn:
    date: date
    kind: Kind
    symbol: str
    qty: Decimal = ZERO
    price: Decimal = ZERO
    fees: Decimal = ZERO
    amount: Decimal = ZERO
    currency: str = "USD"
    fx: Decimal | None = None          # manual CAD-per-unit override
    account: str = ""
    lot: str = ""                      # links a sell-to-cover SELL to its VEST (s.47(3))
    sell_to_cover_qty: Decimal = ZERO  # on VEST: shares sold at vest to cover tax
    dividend_type: str = ""            # DIVIDEND: "eligible", "non-eligible", "foreign" (blank = auto)
    superficial: bool = False          # SELL: loss explicitly flagged superficial (e.g. by ACB.ca) -> fully denied
    source: str = ""                   # stable id for de-duplication on re-import
    note: str = ""

    @property
    def acquires_shares(self) -> bool:
        return self.kind in ACQUISITIONS

    @property
    def paid(self) -> Decimal | None:
        """ESPP: the discounted price paid per share, when the record has it."""
        return self.amount / self.qty if self.kind == Kind.ESPP and self.amount > 0 and self.qty > 0 else None

    @property
    def fmv(self) -> Decimal | None:
        """ESPP: the market value per share on the purchase date (the cost in Canada). None when it isn't known: no price,
        or only the price paid. It can't be worked out from the price paid: the discount is taken off the lower of the
        prices at the start of the offering and on the purchase date, and the file doesn't say which one it was."""
        if self.kind != Kind.ESPP or self.price <= 0:
            return None
        return None if self.paid is not None and abs(self.price - self.paid) <= Decimal("0.01") else self.price

    @property
    def paid_and_fmv(self) -> str:
        """ESPP: "paid US$100.00 · market value US$150.00 (33% discount)"."""
        sign = "US$" if self.currency == "USD" else "C$" if self.currency == "CAD" else self.currency + " "
        paid, fmv = self.paid, self.fmv
        parts = [f"paid {sign}{paid:,.2f}"] if paid is not None else []
        if fmv is None:
            parts.append("market value missing" + (": the price paid is used for now" if paid is not None and self.price else ""))
        else:
            off = f" ({(1 - paid / fmv) * 100:.0f}% discount)" if paid is not None and paid < fmv else ""
            parts.append(f"market value {sign}{fmv:,.2f}{off}")
        return " · ".join(parts)


@dataclass
class LedgerRow:
    txn: Txn
    fx: Decimal
    shares_change: Decimal
    shares_after: Decimal
    acb_change: Decimal
    acb_after: Decimal
    gain: Decimal | None = None
    note: str = ""

    @property
    def acb_per_share(self) -> Decimal:
        return self.acb_after / self.shares_after if self.shares_after else ZERO


@dataclass
class Disposition:
    trade_date: date
    settle_date: date
    symbol: str
    qty: Decimal
    proceeds: Decimal          # CAD
    outlays: Decimal           # CAD (commissions/fees)
    acb: Decimal               # CAD
    raw_gain: Decimal          # before superficial-loss denial
    denied_loss: Decimal = ZERO
    designated_47_3: bool = False
    eligible_47_3: bool = False
    warnings: list[str] = field(default_factory=list)
    kind: str = "SALE"         # or "ROC_EXCESS"
    vest_date: date | None = None   # the vest this sell-to-cover sale came from (s.47(3) / s.7(1.31))
    source: str = ""           # id of the sale's transaction
    blocked_47_3: str = ""     # why the designation could not apply (another trade in between)

    @property
    def gain(self) -> Decimal:
        return self.raw_gain + self.denied_loss

    @property
    def tax_year(self) -> int:
        return self.settle_date.year

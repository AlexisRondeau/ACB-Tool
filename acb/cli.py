"""Command line: python -m acb <command> --help"""
from __future__ import annotations

import csv
import tomllib
from decimal import Decimal
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table

from . import income as income_mod
from . import journal
from .engine import Options, compute, link_sell_to_cover
from .fx import BankOfCanadaFx
from .importers import parse

console = Console()
DEFAULT_JOURNAL = Path("data/journal.csv")
DEFAULT_FX_CACHE = Path("data/fx_cache.json")
DEFAULT_SETTINGS = Path("data/settings.toml")


def money(v: Decimal | None) -> str:
    return "" if v is None else f"{v:,.2f}"


def qty(v: Decimal) -> str:
    return format(v.normalize(), "f") if v else "0"


class Ctx:
    def __init__(self, journal_path: Path, fx_cache: Path, designate: bool, superficial: bool):
        self.journal_path = journal_path
        self.fx = BankOfCanadaFx(fx_cache)
        self.options = Options(superficial_loss=superficial, designate_47_3=designate)

    def load(self):
        txns = journal.read(self.journal_path)
        if not txns:
            raise click.ClickException(f"No transactions in {self.journal_path}. Run `python -m acb import FILE` first.")
        link_sell_to_cover(txns)
        for cur in {t.currency for t in txns if t.fx is None} - {"CAD"}:
            dates = [t.date for t in txns if t.currency == cur]
            self.fx.prefetch(cur, min(dates), max(dates))
        return txns

    def results(self):
        txns = self.load()
        return txns, compute(txns, self.fx, self.options)


@click.group()
@click.option("--journal", "journal_path", type=click.Path(path_type=Path), default=DEFAULT_JOURNAL,
              show_default=True, help="Normalized transactions CSV.")
@click.option("--fx-cache", type=click.Path(path_type=Path), default=DEFAULT_FX_CACHE, show_default=True)
@click.option("--settings", type=click.Path(path_type=Path), default=DEFAULT_SETTINGS, show_default=True,
              help="Personal defaults (TOML), e.g. designate_47_3 = true.")
@click.option("--designate-47-3/--no-designate-47-3", default=None,
              help="Designate sell-to-cover shares sold within 30 days of vesting under s.47(3). "
                   "Default comes from the settings file (off if absent).")
@click.option("--superficial/--no-superficial", default=True, show_default=True,
              help="Apply the superficial loss rule.")
@click.pass_context
def main(ctx, journal_path, fx_cache, settings, designate_47_3, superficial):
    """ACB tracker: Canadian adjusted cost base and capital gains (federal + Quebec)."""
    prefs = tomllib.loads(settings.read_text()) if settings.exists() else {}
    if designate_47_3 is None:
        designate_47_3 = bool(prefs.get("designate_47_3", False))
    ctx.obj = Ctx(journal_path, fx_cache, designate_47_3, superficial)
    if designate_47_3:
        console.print("[dim]s.47(3) designation ON for sell-to-cover sales (use --no-designate-47-3 to compare).[/]")


@main.command("import")
@click.argument("files", nargs=-1, required=True, type=click.Path(exists=True, path_type=Path))
@click.pass_obj
def import_cmd(c: Ctx, files):
    """Import broker exports into the journal (re-importing the same file adds nothing)."""
    existing = journal.read(c.journal_path)
    for f in files:
        fmt, txns, warnings = parse(f)
        existing, added = journal.merge(existing, txns)
        console.print(f"[bold]{f.name}[/] ({fmt}): {len(txns)} transactions read, {added} new")
        for w in warnings:
            console.print(f"  [yellow]warning:[/] {w}")
    journal.write(c.journal_path, existing)
    console.print(f"Journal saved to {c.journal_path}. Review it before relying on the reports.")


@main.command()
@click.argument("symbol", required=False)
@click.option("--csv", "csv_out", type=click.Path(path_type=Path), help="Also write the ledger to a CSV file.")
@click.pass_obj
def ledger(c: Ctx, symbol, csv_out):
    """Full ACB audit trail per security."""
    _, results = c.results()
    rows_out = []
    for sym, res in results.items():
        if symbol and sym != symbol.upper():
            continue
        t = Table(title=f"{sym}: ACB ledger (CAD)", show_lines=False)
        for col in ("Date", "Event", "Account", "Shares Δ", "Price", "FX", "ACB Δ", "Shares", "ACB",
                    "ACB/sh", "Gain/Loss", "Note"):
            t.add_column(col, justify="right" if col not in ("Date", "Event", "Account", "Note") else "left")
        for r in res.ledger:
            tx = r.txn
            price = tx.price if tx.price else (tx.amount if tx.amount else None)
            t.add_row(str(tx.date), tx.kind.value, tx.account, qty(r.shares_change), money(price),
                      f"{r.fx:.4f}", money(r.acb_change), qty(r.shares_after), money(r.acb_after),
                      money(r.acb_per_share), money(r.gain), r.note)
            rows_out.append([sym, tx.date, tx.kind.value, tx.account, r.shares_change, price, r.fx,
                             r.acb_change, r.shares_after, r.acb_after, r.acb_per_share, r.gain, r.note, tx.note])
        console.print(t)
        _print_warnings(res.warnings)
    if csv_out:
        with csv_out.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["symbol", "date", "event", "account", "shares_change", "price", "fx", "acb_change_cad",
                        "shares", "acb_cad", "acb_per_share_cad", "gain_cad", "note", "source_note"])
            w.writerows(rows_out)
        console.print(f"Ledger written to {csv_out}")


@main.command()
@click.option("--year", type=int, required=True)
@click.option("--csv", "csv_out", type=click.Path(path_type=Path))
@click.pass_obj
def gains(c: Ctx, year, csv_out):
    """Capital gains for a tax year (federal Schedule 3 / Quebec Schedule G)."""
    _, results = c.results()
    t = Table(title=f"Dispositions settled in {year} (CAD)")
    for col in ("Trade date", "Settle", "Security", "Qty", "Proceeds", "ACB", "Outlays", "Gain/Loss",
                "Superficial denied", "Reported gain", "Flags"):
        t.add_column(col, justify="left" if col in ("Trade date", "Settle", "Security", "Flags") else "right")
    tot = dict(proceeds=Decimal(0), acb=Decimal(0), outlays=Decimal(0), gain=Decimal(0))
    rows_out, warnings = [], []
    for sym, res in results.items():
        for d in res.dispositions:
            if d.tax_year != year:
                continue
            flags = []
            if d.kind == "ROC_EXCESS":
                flags.append("ROC excess")
            if d.designated_47_3:
                flags.append("s.47(3) designated")
            elif d.eligible_47_3:
                flags.append("within 30d of vest/ESPP")
            if d.warnings:
                flags.append("⚠ see warnings")
            t.add_row(str(d.trade_date), str(d.settle_date), sym, qty(d.qty), money(d.proceeds), money(d.acb),
                      money(d.outlays), money(d.raw_gain), money(d.denied_loss) if d.denied_loss else "",
                      money(d.gain), ", ".join(flags))
            tot["proceeds"] += d.proceeds
            tot["acb"] += d.acb
            tot["outlays"] += d.outlays
            tot["gain"] += d.gain
            warnings += [f"{sym} {d.trade_date}: {w}" for w in d.warnings]
            rows_out.append([d.trade_date, d.settle_date, sym, d.qty, d.proceeds, d.acb, d.outlays, d.raw_gain,
                             d.denied_loss, d.gain, "; ".join(flags)])
    t.add_section()
    t.add_row("Total", "", "", "", money(tot["proceeds"]), money(tot["acb"]), money(tot["outlays"]), "", "",
              money(tot["gain"]), "")
    console.print(t)
    console.print("Schedule 3 (federal) and Schedule G (Quebec), publicly traded shares: report proceeds, ACB and "
                  "outlays per security, using the totals above.")
    console.print(f"Net capital gain/loss: [bold]{money(tot['gain'])}[/] CAD. Taxable at the 50% inclusion rate: "
                  f"[bold]{money(tot['gain'] / 2)}[/] CAD")
    _print_warnings(warnings)
    if csv_out:
        with csv_out.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["trade_date", "settle_date", "symbol", "qty", "proceeds_cad", "acb_cad", "outlays_cad",
                        "gain_before_superficial", "superficial_denied", "reported_gain", "flags"])
            w.writerows(rows_out)


@main.command()
@click.option("--year", type=int, required=True)
@click.pass_obj
def income(c: Ctx, year):
    """Dividend income and foreign tax withheld for a year (CAD)."""
    txns = c.load()
    lines = income_mod.summarize(txns, c.fx, year)
    t = Table(title=f"Dividend income {year} (CAD at payment-date FX)")
    for col in ("Security", "Type", "Gross (orig.)", "Gross CAD", "Foreign tax withheld CAD"):
        t.add_column(col, justify="left" if col in ("Security", "Type") else "right")
    for l in lines:
        t.add_row(l.symbol, l.dividend_type, f"{money(l.gross_orig)} {l.currency}", money(l.gross_cad),
                  money(l.withheld_cad))
    console.print(t)
    foreign = [l for l in lines if l.dividend_type == "foreign"]
    if foreign:
        console.print(f"Foreign income: {money(sum(l.gross_cad for l in foreign))} CAD, foreign tax paid "
                      f"{money(sum(l.withheld_cad for l in foreign))} CAD. Use these for the foreign tax credit "
                      "(federal T2209 and Quebec Schedule E).")
    if tax := income_mod.summarize_merger_tax(txns, c.fx, year):
        console.print(f"US tax withheld on the VMware merger cash: {money(tax['cad'])} CAD. It isn't tax on a dividend: in "
                      "Canada that cash is sale proceeds, already in the capital gain.")


@main.command()
@click.pass_obj
def holdings(c: Ctx):
    """Current shares and ACB per security."""
    _, results = c.results()
    t = Table(title="Holdings (all non-registered accounts pooled)")
    for col in ("Security", "Shares", "ACB (CAD)", "ACB/share (CAD)"):
        t.add_column(col, justify="left" if col == "Security" else "right")
    for sym, res in results.items():
        t.add_row(sym, qty(res.shares), money(res.acb), money(res.acb_per_share))
    console.print(t)
    for res in results.values():
        _print_warnings(res.warnings)


def _print_warnings(warnings):
    for w in warnings:
        console.print(f"[yellow]⚠ {w}[/]")

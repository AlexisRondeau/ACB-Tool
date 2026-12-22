"""What an import's duplicates are and where they came from: each row of the file next to the transaction it repeats."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from .. import journal
from ..importers import fidelity
from ..models import Kind

LABELS = {Kind.OPENING: "Opening balance", Kind.BUY: "Purchase", Kind.VEST: "RSU vest", Kind.ESPP: "ESPP", Kind.DRIP: "DRIP",
          Kind.SELL: "Sale", Kind.ROC: "Return of capital", Kind.RCGD: "Reinvested distribution", Kind.SPLIT: "Split",
          Kind.WITHHOLDING: "Foreign tax"}
# (key, column title, name in the sentence)
COLUMNS = [("date", "Date", "date"), ("kind", "Type", "type"), ("symbol", "Symbol", "symbol"), ("qty", "Shares", "number of shares"),
           ("price", "Price", "price"), ("fees", "Fees", "fees"), ("amount", "Amount", "amount"), ("account", "Account", "")]


def _day(iso: str) -> str:
    d = date.fromisoformat(iso[:10])
    return f"{d:%b} {d.day}, {d.year}"


def _espp_fix(t) -> str:
    if not t.source.startswith("fidelity:"):
        return "Enter it in Price, from your purchase confirmation."
    report = f"the Fidelity year-end report of {t.date.year} or " if t.date.year < date.today().year else ""
    return f"Please also upload {report}this purchase's confirmation: it fills it in by itself."


def _money(v: Decimal, currency: str) -> str:
    if not v:
        return ""
    return ("US$" if currency == "USD" else "C$" if currency == "CAD" else f"{currency} ") + (
        f"{v:,.2f}" if v == v.quantize(Decimal("0.01")) else f"{v.normalize():,f}")


def _cells(t) -> dict[str, str]:
    return {"date": t.date.isoformat(), "kind": LABELS.get(t.kind, t.kind.value.capitalize()), "symbol": t.symbol,
            "qty": f"{t.qty.normalize():,f}" if t.qty else "", "price": _money(t.price, t.currency),
            "fees": _money(t.fees, t.currency), "amount": _money(t.amount, t.currency), "account": t.account}


def _difference(a, b) -> tuple[list[str], str]:
    """(columns that differ, a sentence about them)."""
    keys = [k for k, _, _ in COLUMNS[:-1] if getattr(a, k) != getattr(b, k)]
    keys += [k for k in ("price", "fees", "amount") if a.currency != b.currency and k not in keys and getattr(a, k)]
    names = [n for k, _, n in COLUMNS if k in keys] + (["currency"] if a.currency != b.currency else [])
    if not names:
        return keys, "Every value is the same."
    if names == ["date"] and a.account == b.account:
        return keys, "Only the date differs. A broker's files can date the same transaction a day or two apart."
    if names == ["date"]:
        return keys, "Only the date differs. Two brokers often date the same transaction a day or two apart."
    return keys, "Different " + (", ".join(names[:-1]) + " and " if len(names) > 1 else "") + names[-1] + "."


def _origins(store) -> dict[str, dict]:
    """{transaction id: the file that added it}."""
    docs = store.documents()
    out = {}
    for s, ds in store.documents_by_source().items():           # (linked by hand, or an import since removed)
        d = min(ds, key=lambda d: d["uploaded_at"])
        out[s] = {"file": d["name"], "doc": d["sha256"], "on": _day(d["uploaded_at"])}
    for i in store.imports():
        for s in i.get("added", []):
            out[s] = {"file": i["filename"], "doc": i["doc"] if i["doc"] in docs else "",
                      "on": _day(i.get("accepted_at") or i["created"])}
    return out


def explain(store, rec: dict) -> dict:
    """Adds to each row of an import: `cells` (its values), `there` (the transactions it repeats, each with its file),
    `diff` and `difference`. Returns {"rows", "folds", "counts"}: folds are the rows already there, grouped by file.
    Nothing is saved: it always describes the transactions as they are now."""
    by = {t.source: t for t in store.txns()}
    origins = _origins(store)
    staged = rec["status"] == "staged"
    rows = [dict(r) for r in rec["rows"]]
    twins = {s for r in rows if r.get("unsure") for s in r.get("match") or [] if s not in by}
    for r in rows:                                             # the same trade twice in this file: compared with its first row
        if r["row"].get("source") in twins:
            by[r["row"]["source"]] = journal.row_to_txn(r["row"])
            origins[r["row"]["source"]] = {"file": rec["filename"], "doc": rec["doc"], "on": ""}
    left = [dict(r, status="already_imported", fixed=True) for r in rec.get("left_out", [])]
    folds: dict[str, dict] = {}
    counts = {"new": 0, "check": 0, "there": 0, "covered": 0, "deleted": 0, "other": 0, "added": 0, "skipped": 0}

    def fold(name: str, title: str, r: dict, i: int | None) -> None:
        f = folds.setdefault(name, {"title": title, "rows": [], "left": []})
        f["rows"].append(i) if i is not None else f["left"].append(r)

    for i, r in [*enumerate(rows), *((None, r) for r in left)]:
        try:
            t = journal.row_to_txn(r["row"])
        except (ValueError, ArithmeticError):
            t = None                                            # refused with its own message when it's added
        r["cells"] = _cells(t) if t else {k: str(r["row"].get(k) or "") for k, _, _ in COLUMNS}
        if t and t.kind == Kind.ESPP:                          # its two prices, on a line under the row
            v = fidelity.borrowed_fmv(t)
            r["espp"] = {"known": t.fmv is not None, "from": f"from the RSU vest of {_day(v.isoformat())}, to confirm" if v else "",
                         "fix": _espp_fix(t)}
        r["there"] = []
        for x in (by[s] for s in r.get("match") or [] if s in by):
            o = origins.get(x.source)
            r["there"].append({"source": x.source, "cells": _cells(x), "file": o["file"] if o else "", "doc": o["doc"] if o else "",
                               "on": o["on"] if o else "", "same_file": bool(o and o["doc"] == rec["doc"]), "here": x.source in twins})
        if t and len(r["there"]) == 1:
            r["diff"], r["difference"] = _difference(t, by[r["there"][0]["source"]])
            if r.get("unsure") or r.get("ask"):
                r["difference"] = r["why"]
        same_id = any(x["source"] == r["row"].get("source") for x in r["there"])
        r["fixed"] = r.get("fixed", False) or same_id and not r.get("completes") and not r["row"].get("source") in twins           # the same row can't be added a second time
        r["choices"] = store.choices(r, by) if staged and t and r["status"] in ("already_imported", "possible_duplicate") else []
        if r["status"] == "already_imported" and not r["choices"]:
            r["fixed"] = True
        status = r["status"]
        if not staged:
            result = r.get("result") or ("added" if r["row"].get("source") in rec.get("added", []) else
                                         "already" if status in ("already_imported", "before_opening") else "skipped")
            r["result"] = result
            if result != "already":
                counts[result] += 1
                continue
        elif status == "new" or status == "possible_duplicate" and not r.get("counted"):
            counts["new" if status == "new" else "check"] += 1
            continue
        if status == "before_opening":
            counts["covered"] += 1
            fold("~covered", "covered by your opening balance or earlier history", r, i)
        elif status == "deleted_before" and staged:
            counts["deleted"] += 1
            fold("~deleted", "you deleted earlier: tick to bring back", r, i)
        elif status == "other_security" and staged:
            counts["other"] += 1
            fold("~other", "of securities you don't hold: tick to track their income too", r, i)
        else:
            counts["there"] += 1
            x = r["there"][0] if r["there"] else None
            if r["row"].get("source") in rec.get("took", []):
                year_end = "year-end report" in (r.get("why") or "")
                if year_end or "Schwab's copy" in (r.get("why") or ""):
                    fold("~report" if year_end else "~copy", "already in from " + (
                        "your year-end report" if year_end else "Schwab's copy of your plan history"), r, i)
                else:
                    fold("~there", "already in your transactions", r, i)
            elif x is None:
                fold("~there", "already in your transactions", r, i)
            elif x["same_file"]:
                fold(f"{x['doc']}{x['on']}", f"already in from this same file, imported {x['on']}", r, i)
            elif x["file"]:
                fold(f"{x['doc'] or x['file']}{x['on']}", f"already in from {x['file']}, imported {x['on']}", r, i)
            else:
                hand = x["source"].startswith("manual:")
                acc = x["cells"]["account"]
                fold("~hand" if hand else f"~{acc}", "already in, entered by hand" if hand else
                     f"already in from {acc}" if acc else "already in your transactions", r, i)
    return {"rows": rows, "folds": [folds[k] for k in sorted(folds, key=lambda k: k in ("~covered", "~deleted", "~other"))],
            "counts": counts}

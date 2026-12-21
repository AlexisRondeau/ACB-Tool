"""Quick start: the steps that set up a person's data, and which of them are already done.

Each step ticks itself off from the data: the files imported (by the format the app detected), imports still waiting
for review, share counts checked against the broker, a DRIP choice for every security that pays dividends, and a
backup made after the last import. The brokers chosen are kept in quickstart.json with the data (and in backups).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from ..importers import etrade
from ..models import Kind

# What to import from each broker. needed=False: only some people have it (e.g. Gains & Losses if they sold).
BROKERS = {   # needed: every user of that broker must import it (why: what it gives); others say when they're needed
    "schwab": {"label": "Schwab", "short": "Schwab", "files": [
        {"format": "schwab-eac", "label": "Equity Award Center transaction history (CSV)", "needed": True,
         "why": "your RSU vests and ESPP purchases at market value (your cost)"},
        {"format": "schwab-brokerage", "label": "Brokerage (Individual) transaction history (CSV)", "needed": True,
         "why": "your sales and dividends"}]},
    "fidelity": {"label": "Fidelity NetBenefits", "short": "Fidelity", "files": [
        {"format": "fidelity-netbenefits", "label": "Custom transaction summary (PDF), one per year", "needed": True,
         "why": "your sales"},
        {"format": "fidelity-year-end", "label": "Year-end investment report (PDF), one per year", "needed": True,
         "why": "each ESPP purchase at market value with all shares bought, and RSU vests (listed one by one from 2025)"},
        {"format": "fidelity-rsu-confirmation", "alt": ("fidelity-trade-confirmation", "fidelity-espp-confirmation"),
         "label": "Trade confirmations (PDF)", "needed": False,
         "only_if": "only for a sale's exact fees. Skip the RSU ones if you import Schwab's Equity Awards file: it "
                    "already lists your Fidelity vests (importing both is fine, the copy is left out)"}]},
    "etrade": {"label": "E*TRADE / VMware", "short": "E*TRADE / VMware", "files": [
        {"format": "etrade-benefit-history", "label": "Benefit History (Excel)", "needed": True,
         "alt": "adjustedcostbase.ca", "why": "your ESPP purchases and RSU releases with their values"},
        {"format": "etrade-gains-losses", "label": "Gains & Losses (Excel), one per year", "needed": False,
         "only_if": "only for the years you sold at E*TRADE"},
        {"format": "etrade-merger-statement", "label": "Oct–Nov 2023 statement", "needed": False,
         "only_if": "only if you held VMware shares at the Broadcom merger"},
        {"format": "etrade-trade-confirmation", "label": "Trade confirmations (PDF)", "needed": False,
         "only_if": "only for each sale's exact fees"}]},
    "questrade": {"label": "Questrade", "short": "Questrade", "files": [
        {"format": "questrade-activities", "label": "Account activities (Excel), non-registered accounts", "needed": True,
         "why": "your trades, dividends and tax withheld"}]},
    "other": {"label": "Other broker, by hand or from an opening balance", "short": "Other", "files": []},
}
ORDER = list(BROKERS)


def load(store) -> dict:
    return store._read_json("quickstart.json", {})


def save_brokers(store, brokers: list[str]) -> list[str]:
    data = load(store)
    before = data.get("brokers", [])
    after = [b for b in ORDER if b in brokers]
    data["brokers"] = after
    store._write_json("quickstart.json", data)
    if after != before:
        store.log("quickstart.brokers", before=before, after=after)
    return after


def skip_check(store, on: bool, symbols: list[str]) -> None:
    """Skip (or un-skip) step 4 for the securities held now. A security that appears later asks again."""
    data = load(store)
    if on:
        data["check_skipped"] = {"on": date.today().isoformat(), "symbols": sorted(symbols)}
    else:
        data.pop("check_skipped", None)
    store._write_json("quickstart.json", data)
    store.log("quickstart.skip", step="check", skipped=on, symbols=sorted(symbols) if on else [])


def skip_lock(store, on: bool) -> None:
    """Skip (or un-skip) the optional passphrase-lock step of the browser edition."""
    data = load(store)
    if on:
        data["lock_skipped"] = {"on": date.today().isoformat()}
    else:
        data.pop("lock_skipped", None)
    store._write_json("quickstart.json", data)
    store.log("quickstart.skip", step="lock", skipped=on)


def record_check(store, symbol: str, shares: Decimal) -> None:
    """The broker's share count matched the app's: remember it, so the step stays ticked until the count changes."""
    data = load(store)
    checks = data.setdefault("checks", {})
    if checks.get(symbol, {}).get("shares") == str(shares):
        return
    checks[symbol] = {"shares": str(shares), "on": date.today().isoformat()}
    store._write_json("quickstart.json", data)
    store.log("broker.check", symbol=symbol, shares=str(shares), result="match")


def _file_state(imports: list[dict], fmt: str, alt: str | tuple | None = None) -> dict:
    fmts = {fmt, *(alt if isinstance(alt, tuple) else (alt,))}
    mine = [i for i in imports if i.get("format") in fmts and i.get("status") in ("accepted", "staged")]
    added = [i for i in mine if i["status"] == "accepted"]
    return {"added": len(added), "waiting": len(mine) - len(added),
            "state": "added" if added else "waiting" if mine else "missing"}


def files(store, brokers: list[str] | None = None) -> list[dict]:
    """For each chosen broker, its files and whether each was imported (added, waiting for review, or missing)."""
    imports = store.imports()
    out = []
    for b in brokers if brokers is not None else load(store).get("brokers", []):
        spec = BROKERS.get(b)
        if not spec:
            continue
        spec_files = list(spec["files"])
        if b == "etrade":
            # Benefit History values releases itself; a release confirmation is listed only for a release left without one
            n = sum(1 for t in store.txns() if t.kind == Kind.VEST and etrade.RELEASE_FMV_NOTE in (t.note or ""))
            if n:
                spec_files.insert(1, {"format": "etrade-release-confirmation", "needed": True,
                                      "label": f"Release confirmation (PDF) for the {n} RSU release{'s' if n != 1 else ''} "
                                               "without a value",
                                      "why": "the market value of those releases (your cost)"})
        rows = [dict(f, **_file_state(imports, f["format"], f.get("alt"))) for f in spec_files]
        out.append({"key": b, "label": spec["label"], "files": rows,
                    "done": all(r["state"] != "missing" for r in rows if r["needed"])})
    return out


def steps_left(store, snap_fn, lock: str | None = None) -> tuple[int, int]:
    """(steps left, total) for the side-menu badge. Remembered until a file the guide reads changes (or the day
    changes, for the backup reminder, or the passphrase lock is turned on or off), so most pages don't recompute the
    holdings for it. snap_fn gives the snapshot when it is needed."""
    stamp = (store._stamp("journal.csv", "imports.json", "quickstart.json", "drip.json", "meta.json", "settings.toml"),
             date.today(), lock)
    cached = getattr(store, "_qs_left_cache", None)
    if cached and cached[0] == stamp:
        return cached[1]
    st = status(store, snap_fn(), lock)
    out = (st["total"] - st["done"], st["total"])
    store._qs_left_cache = (stamp, out)
    return out


def status(store, snap, lock: str | None = None) -> dict:
    """lock: "on" or "off" in the browser edition (whether its passphrase lock is on, which only the page knows),
    None in the server edition, which has no such step."""
    data = load(store)
    brokers = data.get("brokers", [])
    has_txns = bool(snap.txns)
    per_broker = files(store, brokers)
    if "other" in brokers:                         # nothing to download: done once anything is in the app
        for b in per_broker:
            if b["key"] == "other":
                b["done"] = has_txns
    pending = store.pending_imports()
    accepted = [i for i in store.imports() if i.get("status") == "accepted"]

    held = sorted(s for s, r in snap.results.items() if r.shares)
    checks = data.get("checks", {})
    skipped = data.get("check_skipped") or {}
    skipped_syms = set(skipped.get("symbols", []))
    check_rows = []
    for s in held:
        c = checks.get(s)
        ok = bool(c) and Decimal(c["shares"]) == snap.results[s].shares
        check_rows.append({"symbol": s, "shares": snap.results[s].shares, "ok": ok, "skipped": not ok and s in skipped_syms,
                           "stale": bool(c) and not ok, "on": c["on"] if c else None})

    plans = store.drip()
    payers = sorted({t.symbol for t in snap.txns if t.kind in (Kind.DIVIDEND, Kind.DRIP)})
    drip_rows = [{"symbol": s, "set": s in plans} for s in payers]

    last_backup = store.last_backup()
    backup_ok = bool(last_backup) and store.backup_warning() is None

    steps = [
        {"key": "brokers", "title": "Choose your brokers", "done": bool(brokers)},
        {"key": "files", "title": "Download and import your files",
         "done": bool(brokers) and bool(per_broker) and all(b["done"] for b in per_broker)},
        {"key": "review", "title": "Review and accept what was read",
         "done": not pending and (bool(accepted) or has_txns)},
        {"key": "check", "title": "Check your share count against your broker",
         "done": has_txns and all(r["ok"] or r["skipped"] for r in check_rows),
         "skipped": has_txns and any(r["skipped"] for r in check_rows)
                    and all(r["ok"] or r["skipped"] for r in check_rows),
         "skipped_on": skipped.get("on"), "skippable": has_txns and bool(held),
         "asks_again": bool(skipped_syms) and any(not r["ok"] and not r["skipped"] for r in check_rows)},
        {"key": "drip", "title": "Say whether dividends are reinvested (DRIP)",
         "done": has_txns and all(r["set"] for r in drip_rows)},
        {"key": "backup", "title": "Download a backup", "done": has_txns and backup_ok},
    ]
    if lock is not None:                           # browser edition: optional, so it can be skipped
        lock_skipped = data.get("lock_skipped")
        steps.append({"key": "lock", "title": "Protect your data with a passphrase (optional)", "on": lock == "on",
                      "done": lock == "on" or bool(lock_skipped), "skipped": lock != "on" and bool(lock_skipped),
                      "skipped_on": (lock_skipped or {}).get("on")})
    n_done = sum(s["done"] for s in steps)
    current = next((s["key"] for s in steps if not s["done"]), None)
    return {"brokers": brokers, "broker_files": per_broker, "pending": pending, "checks": check_rows,
            "drip": drip_rows, "last_backup": last_backup, "steps": steps, "done": n_done, "total": len(steps),
            "complete": n_done == len(steps), "current": current, "choices": BROKERS,
            "by": {s["key"]: s for s in steps}}

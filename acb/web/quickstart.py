"""Quick start: the steps that set up a person's data, and which of them are already done.

Each step ticks itself off from the data: the files imported (by the format the app detected), imports still waiting
for review, share counts checked against the broker, a DRIP choice for every security that pays dividends, and a
backup made after the last import. The brokers chosen are kept in quickstart.json with the data (and in backups).
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal

from .. import dedupe, deposits
from ..importers import etrade, fidelity
from ..models import Kind

# For each broker, its files: what each one gives (why), where to click (path), and for a file that only some people
# need, when (only_if). yearly: one file per year ("gaps": a year without one is worth asking about).
# In the order most people had them, oldest first: the tabs, the guide and the files to review follow it.
BROKERS = {
    "etrade": {"label": "E*TRADE / VMware", "short": "E*TRADE / VMware", "login": "Log in at etrade.com.", "files": [
        {"format": "etrade-benefit-history", "label": "Benefit History", "type": "Excel", "needed": True,
         "alt": "adjustedcostbase.ca", "why": "ESPP purchases and RSU vests",
         "path": ["Stock Plan", "My Account", "Benefit History", "Download Expanded"]},
        {"format": "etrade-gains-losses", "label": "Gains & Losses", "type": "Excel", "needed": False, "yearly": True,
         "only_if": "you sold shares at E*TRADE: one file for each year with a sale",
         "path": ["Stock Plan", "My Account", "Gains & Losses", "pick a year", "Download Expanded"]},
        {"format": "etrade-merger-statement", "label": "October–November 2023 statement", "type": "PDF", "needed": False,
         "only_if": "you held VMware shares on Nov 22, 2023 (Broadcom merger)", "path": ["Documents", "Statements"]},
        {"format": "etrade-trade-confirmation", "label": "Trade confirmations", "type": "PDF", "needed": False,
         "only_if": "you want the exact commission and fees of each sale", "path": ["Documents", "Confirmations"]}]},
    "fidelity": {"label": "Fidelity NetBenefits", "short": "Fidelity", "login": "Log in at netbenefits.com, then open Stock plans.",
                 "files": [
        {"format": "fidelity-netbenefits", "label": "Custom transaction summary", "type": "PDF", "needed": True,
         "yearly": True, "gaps": True, "none": "skip it if you sold nothing that year", "why": "sales",
         "path": ["Statements & records", "Custom transaction summary", "pick a year", "View transactions", "save as PDF"]},
        {"format": "fidelity-year-end", "label": "Year-end investment report", "type": "PDF", "needed": True,
         "yearly": True, "gaps": True, "none": "skip it if you had no shares there that year",
         "why": "ESPP purchases, and RSU vests from 2025",
         "path": ["Statements & records", "Year-end investment report", "save as PDF"]},
        {"format": "fidelity-rsu-confirmation", "alt": ("fidelity-trade-confirmation", "fidelity-espp-confirmation"),
         "label": "Trade confirmations", "type": "PDF", "needed": False, "confirms": "schwab-eac",
         "only_if": "you have no Schwab Equity Awards file, for RSU vests before 2025 or since your last year-end report",
         "path": ["Statements & records", "Trade confirmations", "save each one as PDF"]}]},
    "schwab": {"label": "Schwab", "short": "Schwab", "login": "Log in at schwab.com. Export each account separately.", "files": [
        {"format": "schwab-eac", "label": "Equity Awards history", "type": "CSV", "needed": True,
         "why": "RSU vests and ESPP purchases",
         "path": ["Accounts", "Transaction History", "account Equity Award Center", "widest date range", "Export"]},
        {"format": "schwab-brokerage", "label": "Individual account history", "type": "CSV", "needed": True,
         "why": "sales and dividends",
         "path": ["Accounts", "Transaction History", "account Individual", "widest date range", "Export"]}]},
    "questrade": {"label": "Questrade", "short": "Questrade", "login": "Log in at questrade.com.", "files": [
        {"format": "questrade-activities", "label": "Account activity", "type": "Excel", "needed": True,
         "why": "trades, dividends and tax withheld",
         "path": ["Reports", "Account activity", "non-registered account", "widest date range", "Export to Excel"]}]},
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


def _formats(f: dict) -> set[str]:
    alt = f.get("alt") or ()
    return {f["format"], *(alt if isinstance(alt, tuple) else (alt,))}


def _file_state(imports: list[dict], f: dict) -> dict:
    mine = [i for i in imports if i.get("format") in _formats(f) and i.get("status") in ("accepted", "staged")]
    added = [i for i in mine if i["status"] == "accepted"]
    staged = sorted((i for i in mine if i["status"] == "staged"), key=lambda i: i["created"], reverse=True)
    return {"added": len(added), "waiting": len(staged), "waiting_id": staged[0]["id"] if staged else "",
            "state": "added" if added else "waiting" if mine else "missing"}


_YEAR = re.compile(r"(?<!\d)20[0-3]\d(?!\d)")


def years_of(fmt: str, rows: list[dict], text: str, filename: str) -> list[int]:
    """The year(s) a file is about: a year-end report says so; otherwise the years of its sales (a yearly report also
    rebuilds purchases of earlier years), then of its latest row, then the year in its name. [] when nothing tells."""
    if fmt == "fidelity-year-end" and (y := fidelity.year_end_year(text)):
        return [y]
    rows = [r.get("row", r) for r in rows]
    dated = [(r.get("kind"), int(str(r["date"])[:4])) for r in rows if str(r.get("date", ""))[:4].isdigit()]
    if fmt in ("fidelity-netbenefits", "etrade-gains-losses"):
        found = {y for k, y in dated if k == "SELL"}
        if found:
            return sorted(found)
    elif dated:
        return [max(y for _, y in dated)]
    return sorted({int(y) for y in _YEAR.findall(filename)})[-1:]


def _import_years(store, rec: dict) -> list[int]:
    """years_of an import; one made before the year was recorded is read once from its stored rows."""
    if "years" in rec:
        return rec["years"]
    cache = store.__dict__.setdefault("_import_years_cache", {})
    if rec["id"] not in cache:
        full = store._read_json(f"staging/{rec['id']}.json", {})
        cache[rec["id"]] = years_of(rec.get("format") or "", full.get("rows", []), full.get("text", ""), rec["filename"])
    return cache[rec["id"]]


def _year_gaps(store, imports: list[dict], specs: list[dict], rows: list[dict]) -> None:
    """For the yearly files of a broker: the years that are in, and those that seem to be missing between the first
    and the last year seen in any of them (this year's year-end report doesn't exist yet)."""
    live = [i for i in imports if i.get("status") in ("accepted", "staged")]
    have, unknown, added = {}, set(), {}
    for f in specs:
        if f.get("yearly"):
            have[f["format"]] = set()
            for i in live:
                if i.get("format") in _formats(f):
                    ys = _import_years(store, i)
                    have[f["format"]].update(ys)
                    if i["status"] == "accepted":
                        added.setdefault(f["format"], set()).update(ys)
                    if not ys:
                        unknown.add(f["format"])
    span = set().union(*(have[f["format"]] for f in specs if f.get("gaps"))) if have else set()
    for r in rows:
        fmt = r["format"]
        if fmt not in have:
            continue
        r["years"] = sorted(have[fmt])
        r["waiting_years"] = sorted(have[fmt] - added.get(fmt, set()))
        r["waiting_ids"] = {y: i["id"] for i in sorted(imports, key=lambda i: i["created"]) for y in _import_years(store, i)
                            if i.get("format") in _formats(r) and i.get("status") == "staged"}
        if r.get("gaps") and have[fmt] and fmt not in unknown:
            last = min(max(span), date.today().year - 1) if fmt == "fidelity-year-end" else max(span)
            r["gap_years"] = [y for y in range(min(span), last + 1) if y not in have[fmt]]


def _vests_to_confirm(store, r: dict, reports: list[int]) -> None:
    """Fidelity's own documents have priority over Schwab's copy of the plan history, whose date can be off: the trade
    confirmations are recommended for the vests that still use the copy. r["left"]: [(day, vests of that day, link to the
    vests counted around that day)], with those left out of Schwab's file that Fidelity's files don't have. Not those of a year whose year-end report lists them (2025 on): that report is asked for already."""
    from . import services                        # (it imports the store, which imports this file)
    txns = store.txns()
    old = deposits.from_before_schwab(txns)
    if old is None:                               # no way to tell which vests are Schwab's own
        r["only_if"] = ("you had RSU vests at Fidelity before 2025. Schwab's file lists them too, but its dates can be a day or "
                        "two off")
        return
    chosen = set(store._read_json("meta.json", {}).get("vests_from_schwab", []))
    missing = store.fidelity_vests(txns)["missing"]                # left out of Schwab's file: not counted yet
    # (a vest fully withheld for tax put no share in the account: its date changes nothing)
    copies = [t for t in old if deposits.received(t) > 0 and t.date > deposits.etrade_until(txns)
              and dedupe.award_key(t) not in chosen
              and not (2025 <= t.date.year < date.today().year and t.date.year not in reports)]
    copies += missing
    days = Counter(t.date for t in copies)
    vests = [t for t in txns if t.kind == Kind.VEST]
    r["left"] = []
    for day, n in sorted(days.items()):
        symbols = {t.symbol for t in copies if t.date == day}
        near = [t for t in vests if t.symbol in symbols and abs((t.date - day).days) <= deposits.DAYS]
        r["left"].append((day, n, services.rows_link(near, view="rows", kind="VEST") if near else ""))
    r["not_counted"] = len(missing)
    r["skip"] = not days and r["state"] == "missing"
    r["complete"] = r["complete"] and not days


def files(store, brokers: list[str] | None = None) -> list[dict]:
    """For each chosen broker, its files and whether each was imported (added, waiting for review, or missing)."""
    imports = store.imports()
    out = []
    for b in sorted(load(store).get("brokers", []) if brokers is None else brokers, key=lambda b: ORDER.index(b) if b in ORDER else 99):
        spec = BROKERS.get(b)
        if not spec:
            continue
        spec_files = list(spec["files"])
        if b == "etrade":
            # Benefit History values releases itself; a release confirmation is listed only for a release left without one
            n = sum(1 for t in store.txns() if t.kind == Kind.VEST and etrade.RELEASE_FMV_NOTE in (t.note or ""))
            if n:
                spec_files.insert(1, {"format": "etrade-release-confirmation", "needed": True,
                                      "label": f"Release confirmation for the {n} RSU release{'s' if n != 1 else ''} without a value",
                                      "type": "PDF", "why": "the market value of those releases",
                                      "path": ["Documents", "Confirmations"]})
        rows = [dict(f, **_file_state(imports, f)) for f in spec_files]
        _year_gaps(store, imports, spec_files, rows)
        for r in rows:
            r["complete"] = r["state"] == "added" and not r["waiting"] and not r.get("gap_years")
            if r.get("confirms") and any(i.get("format") == r["confirms"] and i.get("status") == "accepted" for i in imports):
                _vests_to_confirm(store, r, next(x for x in rows if x["format"] == "fidelity-year-end").get("years", []))
        out.append({"key": b, "label": spec["label"], "short": spec["short"], "login": spec.get("login", ""), "files": rows,
                    "done": all(r["state"] != "missing" for r in rows if r["needed"])})
    return out


_GROUPS = [(b["short"], set().union(*(_formats(f) for f in b["files"])) - {"adjustedcostbase.ca"})
           for b in BROKERS.values() if b["files"]]
_GROUPS[ORDER.index("etrade")][1].add("etrade-release-confirmation")
_GROUPS += [("TD Direct Investing", {"td-statement"}), ("AdjustedCostBase.ca", {"adjustedcostbase.ca"})]
_KINDS = {f["format"]: f["label"] for b in BROKERS.values() for f in b["files"]} | {
    "fidelity-rsu-confirmation": "RSU confirmation", "fidelity-trade-confirmation": "Sale confirmation",
    "fidelity-espp-confirmation": "ESPP confirmation", "etrade-release-confirmation": "Release confirmation",
    "etrade-trade-confirmation": "Trade confirmation", "td-statement": "Monthly statement",
    "adjustedcostbase.ca": "Export", "pdf-text": "PDF", "image": "Image"}


def import_groups(store) -> tuple[list[dict], list[dict]]:
    """The imports to review, and the others per broker. Both by broker, then newest year, then newest upload."""
    def group(i):
        return next((n for n, (_, fmts) in enumerate(_GROUPS) if i.get("format") in fmts), len(_GROUPS))
    recs = [dict(i, kind=_KINDS.get(i.get("format"), "Other"), years=_import_years(store, i),
                 details=bool(i.get("proposed") or i.get("left")) and (store.root / "staging" / f"{i['id']}.json").exists()) for i in store.imports()]
    recs.sort(key=lambda i: i["created"], reverse=True)
    recs.sort(key=lambda i: (group(i), -max(i["years"], default=0)))
    names = [n for n, _ in _GROUPS] + ["Other files"]
    done = [i for i in recs if i["status"] != "staged"]
    return ([i for i in recs if i["status"] == "staged"],
            [{"label": names[g], "files": [i for i in done if group(i) == g]} for g in sorted({group(i) for i in done})])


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
        {"key": "brokers", "title": "Choose your province and brokers", "done": bool(brokers)},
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

# ACB Tracker

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20me%20a%20coffee-support%20this%20project-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/alexisrondeau)

Tracks the adjusted cost base (ACB) and capital gains of shares in Canadian **non-registered** accounts,
following federal and Quebec rules: average cost in CAD, Bank of Canada FX, RSU vests (sell-to-cover or
net withholding), ESPP, dividends and foreign withholding, superficial losses, ROC, splits.

> Not tax advice. Check the results against your slips and with an accountant. See `SPEC.md` for the rules.

Everything runs locally. Your files stay on your machine; the only network call fetches public Bank of
Canada exchange rates.

## Browser edition: nothing to install

Open the published page (GitHub Pages) in Chrome, Edge, Firefox or Safari, on a computer or a phone. The whole
app runs **inside the browser** (Python via [Pyodide](https://pyodide.org)): there is no server and your data
never leaves your device. It's stored in the browser's own storage, so:

- use **Settings → Backup → Download backup** regularly, and to move to another computer or browser
  (**Restore from a backup** there);
- clearing your browser's site data erases it (the app reminds you when your last backup is over 30 days old).

The first visit downloads about 16 MB of program files (then cached). Everything, including Python itself, is bundled with the site: no CDN or PyPI at run time, so content blockers and work networks don't break it. A **demo portfolio** with fictional data
lets people try everything before importing their own files. PDF summaries open as a printable page: use the
browser's *Save as PDF*.

Build it yourself: `python3 scripts/build_web.py` writes the static site to `web/dist/` (serve that folder with
any static web server). The GitHub workflow in `.github/workflows/pages.yml` tests and publishes it automatically
once Pages is enabled and the repository variable `PAGES_ENABLED` is `true`.

## Web app (recommended)

```bash
python3 -m acb.web            # then open http://localhost:8765
```

- **Import**: drop Schwab / AdjustedCostBase.ca CSVs, text PDFs or screenshots. Every file is stored unchanged
  (SHA-256 fingerprint) and rows wait on a review screen, shown next to the source, before anything is added.
  Re-imports and history you already have are skipped automatically.
- **Transactions**: add / edit / delete with hints per type; every change asks for a reason and is kept in an
  append-only change log with before/after values. Attach supporting documents to any transaction.
- **Dashboard**: holdings, ACB/share and shares over time, realized gains and estimated tax by year,
  tax-year checklist (what to fix before sending to your accountant), import history.
- **Tax year page → export**: PDF summary, Excel workbook (Schedule 3/G sales, full ACB ledger with each FX rate
  and its Bank of Canada date, dividends & foreign tax, transactions, document index, change log, method notes),
  or a zip **audit package** with all of that plus the original documents.

Screenshot OCR is not enabled (images are stored as evidence; enter the rows by hand beside them).

### Demo mode: present the tool without sharing your data

```bash
python3 -m acb.web --demo --port 8766     # fictional portfolio in demo-data/, http://localhost:8766
python3 -m acb.web --demo --regenerate    # start the demo over (e.g. after playing with it)
```

Demo mode never reads `data/`. It runs on a generated portfolio of made-up securities: **ACMX** (US tech
employer with RSUs: sell-to-cover then withholding, ESPP with lookback, a 10:1 split, dividends with 15% US
withholding), **MPLB** (Canadian bank, eligible dividends, DRIP) and **NRTH** (Canadian ETF with return of capital
and a phantom distribution). It includes transfers between accounts, a superficial loss and s.47(3)
designated sales. Every page shows a **DEMO MODE** banner, and exports are named `DEMO_…` and watermarked.
Colleagues can try importing, editing and exporting freely.

![Dashboard (demo data)](docs/screenshots/1-dashboard.png)

More screenshots in [`docs/screenshots/`](docs/screenshots/) (regenerate with `scripts/demo_screenshots.py`;
it refuses to run unless the app is in demo mode).

## Command line

## Quick start

```bash
pip install -e .            # or: python -m acb ...
acb import ~/Downloads/EquityAwardsCenter_Transactions_*.csv ~/Downloads/Individual_*_Transactions_*.csv
acb holdings
acb ledger XYZ --csv xyz_ledger.csv
acb gains --year 2026
acb income --year 2026
acb --designate-47-3 gains --year 2026    # compare with the s.47(3) employee-share designation
```

Import **both** Schwab exports: the Equity Award Center file holds the vest values (your cost), and the
brokerage file holds the sales. Share deposits between them are treated as transfers, so nothing is
counted twice.

## Missing history?

If you don't have every transaction since your first share, add an `OPENING` row to `data/journal.csv`
with the shares and total ACB on a given date (e.g. from an accountant or last year's records):

```csv
date,kind,symbol,qty,price,fees,amount,currency,fx,account,lot,sell_to_cover_qty,dividend_type,source,note
2025-12-31,OPENING,XYZ,100,,,25000,CAD,,,,,,manual-1,ACB from 2025 records
```

## Coming from AdjustedCostBase.ca?

`acb import AdjustedCostBase.ca.<Name>.<date>.csv` imports that site's export (amounts stay in CAD with
your original FX rates), so you can compare its numbers with the tool's or use it as history before your
broker exports start. Use the site's balance on a given date as an `OPENING` row, then import broker files from that date on.

## Journal

`data/journal.csv` is the single source of truth. Open it in Excel to review or correct anything. Use the
`fx` column to override a rate. Re-importing a file never creates duplicates.

## Tests

```bash
python -m pytest                                  # unit and web tests
python -m playwright install chromium             # once
python scripts/e2e.py                             # both editions in a real browser
```

GitHub runs both on every push (`.github/workflows/pages.yml`); screenshots from the browser test are kept
with each run.

## Security (server edition)

- **Run it on your own computer** (`python3 -m acb.web`): it only answers this computer, no password needed.
- **On your home network** (`--host 0.0.0.0`): a password is required (`ACB_PASSWORD`; use 12+ characters).
  Wrong guesses are limited to 5 per 15 minutes. The password travels unencrypted on the network, so for
  access away from home use HTTPS, e.g. [Tailscale](https://tailscale.com) `tailscale serve 8765`.
- The app only answers when reached by IP address, `localhost` or a `*.local` name. If you use another name
  (e.g. `mynas` or a Tailscale name), list it: `ACB_ALLOWED_HOSTS=mynas,mynas.tail1234.ts.net`.
- Changes are only accepted from the app's own pages (protection against other websites sending commands),
  uploaded documents are never run as web pages, and financial pages aren't kept in the browser cache.

## Versions and release notes

The app shows its version (date of the last change + commit code) and when it was updated, in every page's footer
and in **Settings → About**. When you publish a change users should know about, add a plain-language entry at the
top of `acb/web/whatsnew.json`: each user sees it once, as a "What's new" banner.

## Privacy when contributing

Your data lives in `data/` (and `private_samples/`, `demo-data/`), which git ignores. After cloning, enable the
safety hook that refuses commits containing private files:

```bash
git config core.hooksPath scripts/git-hooks
```

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): free for personal and other noncommercial use, including
changes and sharing with this license attached. Selling it or using it in a commercial product or service
needs the author's permission.

Required Notice: Copyright (c) 2026 AlexisRondeau (https://github.com/AlexisRondeau)

## Support

If this tool saves you time (or an accountant's bill), you can support its development:
**[☕ Buy me a coffee](https://buymeacoffee.com/alexisrondeau)**. Thank you!

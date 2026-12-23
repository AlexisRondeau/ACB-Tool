# ACB Tracker

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20me%20a%20coffee-support%20this%20project-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/alexisrondeau)

Tracks the **adjusted cost base (ACB)** and **capital gains** of shares held in Canadian **non-registered** accounts:
RSUs, ESPP, stocks and ETFs, in Canadian or US dollars. Drop in your broker's files, and it works out your numbers and
explains each one.

### ➡️ [Open the app](https://alexisrondeau.github.io/ACB-Tool/): free, nothing to install, no account

Your files and numbers stay on your device. To look around first, choose **Or explore with demo data** on the welcome screen.

> **Not tax advice.** Check the results against your slips and with an accountant. [`SPEC.md`](SPEC.md) lists the rules
> used and the points to confirm.

![Dashboard with fictional demo data](docs/screenshots/1-dashboard.png)

**On this page:** [Get started](#get-started) · [Supported brokers](#supported-brokers) · [What it does](#what-it-does) ·
[Your data and backups](#your-data-and-backups) · [Run it on your computer](#run-it-on-your-computer) ·
[Command line](#command-line) · [For contributors](#for-contributors) · [License](#license)

## Get started

1. [Open the app](https://alexisrondeau.github.io/ACB-Tool/) in Chrome, Edge, Firefox or Safari, on a computer or a phone.
2. Follow **Quick start** in the menu. Pick your province and brokers, and it shows which files to download and where to
   click on each broker's site.
3. Drop the files in and review what was read. No new transaction is added until you accept it.
4. Compare the share count with your broker's. If they match, your history is complete.
5. Download a backup.

**Missing your older history?** Choose **Start from a known ACB**: enter your shares and their total cost on a date, then
import your files from that date on.

![Quick start guide](docs/screenshots/2-quick-start.png)

## Supported brokers

| Broker | Files | What they give |
|---|---|---|
| **Schwab** | Equity Awards history (CSV) | RSU vests, ESPP purchases |
| | Individual account history (CSV) | Sales, dividends |
| **Fidelity NetBenefits** | Custom transaction summary (PDF) | Sales |
| | Year-end investment report (PDF) | ESPP purchases, and RSU vests from 2025 |
| | Trade confirmations (PDF) | RSU vests, ESPP purchases, sales with exact fees |
| **E\*TRADE** | Benefit History (Excel) | RSU vests, ESPP purchases |
| | Gains & Losses (Excel) | Sales |
| | Trade confirmations (PDF) | Exact price and fees |
| **Questrade** | Account activity (Excel) | Trades, dividends, tax withheld (registered accounts are skipped) |
| **TD Direct Investing** | Monthly statement (PDF) | Trades, dividends, tax withheld |
| **AdjustedCostBase.ca** | Export (CSV) | Your history there, to import or to compare |

**Another broker?** The app proposes transactions from most text PDFs, for you to check line by line. You can also type them
in. Screenshots and scans are kept as proof but aren't read.

You can import the same file twice, or files that overlap: duplicates are skipped or shown to you side by side.

## What it does

**Calculations**

- Average cost in Canadian dollars, pooled across all your non-registered accounts, as the Canadian rules require.
- Bank of Canada exchange rate for each transaction, with the rate and its date shown on every line.
- RSU vests (shares withheld or sold to cover tax), ESPP purchases, dividends and US tax withheld, reinvested dividends
  (DRIP), return of capital, and stock splits.
- Superficial losses, found and added back to your ACB automatically.
- Optional s.47(3) / s.7(1.31) designation for shares sold within 30 days of a vest.
- VMware → Broadcom merger (November 2023): a page records the cash and share parts from your E\*TRADE statement.

**Checks**

- **Data health check:** missing history, duplicates, shares without a cost and prices that look wrong, most with a button
  to fix them.
- **Check vs broker:** compares your share count with your broker's.
- **Compare with AdjustedCostBase.ca:** row by row, with the reason for each difference.

**Decisions and taxes**

- **What if I sell?** Estimates the gain and tax of a sale today, and warns you if a loss would be denied.
- **Tax years:** a checklist before you file and a reminder about form T1135. Mark a year as filed, and the app tells you if
  its numbers change later.
- **Your province:** sets the tax rate used for estimates (the top rate, which you can change) and the forms named:
  Schedule 3 everywhere, plus Schedule G in Québec.

![What if I sell? with fictional demo data](docs/screenshots/7-what-if.png)

**For your accountant**

- **Tax year page:** a PDF summary, an Excel workbook (sales, full ACB ledger, dividends, documents, change log), or an
  **audit package** (zip) that adds your original files.
- **Transactions page:** export to Excel or CSV, with the filters you've set.
- **Change log:** every change, in plain words, with its before and after values.

![Tax year page with fictional demo data](docs/screenshots/5-tax-year.png)

More images: [import](docs/screenshots/3-import.png) · [transactions](docs/screenshots/4-transactions.png) ·
[ACB ledger](docs/screenshots/6-ledger.png) · [dark mode](docs/screenshots/8-dashboard-dark.png)

**What it doesn't do:** registered accounts (TFSA, RRSP, FHSA), options, bonds, crypto, or filing your return.

## Your data and backups

- **Nothing is uploaded.** The whole app runs inside your browser. The only outside request is for public Bank of Canada
  exchange rates.
- **Your data lives only in that browser.** Clearing the browser's site data erases it, so download a backup after each
  import: **Settings → Backup → Download encrypted backup**.
- **Backups are encrypted** with a passphrase you choose. To move to another computer or browser, use **Restore from a
  backup** there.
- **On a shared computer,** turn on the **Passphrase lock** in Settings. The app then asks for your passphrase each time it
  opens.
- **A forgotten passphrase can't be recovered.** Keep it somewhere safe.
- **Showing your screen?** **Hide amounts** in the menu hides amounts, share counts and account numbers.

## Run it on your computer

Most people don't need this: the [online app](https://alexisrondeau.github.io/ACB-Tool/) does the same job. This edition
keeps your data in a folder instead of a browser. It needs Python 3.11 or newer.

```bash
git clone https://github.com/AlexisRondeau/ACB-Tool.git
cd ACB-Tool
pip install -e ".[web]"
python3 -m acb.web            # then open http://localhost:8765
```

PDF summaries also need the Pango library (on Ubuntu: `sudo apt-get install libpango-1.0-0 libpangoft2-1.0-0`).

Your data is in the `data/` folder. `data/journal.csv` holds every transaction and can be opened in Excel.

### Demo mode

```bash
python3 -m acb.web --demo --port 8766     # fictional portfolio, http://localhost:8766
python3 -m acb.web --demo --regenerate    # start the demo over
```

Demo mode never reads `data/`. It uses three made-up securities: **ACMX** (a US employer with RSUs, ESPP, a 10-for-1 split
and dividends), **MPLB** (a Canadian bank with a DRIP) and **NRTH** (a Canadian ETF with return of capital). Every page shows
a **DEMO MODE** banner, and exports are named `DEMO_…`.

### Security

- **Run it on your own computer** (`python3 -m acb.web`): it only answers this computer, no password needed.
- **On your home network** (`--host 0.0.0.0`): a password is required (`ACB_PASSWORD`; use 12+ characters).
  Wrong guesses are limited to 5 per 15 minutes. The password travels unencrypted on the network, so for
  access away from home use HTTPS, e.g. [Tailscale](https://tailscale.com) `tailscale serve 8765`.
- The app only answers when reached by IP address, `localhost` or a `*.local` name. If you use another name
  (e.g. `mynas` or a Tailscale name), list it: `ACB_ALLOWED_HOSTS=mynas,mynas.tail1234.ts.net`.
- Changes are only accepted from the app's own pages (protection against other websites sending commands),
  uploaded documents are never run as web pages, and financial pages aren't kept in the browser cache.

## Command line

The command line reads Schwab and AdjustedCostBase.ca files only. For the other brokers, import in the app: both use the same
`data/journal.csv`.

```bash
acb import EquityAwardsCenter_Transactions_*.csv Individual_*_Transactions_*.csv
acb holdings
acb ledger XYZ --csv xyz_ledger.csv
acb gains --year 2026
acb income --year 2026
acb --designate-47-3 gains --year 2026    # compare with the s.47(3) designation
```

Import **both** Schwab files: one has the vest values (your cost), the other has the sales.

To start from a known ACB, add an `OPENING` row to `data/journal.csv`:

```csv
date,kind,symbol,qty,price,fees,amount,currency,fx,account,lot,sell_to_cover_qty,dividend_type,source,note
2025-12-31,OPENING,XYZ,100,,,25000,CAD,,,,,,manual-1,ACB from 2025 records
```

## For contributors

**Privacy first.** Never commit real broker files or real figures, not even in tests, examples or commit messages. Git
ignores `data/`, `demo-data/` and `private_samples/`. After cloning, also turn on the hook that refuses private files:

```bash
git config core.hooksPath scripts/git-hooks
```

**Tests**

```bash
pip install -e ".[web,dev]"
python -m pytest                                  # unit and web tests
python -m playwright install chromium             # once
python scripts/e2e.py                             # both editions in a real browser
```

GitHub runs both on every push to `main`.

**Publishing.** `python3 scripts/build_web.py` builds the online app into `web/dist/`. Python (through
[Pyodide](https://pyodide.org)) and every library are bundled with the site, so nothing else is downloaded while it runs,
except exchange rates. After the tests pass on `main`, `.github/workflows/pages.yml` publishes it to GitHub Pages, if Pages is
enabled and the repository variable `PAGES_ENABLED` is `true`.

**Release notes.** When users should know about a change, add a plain-language entry at the top of `acb/web/whatsnew.json`.
Each user sees it once, as a "What's new" banner.

**Screenshots.** Run the app in demo mode, then `python3 scripts/demo_screenshots.py`. It refuses to run on real data.

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): free for personal and other noncommercial use, including
changes and sharing with this license attached. Selling it or using it in a commercial product or service
needs the author's permission.

Required Notice: Copyright (c) 2026 AlexisRondeau (https://github.com/AlexisRondeau)

## Support

If this tool saves you time (or an accountant's bill), you can support its development:
**[☕ Buy me a coffee](https://buymeacoffee.com/alexisrondeau)**. Thank you!

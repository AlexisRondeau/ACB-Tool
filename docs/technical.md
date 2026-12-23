# Technical guide

For running the app on your own computer, using the command line, or contributing. To just use the app,
[open it online](https://alexisrondeau.github.io/ACB-Tool/) and see the [README](../README.md).

**On this page:** [Run it on your computer](#run-it-on-your-computer) · [Command line](#command-line) ·
[For contributors](#for-contributors)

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

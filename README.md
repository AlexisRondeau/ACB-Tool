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

## Get started

1. [Open the app](https://alexisrondeau.github.io/ACB-Tool/) in Chrome, Edge, Firefox or Safari, on a computer or a phone.
2. Follow **Quick start** in the menu. Pick your province and brokers, and it shows which files to download and where to
   click on each broker's site.
3. Drop the files in and review what was read. No new transaction is added until you accept it.
4. Compare the share count with your broker's. If they match, your history is complete.
5. Download a backup.

**Missing your older history?** Choose **Start from a known ACB**: enter your shares and their total cost on a date, then
import your files from that date on.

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
| | October–November 2023 statement (PDF) | VMware → Broadcom merger |
| | Trade confirmations (PDF) | Exact price and fees |
| **Questrade** | Account activity (Excel) | Trades, dividends, tax withheld (registered accounts are skipped) |
| **TD Direct Investing** | Monthly statement (PDF) | Trades, dividends, tax withheld |
| **AdjustedCostBase.ca** | Export (CSV) | Your history there, to import or to compare |

**Another broker?** The app proposes transactions from most text PDFs, for you to check line by line. You can also type them
in. Screenshots and scans are kept as proof but aren't read.

You can import the same file twice, or files that overlap: duplicates are skipped or shown to you side by side.

## What it does

- **Calculates your ACB and gains** in Canadian dollars across all your non-registered accounts, with the Bank of Canada rate
  shown for each transaction.
- **Handles employee shares:** RSU vests, shares withheld or sold for tax, ESPP purchases, and the VMware → Broadcom merger.
- **Handles the rest:** dividends, DRIP, return of capital, stock splits and superficial losses.
- **Checks your data:** finds missing history and duplicates, and compares with your broker or AdjustedCostBase.ca.
- **Answers "What if I sell?"** with the estimated gain and tax for your province.
- **Prepares your tax year:** a checklist, a T1135 reminder, and PDF, Excel or zip files for your accountant.

It doesn't cover registered accounts (TFSA, RRSP, FHSA), options, bonds or crypto, and it doesn't file your return.

More images, all with fictional data: [quick start](docs/screenshots/2-quick-start.png) ·
[import](docs/screenshots/3-import.png) · [transactions](docs/screenshots/4-transactions.png) ·
[tax year](docs/screenshots/5-tax-year.png) · [ledger](docs/screenshots/6-ledger.png) ·
[what if I sell](docs/screenshots/7-what-if.png) · [dark mode](docs/screenshots/8-dashboard-dark.png)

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

## Run it yourself or contribute

See the [technical guide](docs/technical.md): installing it on your computer, the command line, tests and publishing.

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): free for personal and other noncommercial use, including
changes and sharing with this license attached. Selling it or using it in a commercial product or service
needs the author's permission.

Required Notice: Copyright (c) 2026 AlexisRondeau (https://github.com/AlexisRondeau)

## Support

If this tool saves you time (or an accountant's bill), you can support its development:
**[☕ Buy me a coffee](https://buymeacoffee.com/alexisrondeau)**. Thank you!

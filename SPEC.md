# ACB Tracker: rules and scope (updated December 2026)

What the app calculates and how, for shares held in **non-registered** accounts under Canadian tax rules.
The [README](README.md) explains how to use it.

> Not tax advice. Rules below reflect our understanding as of 2026; items marked
> **[verify]** should be confirmed with an accountant.

---

## 1. Scope

| In scope | Out of scope |
|---|---|
| Non-registered accounts, single taxpayer | TFSA/RRSP/FHSA, joint/corporate accounts, spouse |
| Canadian stocks, US stocks, ETFs | Options, bonds, crypto |
| Employer RSUs + ESPP | Stock options |
| Buys, sells, RSU vests, ESPP purchases | Other mergers and spin-offs (enter them by hand) |
| VMware → Broadcom merger (Nov 22, 2023) | Filing the return |
| Cash dividends + DRIP, ROC, phantom distributions | |
| Splits / consolidations | |
| USD ↔ CAD (main use) | |

## 2. Core ACB rules (average cost method, everything in CAD)

All amounts are converted to CAD at the **Bank of Canada daily rate** for the transaction
date (Valet API, series `FXUSDCAD`). On weekends and holidays, the previous business day's rate is used.
Before 2017, the Bank's noon rates are used (built in from May 2007). A transaction dated today gets the latest published
rate as an estimate until the day's rate is out. Rates are saved on the device, and each transaction's rate can be typed in.

Purchases and sales use the **trade date** rate. A setting uses the settlement-date rate instead; pick one and keep it.
Vests, ESPP purchases and dividends always use their own date.

ACB is **pooled per security across all of the user's non-registered accounts**
(e.g. XYZ at the equity-plan broker + XYZ at a Canadian broker = one pool).

| Event | Shares | Total ACB | Taxable income? |
|---|---|---|---|
| Buy | + qty | + (qty × price + commission) × FX | — |
| Sell | − qty | − qty × (ACB/share) | Capital gain = proceeds − selling costs − ACB removed |
| **RSU vest** (shares withheld for tax are never received; shares sold to cover are received, then sold) | + net shares received | + net shares × FMV at vest × FX(vest date) | FMV of all vested shares is employment income (T4/RL-1), not tracked as capital gain |
| **ESPP purchase** | + qty | + qty × **FMV on purchase date** × FX (not the discounted price) | Discount is employment income [verify against T4/RL-1] |
| Cash dividend | — | — | Yes: dividend income (see §4) |
| DRIP | + qty | + amount actually reinvested | Yes: full gross dividend is income |
| Return of capital (ROC) | — | − ROC | If ACB would go < 0: excess = immediate capital gain, ACB reset to 0 |
| Reinvested capital-gain ("phantom") distribution | — (units consolidated) | + amount | Yes: reported on T3/RL-16 |
| Split / consolidation (e.g. 10:1) | × ratio | unchanged | — |
| Transfer between own accounts | — | — | — |
| Opening balance | set | set | — (for users without full history) |

- **Tax year** of a trade is determined by **settlement date** (matters for trades in the last days of December).
- **Capital gains inclusion rate**: 50% (the proposed 2/3 increase was cancelled in 2025). It can be changed in Settings.

### 2.1 Superficial loss (automatic)
If a sale produces a loss and the same security was acquired in the 61-day window
(30 days before → 30 days after the sale) **and** is still held at the end of the window:

```
denied = loss × min(qty sold, qty acquired in window, qty held at window end) / qty sold
```
The sales of one day made at a loss count as one sale, so the result doesn't depend on how the broker filled the order.
Loss sales on different days are each compared with all the shares acquired in their own window. [verify]
Denied loss is added to the ACB of the remaining pool. RSU vests, ESPP purchases and DRIPs
count as acquisitions. Each adjustment is explained in the report.

### 2.2 Employee-plan 30-day designation: s.47(3) / s.7(1.31) [verify]
Optional, one setting for all sell-to-cover sales. Shares from an RSU vest sold within 30 days use their own vest-date value
as cost, instead of the average, if no identical shares were bought, sold or received in between. The app skips the sales that
don't qualify. The shares must also be identified in the return: the exports list them.

### 2.3 VMware → Broadcom merger (Nov 22, 2023) [verify]
Calculated as a fully taxable exchange: the VMware shares are sold for the cash received plus the value of the Broadcom
shares, and that value becomes the ACB of the Broadcom shares.

| Item | Value used |
|---|---|
| Cash | US$142.50 per VMware share |
| Shares | 0.2520 Broadcom share per VMware share (before the 2024 10-for-1 split) |
| Broadcom share value at closing | US$979.50 (before the split); can be changed |

## 3. Data input

Imported files wait in a **review queue**: the user accepts the rows before they count. One exception: a file
that only completes transactions already there, such as a trade confirmation, needs no review.

1. **Broker files**: Schwab, Fidelity NetBenefits, E\*TRADE, Questrade, TD Direct Investing and AdjustedCostBase.ca. The
   README lists each file.
2. **Other PDFs**: transactions are proposed from the text, for the user to check.
3. **Manual entry**: all event types above, plus opening balances.
4. **Screenshots and scans**: kept as proof, not read (no OCR).

The same transaction found in several files counts once. When two brokers report the same vest, Fidelity's own documents come
before Schwab's copy.

## 4. Dividend / income tracking

- Canadian dividends: eligible or not. The gross-up and dividend tax credit are not calculated.
- Foreign (US) dividends: gross in CAD and US tax withheld, for the foreign tax credit.
- ETFs: ROC and phantom distributions are entered from the year-end tax breakdown (T3).
- The user compares the totals with the T5 / RL-3 / 1042-S slips.

## 5. Outputs

1. **Tax-year page**: each sale with its date, shares, proceeds, ACB, selling fees, gain or loss and superficial-loss
   adjustment, for **federal Schedule 3** and, in Quebec, **Schedule G**. Exports: PDF summary, Excel workbook, or a zip audit
   package with the original files.
2. **ACB ledger** per security: every event, the exchange rate used and its date, running shares, ACB and ACB per share.
3. **Dividends and foreign tax** per year (§4).
4. **Transactions** as Excel or CSV, with the page's filters.
5. **What if I sell?**: estimated gain and tax of a sale today. The tax is the taxable gain times one marginal rate: the
   province's top rate, unless the user sets another.
6. **Form T1135 reminder** when the app's foreign shares cost more than C$100,000 at any time in the year.

## 6. Architecture

- **Python engine** (`acb/engine.py`): no network or files, heavily tested.
- **One web app, two editions**: *browser* (Python runs in the page through Pyodide; data in the browser's IndexedDB) and
  *server* (FastAPI on the user's computer; data in the `data/` folder).
- **Storage**: `journal.csv` (one row per transaction) plus JSON files and the original documents.
- **Encryption**: backups, and the browser edition's data when the passphrase lock is on, use AES-256-GCM.
- **Command line** for power users.
- No personal data in the repository: tests and demos use made-up data.

## 7. Not done yet

- OCR for screenshots and scanned PDFs.
- Files from more brokers.
- Tax estimates based on the user's other income.
- A rollover (s.85.1(5)) for the VMware → Broadcom merger.

## 8. Points to confirm with an accountant

- Sell-to-cover shares are usually sold just below the vest FMV: the loss is normally superficial
  (denied and added to the ACB of the shares kept). [verify]
- s.47(3) applies to RSUs/ESPP shares acquired under an employee plan and sold within 30 days; the
  designation is made in the return for the year of the sale. [verify for each plan]
- VMware/Broadcom merger (Nov 22, 2023): calculated as fully taxable; a rollover (s.85.1(5)) on the shares exchanged only
  for shares may be possible. [verify]
- Form T1135: the app shows the highest total cost of its foreign shares each year; other foreign property counts too.
- How the plan reports the vest FMV (closing price on vest date?) and that it matches the T4/RL-1 benefit.

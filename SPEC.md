# ACB Tracker — Requirements Spec (v0.1, 2026-11-26)

Personal tool to track Adjusted Cost Base (ACB) and capital gains for shares held in
**non-registered** accounts, following Canadian federal + Quebec tax rules.
Built for one user first, designed to be easily shared with colleagues (each runs it locally).

> Not tax advice. Rules below reflect our understanding as of 2026; items marked
> **[verify]** should be confirmed with an accountant.

---

## 1. Scope

| In scope (v1) | Out of scope (v1) |
|---|---|
| Non-registered accounts, single taxpayer | TFSA/RRSP/FHSA, joint/corporate accounts, spouse |
| Canadian stocks, US stocks, ETFs | Options, bonds, crypto |
| Employer RSUs + ESPP (main focus) | Stock options |
| Buys, sells, RSU vests, ESPP purchases | Mergers/spin-offs (manual ACB entry only) |
| Cash dividends + DRIP, ROC, phantom distributions | |
| Splits / consolidations | |
| USD ↔ CAD | Other currencies (design must allow adding later) |

## 2. Core ACB rules (average cost method, everything in CAD)

All amounts are converted to CAD at the **Bank of Canada daily rate** for the transaction
date (Valet API, series `FXUSDCAD`). Each leg (price, commission) converted on its own date.
Rates are cached locally; manual override allowed per transaction.

ACB is **pooled per security across all of the user's non-registered accounts**
(e.g. XYZ at the equity-plan broker + XYZ at a Canadian broker = one pool).

| Event | Shares | Total ACB | Taxable income? |
|---|---|---|---|
| Buy | + qty | + (qty × price + commission) × FX | — |
| Sell | − qty | − qty × (ACB/share) | Capital gain = proceeds − selling costs − ACB removed |
| **RSU vest (net shares withheld)** | + net shares received | + net shares × FMV at vest × FX(vest date) | FMV of all vested shares is employment income (T4/RL-1), not tracked as capital gain |
| **ESPP purchase** | + qty | + qty × **FMV on purchase date** × FX (not the discounted price) | Discount is employment income [verify against T4/RL-1] |
| Cash dividend | — | — | Yes: dividend income (see §4) |
| DRIP | + qty | + amount actually reinvested | Yes: full gross dividend is income |
| Return of capital (ROC) | — | − ROC | If ACB would go < 0: excess = immediate capital gain, ACB reset to 0 |
| Reinvested capital-gain ("phantom") distribution | — (units consolidated) | + amount | Yes: reported on T3/RL-16 |
| Split / consolidation (e.g. 10:1) | × ratio | unchanged | — |
| Transfer between own accounts | — | — | — |
| Opening balance | set | set | — (for users without full history) |

- **Tax year** of a trade is determined by **settlement date** (matters for trades in the last days of December).
- **Capital gains inclusion rate**: 50% (the proposed 2/3 increase was cancelled in 2025). Configurable per year.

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

### 2.2 Employee-plan 30-day designation — s.47(3) [verify]
Optional per sale: shares acquired under an employee plan and sold within 30 days can be
designated to be excluded from the pool and use their own vest-day cost. Tool will
**flag eligible sales** and let the user turn on the designation per sale.

## 3. Data input

All imports land in a **review queue**; nothing is committed until the user confirms.

1. **Manual entry** (all event types above, plus opening balances).
2. **CSV import**: one parser per broker/plan (brokers TBD, samples needed).
3. **PDF import**: text-based PDFs parsed locally (e.g. `pdfplumber`).
4. **Screenshots / scanned PDFs**: **local OCR only** (Tesseract). Nothing leaves the machine.
   Extracted values are always shown side-by-side with the source for correction.

## 4. Dividend / income tracking

- Canadian dividends: eligible vs non-eligible, gross-up computed for estimates.
- Foreign (US) dividends: gross in CAD, US withholding (typically 15% with W-8BEN), so the
  foreign tax credit can be claimed federally and in Quebec.
- Year-end check against T5 / RL-3 / T3 / RL-16 / 1099-DIV totals.
- ETFs: ROC and phantom distributions entered from year-end tax breakdowns (CDS data / T3).

## 5. Outputs

1. **Tax-year report**: each disposition with date, qty, proceeds, ACB, outlays, gain/loss,
   superficial-loss adjustments, formatted for **federal Schedule 3** and **Quebec Schedule G**.
2. **Holdings & ACB ledger**: per security, full audit trail (every event, FX rate used, running
   shares / ACB / ACB per share). Export to Excel / CSV / PDF.
3. **Dividend / income summary** per year (§4).
4. **Tax estimate / what-if**: estimated federal + Quebec tax on a planned sale, using the
   user's other income for that year as input (incl. federal Quebec abatement 16.5%).

## 6. Architecture

- **Python core engine**: pure, deterministic, heavily unit-tested (the engine is what must be correct).
- **Local web UI** (FastAPI or similar, runs on localhost) over the engine; a CLI for power use.
- **Storage**: one local SQLite file per user (easy backup, easy to keep private).
- **Shareable**: install via Docker image or a single `pipx install`; no hosted service,
  no personal data in the repo; sample/fake data for demos.
- Broker importers are plugins, so colleagues can add their own broker.

## 7. Status

- [x] Engine: average cost, FX per transaction, superficial loss (window rule + explicit flag), s.47(3)
      designation for sell-to-cover lots, ROC/RCGD, splits, DRIP, opening balances.
- [x] Importers: Schwab brokerage, Schwab Equity Award Center (sell-to-cover and net withholding,
      ESPP, DRIP deposits), AdjustedCostBase.ca exports, text-based PDFs (proposals only).
- [x] Local web app: review queue, manual entry, events view, AdjustedCostBase.ca comparison, change log,
      stored documents (SHA-256), per-year checklist, Excel / PDF / zip audit-package exports, demo mode.
- [x] Storage: `data/journal.csv` (plain CSV, editable) + JSON side files, all in the git-ignored `data/` folder.
- [ ] OCR for screenshots / scanned PDFs (not enabled; images are kept as evidence).
- [ ] More broker importers (e.g. Canadian discount brokers), from sample exports.
- [ ] Tax estimate / what-if on a planned sale.

## 8. Points to confirm with an accountant

- Sell-to-cover shares are usually sold just below the vest FMV: the loss is normally superficial
  (denied and added to the ACB of the shares kept). [verify]
- s.47(3) applies to RSUs/ESPP shares acquired under an employee plan and sold within 30 days; the
  designation is made in the return for the year of the sale. [verify for each plan]
- VMware/Broadcom merger (Nov 22, 2023): calculated as fully taxable; a rollover (s.85.1(5)) on the shares exchanged only
  for shares may be possible. [verify]
- Form T1135: the app shows the highest total cost of its foreign shares each year; other foreign property counts too.
- How the plan reports the vest FMV (closing price on vest date?) and that it matches the T4/RL-1 benefit.

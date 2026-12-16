// ACB Tracker front-end: plain JS, no build step.
const $ = (s, el = document) => el.querySelector(s);
// Navigation helpers: the same script runs from the local server and in the browser-only edition
// (where pages are rendered in-browser and the address lives in location.hash).
const inBrowserEdition = () => !!window.ACB_BROWSER;
function acbPath() { return inBrowserEdition() ? (location.hash.slice(1) || "/").split("?")[0] : location.pathname; }
function go(url) { if (inBrowserEdition()) window.acbGo(url); else location.href = url; }
function reloadPage() { if (inBrowserEdition()) window.acbGo(null); else location.reload(); }
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

function toast(msg, err = false) {
  const t = $("#toast"); t.textContent = msg; t.className = "show" + (err ? " err" : "");
  clearTimeout(t._h); t._h = setTimeout(() => (t.className = ""), err ? 6000 : 2500);
}
async function api(method, url, body) {
  // X-ACB marks requests as coming from this page (the server refuses changes without it: anti-CSRF)
  const r = await fetch(url, { method, headers: { "x-acb": "1", ...(body ? { "content-type": "application/json" } : {}) },
                               body: body ? JSON.stringify(body) : undefined });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { toast(j.error || `Error ${r.status}`, true); throw new Error(j.error || r.status); }
  return j;
}
const fmtMoney = v => Number(v).toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const fmtQty = v => Number(v).toLocaleString("en-CA", { maximumFractionDigits: 4 });

/* ---------------- uploads ---------------- */
async function uploadFiles(files, symbol = "") {
  let last = null;
  for (const f of files) {
    toast(`Uploading ${f.name}…`);
    const r = await fetch("/api/upload", { method: "POST", body: f,
      headers: { "x-acb": "1", "x-filename": encodeURIComponent(f.name), "x-symbol": symbol } });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) { toast(`${f.name}: ${j.error || r.status}`, true); continue; }
    last = j;
  }
  if (files.length === 1 && last) go(last.url); else reloadPage();
}
function initDropzone() {
  const dz = $("#dropzone"); if (!dz) return;
  const input = $("#fileinput");
  dz.addEventListener("click", () => input.click());
  input.addEventListener("change", () => uploadFiles([...input.files], $("#defsym")?.value || ""));
  ["dragenter", "dragover"].forEach(e => dz.addEventListener(e, ev => { ev.preventDefault(); dz.classList.add("over"); }));
  ["dragleave", "drop"].forEach(e => dz.addEventListener(e, ev => { ev.preventDefault(); dz.classList.remove("over"); }));
  dz.addEventListener("drop", ev => uploadFiles([...ev.dataTransfer.files], $("#defsym")?.value || ""));
}

/* ---------------- transaction form ---------------- */
const HINTS = {
  BUY: "Market purchase. Price per share in the trade currency; commission in Fees.",
  SELL: "Sale. Price per share (gross) and commission in Fees. Tick 'Superficial' only to force a full denial.",
  VEST: "RSU vest: shares you actually received and the fair market value per share on the vest date (from the release confirmation). For sell-to-cover, enter all vested shares and the number sold in 'Sold to cover'.",
  ESPP: "ESPP purchase: Price = fair market value on the purchase date (not the discounted price). Amount = what you paid (information only).",
  DRIP: "Reinvested dividend: shares bought and price per share. Record the dividend itself separately as DIVIDEND.",
  DIVIDEND: "Cash dividend: gross Amount before withholding. Income only, no effect on ACB.",
  WITHHOLDING: "Foreign tax withheld: positive Amount (negative for a refund).",
  ROC: "Return of capital: Amount reduces the ACB (from the T3 / tax breakdown).",
  RCGD: "Reinvested capital gains distribution ('phantom'): Amount increases the ACB, shares unchanged.",
  SPLIT: "Split: Quantity = new shares per old share (10 for 10-for-1, 0.5 for 1-for-2).",
  TRANSFER: "Move between your own accounts: no effect on ACB (kept for the record).",
  OPENING: "Opening balance: Quantity = shares held, Amount = total ACB on that date (in the currency chosen; use CAD if known in CAD).",
};
const FIELDS = ["date", "kind", "symbol", "qty", "price", "fees", "amount", "currency", "fx", "account", "lot",
                "sell_to_cover_qty", "dividend_type", "note"];

function txnDialog() { return $("#txn-dialog"); }
async function openTxn(source = null, preset = {}) {
  const d = txnDialog(); if (!d) return;
  const form = $("form", d); form.reset();
  form.dataset.source = source || "";
  $("#txn-title").textContent = source ? "Edit transaction" : "Add transaction";
  $("#txn-delete").hidden = !source;
  $("#txn-docs").textContent = "";
  let row = { currency: "USD", kind: "BUY", ...preset };
  if (source) {
    const j = await api("GET", "/api/txns/" + encodeURIComponent(source));
    row = j.row;
    for (const doc of j.docs) {
      const a = document.createElement("a"); a.href = "/documents/" + doc.sha256; a.target = "_blank";
      a.textContent = doc.name; $("#txn-docs").append(a, document.createTextNode("  "));
    }
    $("#txn-source").textContent = source;
  } else { $("#txn-source").textContent = "new"; }
  for (const f of FIELDS) { const el = form.elements[f]; if (el) { el.value = row[f] ?? ""; form.dataset["orig_" + f] = el.value.trim(); } }
  form.elements.superficial.checked = String(row.superficial || "") === "yes";
  form.dataset.orig_superficial = form.elements.superficial.checked ? "yes" : "";
  // On a review page, manual entries are linked to the document being reviewed by default.
  if (form.elements.doc) form.elements.doc.value = (!source && $("#review-doc")?.dataset.doc) || "";
  form.elements.reason.value = "";
  // Advanced fields open only when the row uses one of them.
  $("#txn-advanced").open = ["fx", "lot", "sell_to_cover_qty"].some((n) => form.elements[n].value) || form.elements.superficial.checked;
  showHint(); d.showModal();
}
function showHint() {
  const f = $("#txn-dialog form").elements, k = f.kind.value;
  for (const el of document.querySelectorAll("#txn-dialog [data-kinds]")) el.hidden = !el.dataset.kinds.split(",").includes(k);
  let text = HINTS[k] || "";
  if (k === "OPENING") {
    const q = parseFloat(f.qty.value), p = parseFloat(f.price.value), a = parseFloat(f.amount.value);
    const fmt = (n) => n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 4 });
    if (a > 0 && q > 0) text += ` → Total ACB ${fmt(a)} = ${fmt(a / q)} per share.`;
    else if (p > 0 && q > 0) text += ` → Total ACB will be ${fmt(q * p)} (${fmt(q)} × ${fmt(p)}).`;
    else text += " You can enter either the total ACB in Amount, or the ACB per share in Price.";
  }
  $("#kind-hint").textContent = text;
}
async function saveTxn(ev) {
  ev.preventDefault();
  const form = ev.target, source = form.dataset.source;
  const row = {}; for (const f of FIELDS) row[f] = form.elements[f].value.trim();
  row.superficial = form.elements.superficial.checked ? "yes" : "";
  if (!row.date || !row.symbol) return toast("Date and symbol are required", true);
  const costless = ["OPENING", "BUY", "VEST", "ESPP", "DRIP"].includes(row.kind) && parseFloat(row.qty) > 0
    && !(parseFloat(row.price) > 0) && !(parseFloat(row.amount) > 0);
  if (costless && !confirm("No price or amount entered: these shares will count as costing $0, which overstates "
      + "your gain when they're sold. Save anyway?")) return;
  const reason = form.elements.reason.value.trim();
  if (source) {
    const doc = form.elements.doc?.value || "";
    const unchanged = FIELDS.every(f => (form.dataset["orig_" + f] ?? "") === row[f]) &&
                      (form.dataset.orig_superficial ?? "") === row.superficial;
    if (unchanged && doc) {
      await api("POST", "/api/link", { doc, sources: [source] });
      txnDialog().close(); toast("Document linked"); return setTimeout(() => reloadPage(), 300);
    }
    if (!reason) return toast("Please give a reason for the change (kept in the change log)", true);
    await api("PUT", "/api/txns/" + encodeURIComponent(source), { row, reason });
    if (doc) await api("POST", "/api/link", { doc, sources: [source] });
  } else {
    await api("POST", "/api/txns", { row, reason: reason || "manual entry", doc: form.elements.doc?.value || "" });
  }
  txnDialog().close(); toast("Saved"); setTimeout(() => reloadPage(), 300);
}
async function deleteTxn() {
  const source = $("#txn-dialog form").dataset.source;
  const reason = prompt("Why delete this transaction? (kept in the change log)");
  if (!reason) return;
  await api("DELETE", "/api/txns/" + encodeURIComponent(source) + "?reason=" + encodeURIComponent(reason));
  txnDialog().close(); toast("Deleted"); setTimeout(() => reloadPage(), 300);
}

/* ---------------- import review ---------------- */
function initReview() {
  // Discard works whether or not any rows could be read (e.g. a PDF with nothing recognised).
  $("#discard-btn")?.addEventListener("click", async () => {
    if (!confirm("Discard this import? The file stays stored as a document.")) return;
    await api("POST", acbPath().replace("/import/", "/api/import/") + "/discard"); go("/import");
  });
  const tbl = $("#review-table"); if (!tbl) return;
  const rows = JSON.parse($("#rows-json").textContent);
  const cols = ["date", "kind", "symbol", "qty", "price", "fees", "amount", "currency", "account", "note"];
  const tbody = $("tbody", tbl);
  const kinds = $$("#txn-dialog select[name=kind] option").map(o => o.value);
  const STATUS = { new: ["ok", "New"], already_imported: ["gray", "Already imported"],
                   before_opening: ["gray", "Covered by history"], possible_duplicate: ["warn", "Possible duplicate"],
                   deleted_before: ["gray", "Deleted earlier"], other_security: ["gray", "Other security"] };
  rows.forEach((r, i) => {
    const tr = document.createElement("tr"); if (!r.include) tr.className = "skip";
    const c0 = document.createElement("td"); const cb = document.createElement("input");
    cb.type = "checkbox"; cb.checked = r.include; cb.dataset.i = i; cb.style.minWidth = "auto";
    cb.addEventListener("change", () => tr.classList.toggle("skip", !cb.checked)); c0.append(cb); tr.append(c0);
    const cs = document.createElement("td"); const pill = document.createElement("span");
    const [cls, label] = STATUS[r.status] || ["gray", r.status]; pill.className = "pill " + cls; pill.textContent = label;
    pill.title = r.why || ""; cs.append(pill); tr.append(cs);
    for (const c of cols) {
      const td = document.createElement("td"), val = r.row[c] ?? "";
      const opts = c === "kind" ? kinds : c === "currency" ? ["USD", "CAD"] : null;
      const inp = document.createElement(opts ? "select" : "input");
      if (opts) for (const o of (opts.includes(val) || !val ? opts : [val, ...opts])) inp.add(new Option(o, o));
      else if (["qty", "price", "fees", "amount"].includes(c)) inp.inputMode = "decimal";
      inp.value = val; inp.title = val; inp.dataset.col = c; inp.dataset.i = i; td.append(inp); tr.append(td);
    }
    tbody.append(tr);
  });
  $("#accept-btn")?.addEventListener("click", async () => {
    const picked = [];
    for (const cb of $$("input[type=checkbox][data-i]", tbody)) {
      if (!cb.checked) continue;
      const i = +cb.dataset.i, row = { ...rows[i].row, _status: rows[i].status };
      for (const inp of $$(`[data-i="${i}"][data-col]`, tbody)) row[inp.dataset.col] = inp.value.trim();
      picked.push(row);
    }
    const j = await api("POST", acbPath().replace("/import/", "/api/import/") + "/accept", { rows: picked });
    toast(`${j.added} transaction(s) added` + (j.late_duplicates ? ` · ${j.late_duplicates} skipped (added meanwhile by another import)` : "")); setTimeout(() => go("/transactions"), 600);
  });
}

/* ---------------- charts: step line, crosshair + tooltip, table view ---------------- */
function stepChart(el, pts, key, label, fmt, axisFmt = fmt) {
  if (!pts.length) { el.textContent = "No data"; return; }
  const W = el.clientWidth || 600, H = 190, m = { l: 64, r: 12, t: 10, b: 22 };
  const xs = pts.map(p => new Date(p.date + "T00:00:00").getTime());
  const now = Date.now(); const x0 = xs[0], x1 = Math.max(now, xs[xs.length - 1]);
  const vals = pts.map(p => p[key]);
  const raw = Math.max(...vals) || 1, mag = 10 ** Math.floor(Math.log10(raw / 3));
  const step = [1, 2, 2.5, 5, 10].map(f => f * mag).find(st => st * 3 >= raw) || mag * 10;
  const vmax = step * 3;
  const X = t => m.l + (t - x0) / (x1 - x0 || 1) * (W - m.l - m.r);
  const Y = v => H - m.b - v / vmax * (H - m.t - m.b);
  const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`); svg.setAttribute("role", "img"); svg.setAttribute("aria-label", label);
  const mk = (tag, attrs) => { const e = document.createElementNS(ns, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); svg.append(e); return e; };
  for (let i = 0; i <= 3; i++) {
    const v = step * i, y = Y(v);
    mk("line", { x1: m.l, x2: W - m.r, y1: y, y2: y, class: "gridline" });
    const t = mk("text", { x: m.l - 8, y: y + 4, "text-anchor": "end", class: "axis-label" }); t.textContent = axisFmt(v);
  }
  const y0 = new Date(x0).getFullYear(), yEnd = new Date(x1).getFullYear();
  for (let y = y0 + 1; y <= yEnd; y++) {
    const t = mk("text", { x: X(new Date(`${y}-01-01T00:00:00`).getTime()), y: H - 4, "text-anchor": "middle", class: "axis-label" });
    t.textContent = y;
  }
  let d = `M${X(xs[0])},${Y(vals[0])}`;
  for (let i = 1; i < pts.length; i++) d += `H${X(xs[i])}V${Y(vals[i])}`;
  d += `H${X(x1)}`;
  mk("path", { d, class: "line" });
  const cross = mk("line", { y1: m.t, y2: H - m.b, class: "crosshair", visibility: "hidden" });
  const dot = mk("circle", { r: 4, class: "dot", visibility: "hidden" });
  el.textContent = ""; el.append(svg);
  const tip = document.createElement("div"); tip.className = "tooltip"; el.append(tip);
  const hit = mk("rect", { x: m.l, y: 0, width: W - m.l - m.r, height: H, fill: "transparent" });
  const show = clientX => {
    const r = svg.getBoundingClientRect(); const px = (clientX - r.left) * W / r.width;
    let i = 0; for (let k = 0; k < xs.length; k++) if (X(xs[k]) <= px) i = k;
    const p = pts[i], x = X(xs[i]), y = Y(vals[i]);
    cross.setAttribute("x1", x); cross.setAttribute("x2", x); cross.setAttribute("visibility", "visible");
    dot.setAttribute("cx", x); dot.setAttribute("cy", y); dot.setAttribute("visibility", "visible");
    tip.textContent = "";
    const add = (cls, text) => { const d = document.createElement("div"); d.className = cls; d.textContent = text; tip.append(d); return d; };
    const v = add("v", fmt(p[key]));
    if (i > 0 && pts[i - 1][key] !== p[key]) {
      const was = document.createElement("span"); was.className = "was"; was.textContent = `  (was ${fmt(pts[i - 1][key])})`; v.append(was);
    }
    const k = add("k", ""); const key_ = document.createElement("span"); key_.className = "key";
    k.append(key_, document.createTextNode(`${label} · ${p.date}`));
    for (const e of (p.events || [])) { add("ev-head", e.head); add("ev-detail", e.detail); }
    tip.style.display = "block";
    const left = x / W * r.width; tip.style.left = Math.min(left + 12, r.width - tip.offsetWidth - 4) + "px"; tip.style.top = "6px";
  };
  hit.addEventListener("pointermove", e => show(e.clientX));
  hit.addEventListener("pointerleave", () => { tip.style.display = "none"; cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); });
}
function initCharts() {
  const holder = $("#series-json"); if (!holder) return;
  const series = JSON.parse(holder.textContent);
  for (const el of $$("[data-chart]")) {
    if (el.closest("[hidden]") || el.dataset.drawn) continue;          // hidden tab: drawn when shown (needs its width)
    el.dataset.drawn = "1";
    const pts = series[el.dataset.symbol] || [];
    const isMoney = el.dataset.chart === "acb_per_share";
    const axisFmt = v => Number(v).toLocaleString("en-CA", { maximumFractionDigits: 0 });
    stepChart(el, pts, el.dataset.chart, el.dataset.label, isMoney ? v => fmtMoney(v) : v => fmtQty(v), axisFmt);
  }
}

/* ---------------- dashboard: one tab per security held ---------------- */
function initSymbolTabs() {
  const panels = $$(".tab-panel[data-panel]"); if (!panels.length) return;
  const show = (sym) => {
    if (!panels.some((p) => p.dataset.panel === sym)) sym = panels[0].dataset.panel;
    for (const p of panels) p.hidden = p.dataset.panel !== sym;
    for (const b of $$("#sym-tabs [data-tab]")) b.setAttribute("aria-selected", b.dataset.tab === sym ? "true" : "false");
    for (const r of $$("[data-tab-row]")) r.classList.toggle("selected", panels.length > 1 && r.dataset.tabRow === sym);
    try { localStorage.setItem("acb-dashboard-tab", sym); } catch (e) {}
    initCharts();
  };
  for (const b of $$("#sym-tabs [data-tab]")) b.addEventListener("click", () => show(b.dataset.tab));
  for (const a of $$("[data-tab-link]")) a.addEventListener("click", (ev) => {
    ev.preventDefault(); show(a.dataset.tabLink); $("#sym-tabs")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  });
  let saved = null; try { saved = localStorage.getItem("acb-dashboard-tab"); } catch (e) {}
  show(saved || panels[0].dataset.panel);
}

/* ---------------- year page ---------------- */
async function saveYear(year) {
  await api("POST", `/api/years/${year}`, { status: $("#year-status").value, notes: $("#year-notes").value });
  toast("Saved");
}
async function saveSettings(ev) {
  ev.preventDefault(); const f = ev.target;
  await api("POST", "/api/settings", { designate_47_3: f.designate_47_3.checked, superficial_loss: f.superficial_loss.checked, fx_settlement: f.fx_settlement.checked,
    marginal_rate: f.marginal_rate.value, inclusion_rate: f.inclusion_rate.value, province: f.province.value });
  toast("Settings saved");
}
async function acbRestore(file) {
  if (!file) return;
  if (!confirm(`Replace all current data with the backup "${file.name}"? A copy of the current data is kept first.`)) return;
  const r = await fetch("/api/restore", { method: "POST", body: file, headers: { "x-acb": "1" } });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) return toast(j.error || "Restore failed", true);
  toast(`Backup restored: ${j.transactions} transactions`); setTimeout(() => go("/"), 800);
}
async function saveDrip(ev) {
  ev.preventDefault(); const f = ev.target;
  await api("POST", `/api/drip/${encodeURIComponent(f.symbol.value)}`, { on: f.on.value === "on", from: f.from.value });
  toast("DRIP setting saved"); reloadPage();
}
async function saveLock(ev) {
  ev.preventDefault(); const f = ev.target;
  await api("POST", "/api/locks", { symbol: f.symbol.value, until: f.until.value }); reloadPage();
}

// Opening-balance wizard: live preview, then save as an OPENING transaction.
function openingPreview() {
  const f = $("#opening-form"); if (!f) return;
  const e = f.elements, q = parseFloat(e.qty.value), v = parseFloat(e.value.value), per = e.mode.value === "per";
  $("#value-label").firstChild.textContent = per ? "ACB per share" : "Total ACB";
  const cur = e.currency.value, sym = e.symbol.value.trim().toUpperCase() || "the security";
  const fmt = (n) => n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 4 });
  $("#opening-preview").textContent = (q > 0 && v > 0)
    ? `On ${e.date.value || "that date"} you held ${fmtQty(q)} ${sym} shares with a total ACB of ${cur} ${fmt(per ? q * v : v)}`
      + ` (${cur} ${fmt(per ? v : v / q)} per share)${cur === "USD" ? ", converted to CAD at the Bank of Canada rate of that date" : ""}.`
    : "Fill in the fields to see the result.";
}
async function saveOpening(ev) {
  ev.preventDefault();
  const e = ev.target.elements, per = e.mode.value === "per";
  if (!(parseFloat(e.qty.value) > 0) || !(parseFloat(e.value.value) > 0)) return toast("Enter the shares and a cost above 0", true);
  const row = { date: e.date.value, kind: "OPENING", symbol: e.symbol.value.trim().toUpperCase(), qty: e.qty.value.trim(),
                currency: e.currency.value, note: e.note.value.trim() || "Opening balance",
                [per ? "price" : "amount"]: e.value.value.trim() };
  await api("POST", "/api/txns", { row, reason: "opening balance (start from a known ACB)" });
  toast("Opening balance saved"); setTimeout(() => go("/"), 500);
}
// VMware merger page: live preview, then save the VMware sale + Broadcom purchase.
function vmwarePreview() {
  const f = $("#vmware-form"), e = f.elements, box = $("#vmware-preview");
  const n = (k) => parseFloat((e[k]?.value || "").replace(/,/g, "")) || 0;
  const ratio = parseFloat(box.dataset.ratio), cps = parseFloat(box.dataset.cash), held = parseFloat(box.dataset.held) || 0;
  const cs = n("cash_shares"), ss = n("stock_shares"), fmv = n("avgo_fmv");
  if (cs + ss <= 0) { box.textContent = "Fill in the shares to see the result."; return; }
  const cash = n("cash") || cs * cps, avgo = ss * ratio, proceeds = cash + avgo * fmv;
  const usd = (v) => "US$" + v.toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  box.textContent = `${cs + ss} VMware shares disposed of for ${usd(proceeds)} (cash ${usd(cash)} + ${avgo.toFixed(3)} Broadcom `
    + `shares × ${usd(fmv)}). Broadcom shares received: ${avgo.toFixed(3)} (${(avgo * 10).toFixed(2)} after the 2024 split), `
    + `ACB ${usd(avgo * fmv)}.` + (held && Math.abs(held - cs - ss) > 0.001 ? ` Note: your VMware history shows ${held} shares.` : "");
}
async function saveVmware(ev) {
  ev.preventDefault();
  const body = Object.fromEntries(new FormData(ev.target));
  const j = await api("POST", "/api/vmware-merger", body);
  toast(`Merger recorded (${j.added} transactions)`); setTimeout(() => go("/transactions"), 600);
}
// "What if I sell?" card: latest rate on load, estimate on submit (nothing is saved).
async function initWhatif() {
  const f = $("#whatif-form"); if (!f) return;
  f.addEventListener("submit", runWhatif);
  f.elements.currency.addEventListener("change", () => { f.elements.fx.disabled = f.elements.currency.value === "CAD"; });
  try {
    const j = await api("GET", "/api/fx/USD");
    if (j.rate && !f.elements.fx.value) { f.elements.fx.value = j.rate; $("#whatif-fx-date").textContent = `Bank of Canada, ${j.date}`; }
  } catch (e) {}
}
async function runWhatif(ev) {
  ev.preventDefault();
  const e = ev.target.elements, out = $("#whatif-result");
  const body = { symbol: e.symbol.value, qty: e.qty.value.trim(), price: e.price.value.trim(), currency: e.currency.value,
                 fx: e.currency.value === "CAD" ? "" : e.fx.value.trim(), fees: e.fees.value.trim(), next_acq: e.next_acq.value };
  const r = await api("POST", "/api/whatif", body);
  if (r.next_expected && !e.next_acq.value) $("#whatif-next").textContent = `Expected around ${r.next_expected} (from your past vests)`;
  const esc = (t) => String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  const tile = (label, value, cls = "") => `<div class="card tile"><div class="label">${label}</div><div class="value ${cls}">${esc(value)}</div></div>`;
  out.innerHTML = `<div class="grid g4">
      ${tile("Proceeds after fees (CAD)", (parseFloat(r.proceeds.replace(/,/g, "")) - parseFloat(r.outlays.replace(/,/g, ""))).toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 }))}
      ${tile(`ACB of the shares sold (C$${esc(r.acb_per_share)}/sh)`, r.acb)}
      ${tile(r.denied !== "0.00" ? `Capital loss allowed (C$${esc(r.denied)} denied)` : "Capital gain/(loss)", r.gain, r.negative ? "neg" : "")}
      ${tile(`Est. tax (${esc(r.inclusion)} taxable × ${esc(r.marginal_rate)})`, r.tax)}
    </div>
    <p class="muted" style="font-size:12px">Tax year ${r.tax_year} (settlement date). A rough estimate: your real rate depends on your other income.</p>
    ${r.notes.map((n) => `<div class="check"><span class="pill ${n.level}">${{ error: "Fix", warn: "Review", info: "Note" }[n.level]}</span><div>${esc(n.text)}</div></div>`).join("")}`;
  out.hidden = false;
}
// Dates stored in UTC, shown in the viewer's own time zone.
function localTimes() {
  for (const t of document.querySelectorAll("time.local-time")) {
    const d = new Date(t.getAttribute("datetime"));
    if (!isNaN(d)) t.textContent = d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  }
}
function versionTag() {
  const v = $(".vtag[data-updated]"); if (!v) return;
  const d = new Date(v.dataset.updated);
  if (!isNaN(d)) v.title = v.title.replace(v.dataset.updated, d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }));
}
// One-time "what's new" banner after an update (not shown on a first visit).
function whatsNew() {
  const el = $("#whatsnew"); if (!el) return;
  const KEY = "acb-seen-notes", notes = el.dataset.notes;
  let seen = null; try { seen = localStorage.getItem(KEY); } catch (e) { return; }
  const remember = () => { try { localStorage.setItem(KEY, notes); } catch (e) {} };
  if (!seen) return remember();
  if (seen === notes) return;
  el.hidden = false;
  $("#whatsnew-close").addEventListener("click", () => { remember(); el.hidden = true; });
}

window.acbInit = () => {
  initDropzone(); initReview(); initCharts(); initSymbolTabs(); localTimes(); versionTag(); whatsNew();
  $("#reset-form")?.addEventListener("submit", acbReset);
  initWhatif();
  const of = $("#opening-form");
  if (of) { of.addEventListener("input", openingPreview); of.addEventListener("submit", saveOpening); openingPreview(); }
  $("#vest-values-form")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const values = Object.fromEntries([...new FormData(ev.target)].filter(([, v]) => v.trim()));
    if (!Object.keys(values).length) return toast("Type at least one value", true);
    const j = await api("POST", "/api/vest-values", { values });
    toast(`${j.updated} release value(s) saved`); setTimeout(() => reloadPage(), 500);
  });
  $("#vmw-div-btn")?.addEventListener("click", async () => {
    const j = await api("POST", "/api/vmware-dividends");
    toast(`${j.added} dividend(s) added`); setTimeout(() => reloadPage(), 500);
  });
  const vf = $("#vmware-form");
  if (vf) { vf.addEventListener("input", vmwarePreview); vf.addEventListener("submit", saveVmware); vmwarePreview(); }
  const form = $("#txn-dialog form");
  if (form) for (const n of ["qty", "price", "amount"]) form.elements[n].addEventListener("input", showHint);
  $("#txn-dialog form")?.addEventListener("submit", saveTxn);
  $("#txn-dialog form")?.elements.kind.addEventListener("change", showHint);
};
document.addEventListener("DOMContentLoaded", () => window.acbInit());
async function acbReset(ev) {
  ev.preventDefault();
  const word = ev.target.elements.confirm.value.trim();
  if (word.toUpperCase() !== "ERASE") return toast("Type ERASE in the box to confirm", true);
  if (!confirm("Erase all your data now? This can't be undone without a backup.")) return;
  await api("POST", "/api/reset", { confirm: word });
  try { localStorage.removeItem("acb-seen-notes"); } catch (e) {}
  toast("All data erased"); setTimeout(() => go("/"), 600);
}
// Buttons that open the edit dialog for one transaction (e.g. from the health check).
document.addEventListener("click", (ev) => {
  const b = ev.target.closest?.("[data-edit-txn]"); if (!b) return;
  ev.preventDefault(); openTxn(b.dataset.editTxn);
});
// Buttons that run one action and refresh the page (e.g. from the health check).
document.addEventListener("click", async (ev) => {
  const b = ev.target.closest?.("[data-post]"); if (!b) return;
  ev.preventDefault();
  if (b.dataset.confirm && !confirm(b.dataset.confirm)) return;
  b.disabled = true;
  try { await api("POST", b.dataset.post, b.dataset.body ? JSON.parse(b.dataset.body) : {}); toast("Done"); reloadPage(); } finally { b.disabled = false; }
});
let resizeTimer;
window.addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(initCharts, 200); });

/* ---------------- "Hide amounts": masks numbers on screen (not dates), e.g. while helping a colleague ----------------
   Only what's displayed changes; nothing is saved differently. Remembered in this browser until turned off. */
(() => {
  const MONTH = "(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\\.?";
  const RX = new RegExp([
    "(\\d{4}-\\d{2}-\\d{2}(?:[T ]\\d{2}:\\d{2}(?::\\d{2})?)?)",            // ISO dates and times: keep
    `(${MONTH} \\d{1,2}(?!\\d)(?:, \\d{4})?|\\b\\d{1,2} ${MONTH}(?: \\d{4})?)`,       // Dec 16, 2024 / 16 Dec 2024: keep
    "((?<![\\d.,$])(?:19|20)\\d{2}(?![\\d.,])(?!\\s*(?:shares?|sh)\\b))",   // years (tax year 2025): keep
    "(s\\.47\\(3\\)|T\\+\\d|\\d{1,2}:\\d{2}|\\b\\d+[- ]days?\\b|\\b\\d+(?:st|nd|rd|th)\\b"
    + "|\\b\\d+ (?:broker rows?|events?|transactions?|imports?|documents?|files?|sales?|grants?|issues?)\\b)", // rules, times, counts: keep
    "(\\d[\\d,]*(?:\\.\\d+)?)",                                              // everything else: amounts, shares, accounts
  ].join("|"), "g");
  const mask = (s) => s.replace(RX, (m, ...g) => (g[4] !== undefined ? "•••" : m));
  const SKIP = "script, style, header, footer, nav, .sidebar, .demo-banner, .privacy-keep, input, textarea, select, option";
  const originals = new Map();   // text node -> its real text
  let on = false, observer = null;

  function maskNode(n) {
    if (n.nodeType !== 3 || !/\d/.test(n.data) || n.parentElement?.closest(SKIP)) return;
    if (originals.has(n) && n.data === mask(originals.get(n))) return;   // already masked by us
    const real = n.data, hidden = mask(real);
    if (hidden !== real) { originals.set(n, real); n.data = hidden; }
  }
  function maskTree(root) {
    if (root.nodeType === 3) return maskNode(root);
    if (root.nodeType !== 1 || root.closest?.(SKIP)) return;
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let n; (n = w.nextNode());) maskNode(n);
  }
  function apply() {
    document.documentElement.classList.toggle("privacy", on);
    for (const b of document.querySelectorAll(".privacy-toggle")) {
      b.setAttribute("aria-pressed", on ? "true" : "false");
      b.lastChild.textContent = on ? " Show amounts" : " Hide amounts";
    }
    if (on) {
      maskTree(document.body);
      if (!observer) {
        observer = new MutationObserver((recs) => { for (const r of recs) r.type === "characterData" ? maskNode(r.target) : r.addedNodes.forEach(maskTree); });
        observer.observe(document.body, { childList: true, subtree: true, characterData: true });
      }
    } else {
      observer?.disconnect(); observer = null;
      for (const [n, real] of originals) if (n.isConnected) n.data = real;
      originals.clear();
    }
    document.documentElement.classList.remove("privacy-pending");
  }
  window.acbPrivacy = (value) => {
    on = value;
    try { value ? localStorage.setItem("acb-privacy", "1") : localStorage.removeItem("acb-privacy"); } catch (e) {}
    apply();
  };
  document.addEventListener("click", (ev) => {
    if (ev.target.closest?.(".privacy-toggle")) window.acbPrivacy(!on);
  });
  const init = window.acbInit;
  window.acbInit = () => {
    init();
    try { on = localStorage.getItem("acb-privacy") === "1"; } catch (e) { on = false; }
    originals.clear();
    apply();
  };
})();

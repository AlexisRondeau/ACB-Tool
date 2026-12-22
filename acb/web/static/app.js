// ACB Tracker front-end: plain JS, no build step.
const $ = (s, el = document) => el.querySelector(s);
// Navigation helpers: the same script runs from the local server and in the browser-only edition
// (where pages are rendered in-browser and the address lives in location.hash).
const inBrowserEdition = () => !!window.ACB_BROWSER;
function acbPath() { return inBrowserEdition() ? (location.hash.slice(1) || "/").split(/[?#]/)[0] : location.pathname; }
function acbQuery() { return new URLSearchParams(inBrowserEdition() ? (location.hash.slice(1).split("#")[0].split("?")[1] || "") : location.search); }
// Where a review returns once accepted or discarded: the page the file was uploaded from (?from=...).
const RETURN_TO = { start: "/start", import: "/import", dashboard: "/" };
function reviewBack() { return RETURN_TO[acbQuery().get("from")] || "/import"; }
function go(url) { if (inBrowserEdition()) window.acbGo(url); else location.href = url; }
function reloadPage() { if (inBrowserEdition()) return window.acbGo(null); location.reload(); }
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

function toast(msg, err = false, report = null) {       // report: a control from reportControl
  const t = $("#toast"); t.textContent = msg; t.className = "show" + (err ? " err" : "") + (report ? " act" : "");
  if (report) t.append(report);
  clearTimeout(t._h); t._h = setTimeout(() => (t.className = ""), report ? 20000 : err ? 6000 : 2500);
}

/* ---------------- "Report this problem" ---------------- */
/* Opens the feedback form with a few technical facts filled in (or shows them to copy, when the form has no field set up
   for them). Never a file name, an amount, an error message or anything read from a file: see report.py. The person sees
   the text and submits the form; the app sends nothing itself. */
function browserName() {
  const ua = navigator.userAgent, m = /(Edg|OPR|Firefox|Chrome|CriOS|FxiOS)\/(\d+)/.exec(ua) || /(Version)\/(\d+).*Safari/.exec(ua);
  const name = { Edg: "Edge", OPR: "Opera", CriOS: "Chrome", FxiOS: "Firefox", Version: "Safari" };
  const edge = /(Edg|OPR)\/(\d+)/.exec(ua) || m;           // these also say Chrome
  const os = /Windows|Android|iPhone|iPad|Mac OS|Linux|CrOS/.exec(ua);
  return (edge ? `${name[edge[1]] || edge[1]} ${edge[2]}` : "other") + (os ? `, ${os[0]}` : "");
}
const pageName = () => { const p = "/" + acbPath().split("/")[1]; return /^\/[a-z-]*$/.test(p) ? p : "/"; };
function reportText(problem, { file, format, error, page } = {}) {
  const c = $("#report-cfg").dataset;
  return [`Problem: ${problem}`, file && `File type: ${file}`, format && `Broker file: ${format}`, error && `Error: ${error}`,
    `Page: ${page || pageName()}`, `Version: ${c.version} (${c.edition} edition)`, `Browser: ${browserName()}`].filter(Boolean).join("\n");
}
function reportControl(problem, facts, cls = "small") {
  const cfg = $("#report-cfg"); if (!cfg) return null;
  const { form, entry } = cfg.dataset, text = reportText(problem, facts), el = document.createElement(entry ? "a" : "button");
  el.className = `btn ${cls}`; el.textContent = "Report this problem";
  if (entry) {
    el.href = form + (form.includes("usp=pp_url") ? "" : (form.includes("?") ? "&" : "?") + "usp=pp_url") + `&${entry}=${encodeURIComponent("What I was doing: \n\nTechnical details:\n" + text)}`;
    el.target = "_blank"; el.rel = "noopener noreferrer";
    el.title = "Opens the feedback form with these details filled in. You can read and change them before you send it:\n\n" + text;
  } else { el.type = "button"; el.addEventListener("click", () => reportDialog(form, text)); }
  return el;
}
function reportDialog(form, text) {
  $("#report-dialog")?.remove();
  const d = document.createElement("dialog"); d.id = "report-dialog"; d.className = "pass-dialog";
  d.innerHTML = '<div class="head"><b>Report this problem</b></div><div class="body"><p>Paste these details in the feedback form and ' +
    'say what you were doing. They have no names, amounts or file contents. Nothing is sent until you submit the form.</p>' +
    '<textarea rows="8" style="width:100%" aria-label="Details to paste in the form"></textarea></div>' +
    '<div class="foot"><button type="button">Cancel</button><a class="btn primary" target="_blank" rel="noopener noreferrer">Copy and open the form</a></div>';
  const box = $("textarea", d), open = $("a", d); box.value = text; open.href = form;
  $("button", d).addEventListener("click", () => d.close());
  open.addEventListener("click", () => {
    box.select();
    if (navigator.clipboard) navigator.clipboard.writeText(box.value).catch(() => document.execCommand("copy")); else document.execCommand("copy");
    toast("Details copied: paste them in the form"); setTimeout(() => d.close(), 0);
  });
  d.addEventListener("close", () => d.remove());
  document.body.append(d); d.showModal();
}
// A mistake in the page's own script: a button that silently does nothing. Answers from the server already have their message.
const WENT_WRONG = "Something went wrong, so this may not be finished. Reload the page and check before you try again.";
function scriptError(e) {
  if (!["TypeError", "ReferenceError", "RangeError", "PythonError"].includes(e?.name) || /fetch|network|load failed/i.test(e.message)) return;
  const at = /(app|bridge)\.js[^:\s]*:(\d+)/.exec(e.stack || "");
  if (at || e.name === "PythonError") toast(WENT_WRONG, true, reportControl("App error", { error: e.name + (at ? ` in ${at[1]}.js:${at[2]}` : "") }));
}
window.addEventListener("error", (ev) => scriptError(ev.error));
window.addEventListener("unhandledrejection", (ev) => scriptError(ev.reason));
function initReport() { for (const s of $$("[data-report]")) { const c = reportControl(s.dataset.report, s.dataset, ""); if (c) s.replaceWith(c); } }

async function api(method, url, body) {
  // X-ACB marks requests as coming from this page (the server refuses changes without it: anti-CSRF)
  const r = await fetch(url, { method, headers: { "x-acb": "1", ...(body ? { "content-type": "application/json" } : {}) },
                               body: body ? JSON.stringify(body) : undefined });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { toast(j.error || `Error ${r.status}`, true, j.report ? reportControl("App error", { error: j.report }) : null); throw new Error(j.error || r.status); }
  return j;
}
const fmtMoney = v => Number(v).toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const fmtQty = v => Number(v).toLocaleString("en-CA", { maximumFractionDigits: 4 });

/* ---------------- uploads ---------------- */
/* While files upload: a progress panel in the drop zone, a warning before the page is closed or reloaded,
   links and buttons locked, and a second drop refused. Leaving mid-way would stop the upload (nothing is
   half-added: files only wait for review, but the rest of the batch wouldn't arrive). */
let uploading = false;
const WAIT = "Wait for the upload to finish: leaving now would stop it.";
function warnBeforeLeaving(ev) { ev.preventDefault(); ev.returnValue = ""; }
function blockWhileUploading(ev) {
  if (!uploading) return;
  const el = ev.type === "submit" ? ev.target : ev.target.closest("a[href], button, summary, [role=button]");
  if (!el || el.closest("#toast")) return;
  ev.preventDefault(); ev.stopImmediatePropagation(); toast(WAIT, true);
}
window.addEventListener("click", blockWhileUploading, true);
window.addEventListener("submit", blockWhileUploading, true);
function uploadBusy(on) {
  uploading = on;
  document.body.classList.toggle("uploading", on);
  window.acbBusy = on ? (location.hash || "#") : null;      // the browser edition keeps Back on this page
  if (on) window.addEventListener("beforeunload", warnBeforeLeaving);
  else window.removeEventListener("beforeunload", warnBeforeLeaving);
}
const uploadTally = ({ review, there, bad }) =>
  [review && `${review} to review`, there && `${there} with nothing to add`, bad && `${bad} can't be read`].filter(Boolean).join(" · ");
// Let the browser draw the progress, at most 10 times a second. (A hidden tab doesn't draw: never wait for it.)
let lastDrawn = 0;
async function drawProgress() {
  if (document.hidden || performance.now() - lastDrawn < 100) return;
  await new Promise((r) => { requestAnimationFrame(() => setTimeout(r)); setTimeout(r, 200); });
  lastDrawn = performance.now();
}
function uploadPanel(i, n, name, tally, done = false) {
  const dz = $("#dropzone"); if (!dz) return;
  let p = $(".upload-progress", dz);
  if (!p) {
    p = document.createElement("div"); p.className = "upload-progress"; p.setAttribute("role", "status");
    p.setAttribute("aria-live", "polite");
    p.innerHTML = '<div class="up-title"></div><div class="up-file muted"></div><div class="up-bar"><span></span></div>' +
      '<div class="up-tally"></div><div class="muted up-note">Don\'t close or leave this page until it\'s finished.</div>';
    dz.append(p);
  }
  dz.classList.add("busy");
  $(".up-title", p).textContent = done ? (n > 1 ? `All ${n} files read. Opening the list…` : "File read. Opening the review…")
    : n > 1 ? `Reading file ${i + 1} of ${n}` : "Reading the file and looking for duplicates";
  $(".up-file", p).textContent = done ? "" : name;
  $(".up-tally", p).textContent = n > 1 ? uploadTally(tally) : "";
  $(".up-bar span", p).style.width = `${Math.max(6, Math.round(100 * (done ? n : n > 1 ? i : 0.5) / n))}%`;
  $(".up-bar", p).classList.toggle("done", done);
}
function uploadPanelClose() { const dz = $("#dropzone"); if (!dz) return; dz.classList.remove("busy"); $(".upload-progress", dz)?.remove(); }

// Files that brought no transactions: say why in the upload box, with what can be done about each one.
function uploadResults(problems, waiting, newer = null) {
  const dz = $("#dropzone"); if (!dz) return;
  const from = dz.dataset.from || "import";
  uploadPanelClose();
  dz.classList.add("busy", "results");
  const p = document.createElement("div"); p.className = "upload-progress upload-results"; p.setAttribute("role", "alert");
  p.addEventListener("click", (ev) => ev.stopPropagation());       // the box itself opens the file picker
  let changed = waiting > 0;
  const finish = () => {
    if ($$(".up-item", p).length) return;
    dz.classList.remove("busy", "results"); p.remove(); const i = $("#fileinput"); if (i) i.value = "";
    if (changed) reloadPage();
  };
  if (waiting) {
    const w = document.createElement("p"); w.className = "up-waiting";
    w.textContent = `${waiting} file${waiting > 1 ? "s are" : " is"} waiting for your review: see the list on this page.`;
    p.append(w);
  }
  for (const j of problems) {
    const ok = j.kind === "read" || j.kind === "completed";
    const it = document.createElement("div"); it.className = "up-item" + (ok ? " up-read" : "");
    it.innerHTML = '<div class="up-title"></div><div class="up-file muted"></div><p class="up-msg"></p><div class="row up-actions">' +
      '<button type="button" class="small" data-act="hand"></button><button type="button" class="small" data-act="remove">Remove it</button>' +
      '<button type="button" class="small primary" data-act="keep">Keep as a document</button></div>';
    $(".up-title", it).textContent = j.title; $(".up-file", it).textContent = j.filename; $(".up-msg", it).textContent = j.message;
    if (j.lines?.length) {                      // one line per transaction the file was about
      const ul = document.createElement("ul"); ul.className = "up-lines";
      const shown = j.lines.length > 8 ? [...j.lines.slice(0, 8), `and ${j.lines.length - 8} more: see Details in the list of imported files`] : j.lines;
      for (const l of shown) { const li = document.createElement("li"); li.textContent = l; ul.append(li); }
      $(".up-msg", it).before(ul);
    }
    if (newer && ["unrecognised", "empty"].includes(j.kind)) {
      const h = document.createElement("p"); h.className = "up-msg up-newer";
      h.textContent = "A newer version of the app is available and may read this file: reload (button at the top) and drop it again.";
      $(".up-msg", it).after(h);
    }
    const rep = j.report && reportControl(j.title, j.report);
    if (rep) $(".up-actions", it).prepend(rep);
    $("[data-act=hand]", it).textContent = "Add transactions by hand";
    $("[data-act=hand]", it).addEventListener("click", () => go(j.url + "?from=" + from));
    $("[data-act=remove]", it).addEventListener("click", async () => {
      await api("POST", `/api/import/${j.id}/remove`); toast(`${j.filename} removed`); changed = true; it.remove(); finish();
    });
    $("[data-act=keep]", it).addEventListener("click", () => {
      if (j.kind !== "completed") toast(`${j.filename} kept under Documents`);
      changed = true; it.remove(); finish();
    });
    if (j.kind === "completed") {             // already applied: nothing to add by hand, nothing to undo here
      $("[data-act=hand]", it).remove(); $("[data-act=remove]", it).remove(); $("[data-act=keep]", it).textContent = "OK";
    }
    p.append(it);
  }
  dz.append(p);
  $("button.primary", p)?.focus();
}

async function uploadFiles(files, symbol = "") {
  if (!files.length) return;
  if (uploading) return toast(WAIT, true);
  window.acbCheckVersion?.();                  // quietly: shows the reload banner if a newer version was published
  uploadBusy(true);
  let last = null, failed = 0;
  const done = [], tally = { review: 0, there: 0, bad: 0 };
  try {
    for (const [i, f] of files.entries()) {
      uploadPanel(i, files.length, f.name, tally);
      await drawProgress();
      try {
        const r = await fetch("/api/upload", { method: "POST", body: f,
          headers: { "x-acb": "1", "x-filename": encodeURIComponent(f.name), "x-symbol": symbol } });
        const j = await r.json().catch(() => ({}));
        if (!r.ok) { failed++; tally.bad++; toast(`${f.name}: ${j.error || r.status}`, true, j.report ? reportControl("App error while uploading a file", { error: j.report }) : null); continue; }
        last = j; done.push(j);
        tally[!j.kind || j.kind === "rows" ? "review" : j.kind === "read" || j.kind === "completed" ? "there" : "bad"]++;
      } catch (e) { failed++; tally.bad++; toast(`${f.name}: ${e.message || e}`, true); }
    }
    uploadPanel(files.length - 1, files.length, "", tally, true);
    await drawProgress();
  } finally {
    uploadBusy(false);
  }
  if (!last) { uploadPanelClose(); const i = $("#fileinput"); if (i) i.value = ""; return; }   // nothing arrived: stay, keep the error
  const problems = done.filter((j) => j.kind && j.kind !== "rows"), waiting = done.length - problems.length;
  if (problems.length) {                     // a file the app can't read: maybe a newer version can (tab left open)
    const newer = window.acbCheckVersion ? await window.acbCheckVersion(true) : null;
    return uploadResults(problems, waiting, newer);
  }
  // one file: straight to its review, which returns here; several: stay, the list here links each review
  if (files.length === 1) go(last.url + "?from=" + ($("#dropzone")?.dataset.from || "import")); else reloadPage();
}
function initDropzone() {
  const dz = $("#dropzone"); if (!dz) return;
  const input = $("#fileinput");
  dz.addEventListener("click", () => { if (uploading) return toast(WAIT, true); input.click(); });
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

// Something to do as soon as a page opens (data-auto-post): then the page is shown again if it changed anything.
async function initAutoPost() {
  const el = $("[data-auto-post]"); if (!el) return;
  const url = el.dataset.autoPost; el.removeAttribute("data-auto-post");
  const j = await api("POST", url, {});
  if (j.changed && el.isConnected) reloadPage();
}

/* ---------------- import review ---------------- */
function initReview() {
  // Discard works whether or not any rows could be read (e.g. a PDF with nothing recognised).
  $("#discard-btn")?.addEventListener("click", async () => {
    if (!confirm("Discard this import? The file stays stored as a document.")) return;
    await api("POST", acbPath().replace("/import/", "/api/import/") + "/discard"); go(reviewBack());
  });
  const tbl = $("#review-table"); if (!tbl) return;
  const { rows, folds, columns, staged } = JSON.parse($("#rows-json").textContent);
  const cols = ["date", "kind", "symbol", "qty", "price", "fees", "amount", "currency", "account", "note"];
  const kinds = $$("#txn-dialog select[name=kind] option").map(o => o.value);
  const STATUS = { new: ["ok", "New"], already_imported: ["gray", "Already there"],
                   before_opening: ["gray", "Covered by history"], possible_duplicate: ["warn", "Possible duplicate"],
                   deleted_before: ["gray", "Deleted earlier"], other_security: ["gray", "Other security"] };
  const RESULT = { added: ["ok", "Added"], skipped: ["gray", "Not added"], already: ["gray", "Already there"], replaced: ["ok", "Replaced"] };
  const el = (tag, cls = "", text = "") => { const e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; };
  const pillFor = (cls, text) => { const p = el("span", "pill " + cls, text); p.style.marginRight = "4px"; return p; };
  const fileLink = x => {                       // the file a transaction came from, or where else it is from
    if (!x.file) return el("span", "", x.source.startsWith("manual:") ? "Entered by hand" : x.cells.account || "Your transactions");
    if (!x.doc) return el("span", "", x.file);
    const l = el("a", "", x.file); l.href = "/documents/" + x.doc; l.target = "_blank"; return l;
  };
  const openLink = x => { const b = el("button", "small", "Open"); b.type = "button"; b.title = "Open the transaction already there";
    b.addEventListener("click", () => openTxn(x.source)); return b; };
  const noteRow = (body, cls) => { const tr = el("tr", "row-note " + cls), td = el("td"), box = el("div", "note-box");
    td.colSpan = cols.length + 2; td.append(box); tr.append(td); body.append(tr); return box; };

  // The row and the transaction(s) it looks like, one above the other, with what differs highlighted.
  function comparison(td, r, tr, cb) {
    const used = columns.filter(([k]) => k !== "symbol" && (r.cells[k] || r.there.some(x => x.cells[k])));
    const line = (label, cells, from, open) => [["th", label], ...used.map(([k]) => ["td", cells[k] || "–", (r.diff || []).includes(k) ? "differs" : ""]),
                                                ["td", from, "from"], ["td", open || ""]];
    let grid = [["", ...used.map(c => c[1]), "From", ""].map(name => ["th", name]), line("This file", r.cells, tbl.dataset.file),
                ...r.there.map(x => line(x.here ? "Also in this file" : "Already there", x.cells, fileLink(x), x.here ? "" : openLink(x)))];
    if (innerWidth < 700) grid = grid[0].map((_, i) => grid.map(l => l[i]));       // phone: one column per transaction
    const t = el("table", "compare");
    for (const l of grid) { const row = el("tr"); for (const [tag, content, cls] of l) { const c = el(tag, cls || ""); c.append(content); row.append(c); } t.append(row); }
    const wrap = el("div", "compare-wrap"); wrap.append(t); td.append(wrap);
    const foot = el("div", "compare-foot"); foot.append(el("span", "", r.difference || r.why)); td.append(foot);
    if (!cb) return;
    const value = r.ask === "value";              // the same vest with two market values: which one to keep
    const skip = el("button", "small", value ? `Keep ${r.there[0].cells.price}` : "Same: skip it");
    const add = el("button", "small", value ? `Use ${r.cells.price} from this file` : "Different: add it");
    const show = () => { skip.setAttribute("aria-pressed", !cb.checked); add.setAttribute("aria-pressed", cb.checked); };
    for (const [b, on] of [[skip, false], [add, true]]) { b.type = "button";
      b.addEventListener("click", () => { cb.checked = on; cb.dispatchEvent(new Event("change")); }); foot.append(b); }
    cb.addEventListener("change", show); show();
  }
  // An ESPP purchase has two prices: the one paid (Amount) and the market value, which is the cost (Price). The box is left
  // empty while the file only gave the price paid. Follows what is typed.
  function esppLine(box, r, tr) {
    const inp = c => $(`[data-col=${c}]`, tr), num = c => parseFloat(inp(c).value.replace(/[$,\s]/g, "")) || 0;
    const sign = { USD: "US$", CAD: "C$" }, start = r.row.price, price = inp("price");
    if (!r.espp.known) { price.value = ""; price.placeholder = "FMV"; }
    const show = () => {
      const cur = inp("currency").value, money = v => (sign[cur] || cur + " ") + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      const paid = num("qty") > 0 && num("amount") > 0 ? num("amount") / num("qty") : 0, fmv = num("price"), known = fmv > 0 && Math.abs(fmv - paid) > 0.01;
      const strong = el("b", "", known ? money(fmv) : "missing");
      box.replaceChildren(paid ? `Paid ${money(paid)} · ` : "", "Market value (FMV) ", strong);
      if (!known) box.append(". It's your cost for tax, not the price paid. " + r.espp.fix + " Until then, the price paid is used and your ACB isn't final.");
      else if (paid > fmv) box.append(". That's lower than the price paid: please check it.");
      else box.append((paid ? ` · ${Math.round(100 * (1 - paid / fmv))}% discount` : "") + (r.espp.from && price.value === start ? ` (${r.espp.from})` : ""));
      box.closest("tr").classList.toggle("missing", !known || paid > fmv);
    };
    for (const c of ["qty", "price", "amount", "currency"]) inp(c).addEventListener("input", show);
    show();
  }
  // One line under a row that is already there: the transaction it repeats, and where that one came from.
  function thereLine(td, r) {
    if (!r.there.length || !/^(Already in your transactions|Already counted)/.test(r.why || "")) td.append(el("div", "", r.why || ""));
    for (const x of r.there) {
      const c = x.cells, d = el("div", "there");
      const what = [c.date, c.kind, [c.qty, c.symbol].filter(Boolean).join(" ") + (c.price ? ` at ${c.price}` : ""), c.price ? "" : c.amount, c.account];
      d.append(el("span", "", "Already there: " + what.filter(Boolean).join(" · ") + " · from "), fileLink(x), " ", openLink(x));
      td.append(d);
    }
    if (r.diff?.length) td.append(el("div", "", r.difference));
  }
  // What to do with a row already there: nothing unless you choose otherwise.
  function pickAction(td, r, tr, cb) {
    const foot = el("div", "compare-foot"), says = el("span");
    const LABEL = { keep: "Keep what's there", replace: "Replace with this file", add: "Add both" };
    const SAYS = { keep: "", replace: "This file's values will take the place of the transaction there. It's still counted once.",
                   add: "Both will be counted. Only for two different transactions: otherwise your shares and ACB will be wrong." };
    foot.setAttribute("role", "group"); foot.setAttribute("aria-label", "What to do with this row");
    const buttons = r.choices.map(k => { const b = el("button", "small", LABEL[k]); b.type = "button";
      b.addEventListener("click", () => { r.picked = k; cb.checked = k !== "keep"; cb.dispatchEvent(new Event("change")); show(); }); return [k, b]; });
    const show = () => { for (const [k, b] of buttons) b.setAttribute("aria-pressed", k === (r.picked || "keep"));
      says.textContent = SAYS[r.picked || "keep"]; saveLabel(); };
    foot.append(...buttons.map(([, b]) => b), says); td.append(foot); show();
  }
  function saveLabel() {                        // with a choice made (or to make), the button doesn't only add
    const b = $("#accept-btn"); if (!b) return;
    const only = rows.every(r => r.ask || r.status === "already_imported");
    b.textContent = rows.some(r => r.picked && r.picked !== "keep") || only && rows.some(r => r.ask) ? "Save my choices" : "Add ticked rows";
  }
  function addRow(body, r, i, folded) {
    const tr = el("tr"), plain = folded || !staged, c0 = el("td"); let cb = null;
    if (staged && !r.fixed) {
      cb = el("input"); cb.type = "checkbox"; cb.checked = r.include; cb.dataset.i = i; cb.style.minWidth = "auto";
      cb.setAttribute("aria-label", `Add ${r.cells.kind} of ${r.cells.date}`);
      cb.addEventListener("change", () => tr.classList.toggle("skip", !cb.checked)); c0.append(cb);
      tr.classList.toggle("skip", !r.include);
      if (folded && r.choices?.length) cb.hidden = true;       // buttons under the row instead: a tick doesn't say what it does
    }
    tr.append(c0);
    const cs = el("td");
    cs.append(pillFor(...((staged ? STATUS[r.status] : RESULT[r.replaced ? "replaced" : r.result || "already"]) || ["gray", r.status])));
    if (r.also_pending && staged) cs.append(pillFor("warn", r.also_pending === "AdjustedCostBase.ca" ? "Also from AdjustedCostBase.ca" : "Also in another upload"));
    if (r.completes) cs.append(pillFor("info", "Counted once"));
    if (r.odd) cs.append(pillFor("warn", "Looks odd"));
    tr.append(cs);
    for (const c of cols) {
      const val = r.row[c] ?? "", td = el("td");
      if (plain) { td.textContent = c === "currency" || c === "note" ? val : r.cells[c] || ""; td.title = val; if (["qty", "price", "fees", "amount"].includes(c)) td.className = "n"; }
      else {
        const opts = c === "kind" ? kinds : c === "currency" ? ["USD", "CAD"] : null;
        const inp = document.createElement(opts ? "select" : "input");
        if (opts) for (const o of (opts.includes(val) || !val ? opts : [val, ...opts])) inp.add(new Option(o, o));
        else if (["qty", "price", "fees", "amount"].includes(c)) inp.inputMode = "decimal";
        inp.value = val; inp.title = val; inp.dataset.col = c; inp.dataset.i = i; td.append(inp);
      }
      tr.append(td);
    }
    body.append(tr);
    if (r.odd) noteRow(body, "odd-note").textContent = r.odd.join(" ");      // looks odd next to the others
    if (r.espp && staged && !folded) esppLine(noteRow(body, "espp-note"), r, tr);
    if (folded) { const td = noteRow(body, "there-note"); thereLine(td, r); if (cb && r.choices?.length) pickAction(td, r, tr, cb); }
    else if (r.status === "possible_duplicate" && r.there.length) comparison(noteRow(body, "compare-note"), r, tr, cb);
    else if (r.why && staged) noteRow(body, "there-note").textContent = r.why;
  }
  const inFold = new Set(folds.flatMap(f => f.rows));
  const main = $("tbody", tbl), first = r => r.status === "possible_duplicate" ? 0 : 1;       // to check first
  rows.map((r, i) => [r, i]).filter(([, i]) => !inFold.has(i)).sort((x, y) => first(x[0]) - first(y[0]))
      .forEach(([r, i]) => addRow(main, r, i, false));
  for (const f of folds) {                      // rows already there: one closed line per file they came from
    const all = [...f.rows.map(i => [rows[i], i]), ...f.left.map(r => [r, null])].sort((x, y) => x[0].cells.date < y[0].cells.date ? -1 : 1);
    const head = el("tbody", "fold-head"), body = el("tbody", "fold-rows"), td = el("td"), b = el("button", "fold");
    td.colSpan = cols.length + 2; b.type = "button"; b.append(el("b", "", String(all.length)), " " + f.title);
    b.setAttribute("aria-expanded", "false"); body.hidden = true;
    b.addEventListener("click", () => { body.hidden = !body.hidden; b.setAttribute("aria-expanded", String(!body.hidden)); });
    const box = el("div", "note-box"); box.append(b); td.append(box); head.append(el("tr")); head.firstChild.append(td);
    all.forEach(([r, i]) => addRow(body, r, i, true)); tbl.append(head, body);
  }
  saveLabel();
  $("#accept-btn")?.addEventListener("click", async () => {
    const picked = [];
    for (const cb of $$("input[type=checkbox][data-i]", tbl)) {
      if (!cb.checked) continue;
      const i = +cb.dataset.i, row = { ...rows[i].row, _status: rows[i].status, _replace: rows[i].picked === "replace" };
      for (const inp of $$(`[data-i="${i}"][data-col]`, tbl)) row[inp.dataset.col] = inp.value.trim();
      picked.push(row);
    }
    const j = await api("POST", acbPath().replace("/import/", "/api/import/") + "/accept", { rows: picked });
    toast(`${j.added} added` + (j.replaced ? ` · ${j.replaced} replaced` : "") + (j.already ? ` · ${j.already} already there` : "") + (j.not_added ? ` · ${j.not_added} skipped` : ""));
    setTimeout(() => go(reviewBack()), 600);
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
    for (const r of $$("[data-tab-row]")) {
      const on = panels.length > 1 && r.dataset.tabRow === sym;
      r.classList.toggle("selected", on);
      r.querySelector("[data-tab-link]")?.setAttribute("aria-current", on ? "true" : "false");
    }
    try { localStorage.setItem("acb-dashboard-tab", sym); } catch (e) {}
    initCharts();
  };
  const pick = (sym) => { show(sym); $("#sym-charts")?.scrollIntoView({ behavior: "smooth", block: "nearest" }); };
  for (const a of $$("[data-tab-link]")) a.addEventListener("click", (ev) => { ev.preventDefault(); pick(a.dataset.tabLink); });
  // The whole row picks the chart; its own links (Check vs broker, Ledger) keep working.
  for (const r of $$("tr.pickable[data-tab-row]")) r.addEventListener("click", (ev) => {
    if (ev.target.closest("a, button, input, details")) return;
    pick(r.dataset.tabRow);
  });
  let saved = null; try { saved = localStorage.getItem("acb-dashboard-tab"); } catch (e) {}
  show(saved || panels[0].dataset.panel);
}

/* ---------------- year page ---------------- */
async function saveYear(year) {
  await api("POST", `/api/years/${year}`, { status: $("#year-status").value, notes: $("#year-notes").value });
  toast("Saved"); reloadPage();
}
async function fileYear(year) {
  await api("POST", `/api/years/${year}`, { status: "Filed", notes: $("#year-notes").value, filed_on: $("#year-filed").value || null });
  toast(`${year} marked as filed`); reloadPage();
}
// Settings: the tax rate follows the province, unless the person typed their own.
function initProvince() {
  const sel = $("#province"), rate = $("#marginal-rate"); if (!sel) return;
  const num = (v) => { const n = parseFloat(String(v).replace(",", ".")); return n > 0 && n <= 1 && !String(v).includes("%") ? n * 100 : n; };
  const top = () => sel.selectedOptions[0].dataset.top, name = () => sel.selectedOptions[0].textContent;
  let own = num(rate.value) !== num(top());
  const show = () => {
    $("#rate-note").textContent = own ? "Your own rate." : `Top combined rate in ${name()}. Lower income? Type your own rate.`;
    const b = $("#rate-reset"); b.hidden = !own; b.textContent = `Use ${name()}'s ${top()}`;
  };
  sel.addEventListener("change", () => { if (!own) rate.value = top(); else own = num(rate.value) !== num(top()); show(); });
  rate.addEventListener("input", () => { own = num(rate.value) !== num(top()); show(); });
  $("#rate-reset").addEventListener("click", () => { rate.value = top(); own = false; show(); });
  show();
}
async function saveSettings(ev) {
  ev.preventDefault(); const f = ev.target;
  await api("POST", "/api/settings", { designate_47_3: f.designate_47_3.checked, superficial_loss: f.superficial_loss.checked, fx_settlement: f.fx_settlement.checked,
    marginal_rate: f.marginal_rate.value, inclusion_rate: f.inclusion_rate.value, province: f.province.value });
  toast("Settings saved");
}
async function acbRestore(file) {
  if (!file) return;
  let data = new Uint8Array(await file.arrayBuffer());
  if (acbCrypto.isSealed(data)) {
    if (!acbCrypto.available()) return toast("This browser can't decrypt here: open the app over HTTPS or on localhost.", true);
    const opened = await askPassphrase({
      title: "Encrypted backup", intro: `Enter the passphrase of “${file.name}”.`, okLabel: "Unlock",
      check: async (pass) => { try { return { value: await acbCrypto.openFile(pass, data) }; } catch (e) { return { error: "Wrong passphrase, or the file is damaged." }; } } });
    if (!opened) return;
    data = opened;
  }
  if (!confirm(`Replace all current data with the backup "${file.name}"? A copy of the current data is kept first.`)) return;
  const r = await fetch("/api/restore", { method: "POST", body: data, headers: { "x-acb": "1" } });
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
  const e = f.elements; let day = "";
  const rate = () => {
    const usd = e.currency.value === "USD";
    $("#whatif-cur").textContent = usd ? "US$" : "C$"; e.fx.disabled = !usd;
    $("#whatif-rate").textContent = usd && e.fx.value ? `Exchange rate ${e.fx.value}${day ? `, Bank of Canada, ${day}` : ""} · ` : "";
  };
  const pick = () => {
    const o = e.symbol.selectedOptions[0]; e.currency.value = o.dataset.currency;
    $("#whatif-all").textContent = `Sell all ${o.dataset.held} shares`; $("#whatif-result").hidden = true; rate();
  };
  f.addEventListener("submit", runWhatif);
  e.symbol.addEventListener("change", pick);
  e.currency.addEventListener("change", rate);
  e.fx.addEventListener("input", () => { day = ""; rate(); });
  $("#whatif-all").addEventListener("click", () => { e.qty.value = e.symbol.selectedOptions[0].dataset.held; e.price.focus(); });
  $("#whatif-change").addEventListener("click", () => { const m = $("#whatif-more"); m.hidden = !m.hidden; });
  pick();
  try {
    const j = await api("GET", "/api/fx/USD");
    if (j.rate && !e.fx.value) { e.fx.value = j.rate; day = j.date; rate(); }
  } catch (err) {}
}
async function runWhatif(ev) {
  ev.preventDefault();
  const e = ev.target.elements, out = $("#whatif-result");
  const body = { symbol: e.symbol.value, qty: e.qty.value.trim(), price: e.price.value.trim(), currency: e.currency.value,
                 fx: e.currency.value === "CAD" ? "" : e.fx.value.trim() };
  const r = await api("POST", "/api/whatif", body);
  const esc = (t) => String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  const tile = (label, value, cls = "") => `<div class="card tile"><div class="label">${label}</div><div class="value ${cls}">${esc(value)}</div></div>`;
  out.innerHTML = `<div class="grid g4">
      ${tile("Proceeds (CAD)", r.proceeds)}
      ${tile(`ACB of the shares sold (C$${esc(r.acb_per_share)}/sh)`, r.acb)}
      ${tile(r.denied !== "0.00" ? `Capital loss you can claim (C$${esc(r.denied)} denied for now)` : r.loss ? "Capital loss" : "Capital gain", r.gain, r.negative ? "neg" : "")}
      ${tile(`Est. tax (${esc(r.inclusion)} taxable × ${esc(r.marginal_rate)})`, r.tax)}
    </div>
    <p class="muted" style="font-size:12px">Tax year ${r.tax_year} (settlement date). A rough estimate: your real rate depends on your other income.</p>
    ${r.notes.map((n) => `<div class="check"><span class="pill ${n.level === "tip" ? "ok" : n.level}">${{ error: "Fix", warn: "Review", info: "Note", tip: "When" }[n.level]}</span><div>${esc(n.text)}</div></div>`).join("")}`;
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
// "What's new" box after an update: only the major changes this browser hasn't said "Got it" to (none on a first visit).
function whatsNew() {
  const el = $("#whatsnew"); if (!el) return;
  const KEY = "acb-seen-news", OLD_KEY = "acb-seen-notes", items = [...el.querySelectorAll("[data-news]")];
  let seen = null, old = null;
  try { seen = localStorage.getItem(KEY); old = localStorage.getItem(OLD_KEY); } catch (e) { return; }
  try { seen = seen && JSON.parse(seen); } catch (e) { seen = null; }
  if (!Array.isArray(seen)) seen = null;
  const remember = () => { try {
    localStorage.setItem(KEY, JSON.stringify([...new Set([...(seen || []), ...items.map((i) => i.dataset.news)])]));
    localStorage.removeItem(OLD_KEY);
  } catch (e) {} };
  if (!seen && !old) return remember();
  if (!seen) {             // up to 2026-12-22 the app remembered "date-number of items": what that day's list had by then
    const m = /^2026-12-22-(\d+)$/.exec(old), had = m ? Number(m[1]) : 0;
    seen = items.filter((i) => i.dataset.at && Number(i.dataset.at) <= had).map((i) => i.dataset.news);
  }
  const fresh = items.filter((i) => !seen.includes(i.dataset.news));
  if (!fresh.length) return remember();
  for (const i of items) i.hidden = !fresh.includes(i);
  for (const s of el.querySelectorAll("section")) s.hidden = !s.querySelector("li:not([hidden])");
  el.hidden = false;
  $("#whatsnew-close").addEventListener("click", () => { remember(); el.hidden = true; });
}

/* ---------------- quick start + import page tabs ---------------- */
function initQuickstart() {
  for (const list of $$("[data-tabs]")) {
    const box = list.parentElement;
    for (const b of $$("[data-tab]", list)) b.addEventListener("click", () => {
      for (const o of $$("[data-tab]", list)) o.setAttribute("aria-selected", o === b ? "true" : "false");
      for (const p of $$("[data-panel]", box)) p.hidden = p.dataset.panel !== b.dataset.tab;
      if (acbPath() === "/import") try { sessionStorage.setItem("acb-import-tab", b.dataset.tab); } catch (e) {}
    });
    // The Import page stays on the tab you were on, unless the link that opened it asks for a broker.
    let kept = null; try { kept = sessionStorage.getItem("acb-import-tab"); } catch (e) {}
    if (kept && acbPath() === "/import" && !acbQuery().get("broker")) $$("[data-tab]", list).find((b) => b.dataset.tab === kept)?.click();
  }
  for (const b of $$("[data-qs-skip]")) b.addEventListener("click", async () => {
    const skip = b.dataset.qsSkip === "1";
    await api("POST", "/api/quickstart", { [b.dataset.qsStep === "lock" ? "skip_lock" : "skip_check"]: skip });
    await reloadPage(); toast(skip ? "Step skipped: you can undo it at any time." : "Skip undone.");
  });
  const f = $("#qs-brokers"); if (!f) return;
  f.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const brokers = $$("input[name=broker]:checked", f).map(i => i.value);
    if (!brokers.length) return toast("Tick at least one: the brokers or plans that ever held your shares.", true);
    const province = f.province.value;
    if (!province) { f.province.focus(); return toast("Choose your province or territory.", true); }
    await api("POST", "/api/quickstart", { brokers, province });
    await reloadPage(); toast("Saved: the next steps now show only what you need.");
    $("#step-files")?.scrollIntoView({ behavior: "smooth", block: "start" });
  });
}

window.acbInit = () => {
  initReport(); initDropzone(); initQuickstart();
  try { initReview(); } catch (e) {              // never an empty table: say it, and don't let anything be added
    console.error(e); $("#accept-btn")?.remove();
    const p = document.createElement("div"); p.className = "hint-box backup-warn"; p.id = "review-broken"; p.setAttribute("role", "alert");
    p.textContent = "The rows of this file can't be shown. Your data is fine and nothing was added. Reload the page; if it happens again, close every ACB Tracker tab and open it again.";
    $("#review-table")?.before(p);
  }
  initCharts(); initSymbolTabs(); localTimes(); versionTag(); whatsNew(); initAutoPost();
  $("#reset-form")?.addEventListener("submit", acbReset);
  initWhatif(); initProvince();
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
  if (word !== "ERASE") return toast("Type ERASE in capitals in the box to confirm", true);
  if (!confirm("Erase all your data now? This can't be undone without a backup.")) return;
  await api("POST", "/api/reset", { confirm: word });
  try {                                     // what this page remembers: dashboard tab, privacy toggle, notes seen
    for (const s of [localStorage, sessionStorage]) for (const k of Object.keys(s)) if (k.startsWith("acb-")) s.removeItem(k);
  } catch (e) {}
  toast("All data erased");
  if (window.acbVault && window.acbVault.wipe) {    // browser edition: passphrase lock off, start again as a first visit
    await window.acbVault.wipe();
    location.replace(location.pathname + location.search);   // one navigation: changing the hash first starts a
    return;                                                   // page render that can cancel a reload
  }
  setTimeout(() => go("/"), 600);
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
  try { const j = await api("POST", b.dataset.post, b.dataset.body ? JSON.parse(b.dataset.body) : {}); toast(j.message || "Done"); reloadPage(); } finally { b.disabled = false; }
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
    + "|\\b\\d+ (?:events?|transactions?|imports?|documents?|files?|sales?|issues?)\\b)", // rules, times, counts: keep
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


/* ---------------- encryption: AES-256-GCM with a key made from a passphrase (PBKDF2-SHA256) ----------------
   Used for encrypted backups (both editions) and the passphrase lock (browser edition, see bridge.js). Everything
   happens in this browser with its built-in Web Crypto: the passphrase and the key never leave it. */
const acbCrypto = window.acbCrypto = (() => {
  const ITERATIONS = 600000, te = new TextEncoder(), td = new TextDecoder();
  const MAGIC = "ACB Tracker encrypted backup v1\n";
  const available = () => !!(window.isSecureContext && window.crypto && crypto.subtle);
  const random = (n) => crypto.getRandomValues(new Uint8Array(n));
  const b64 = (u8) => { let s = ""; for (let i = 0; i < u8.length; i++) s += String.fromCharCode(u8[i]); return btoa(s); };
  const unb64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
  async function deriveKey(pass, salt, iterations = ITERATIONS) {
    const base = await crypto.subtle.importKey("raw", te.encode(pass.normalize("NFC")), "PBKDF2", false, ["deriveKey"]);
    return crypto.subtle.deriveKey({ name: "PBKDF2", hash: "SHA-256", salt, iterations }, base,
                                   { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
  }
  const params = (iv, aad) => ({ name: "AES-GCM", iv, ...(aad ? { additionalData: te.encode(aad) } : {}) });
  async function encrypt(key, data, aad) {
    const iv = random(12);
    return { iv, ct: new Uint8Array(await crypto.subtle.encrypt(params(iv, aad), key, data)) };
  }
  async function decrypt(key, iv, ct, aad) {
    return new Uint8Array(await crypto.subtle.decrypt(params(iv, aad), key, ct));
  }
  // Backup file: a readable first line, a JSON line with the parameters, then the encrypted zip.
  async function sealFile(pass, data) {
    const salt = random(16), key = await deriveKey(pass, salt);
    const { iv, ct } = await encrypt(key, data, MAGIC);
    const head = te.encode(MAGIC + JSON.stringify({ cipher: "AES-256-GCM", kdf: "PBKDF2-SHA256", iterations: ITERATIONS,
                                                    salt: b64(salt), iv: b64(iv) }) + "\n");
    const out = new Uint8Array(head.length + ct.length); out.set(head); out.set(ct, head.length);
    return out;
  }
  const isSealed = (bytes) => td.decode(bytes.subarray(0, MAGIC.length)) === MAGIC;
  async function openFile(pass, bytes) {
    const end = bytes.indexOf(10, MAGIC.length);
    const h = JSON.parse(td.decode(bytes.subarray(MAGIC.length, end)));
    if (h.cipher !== "AES-256-GCM" || h.kdf !== "PBKDF2-SHA256") throw new Error("Unknown encryption");
    const key = await deriveKey(pass, unb64(h.salt), h.iterations);
    return decrypt(key, unb64(h.iv), bytes.subarray(end + 1), MAGIC);
  }
  return { available, random, b64, unb64, deriveKey, encrypt, decrypt, sealFile, openFile, isSealed, ITERATIONS };
})();

// A small dialog asking for a passphrase. confirm: ask twice (a new passphrase); ack: a checkbox that must be ticked;
// check(pass) -> {value} to close with that value, or {error} to stay open; extra: a second button {label, value}.
function askPassphrase({ title, intro = "", confirm = false, ack = "", okLabel = "OK", check = null, extra = null }) {
  return new Promise((resolve) => {
    const d = document.createElement("dialog");
    d.className = "pass-dialog";
    d.innerHTML = `<form method="dialog"><div class="head"><b></b></div><div class="body">
        <p class="intro"></p>
        <label>Passphrase<input name="pass" type="password" required autocomplete="${confirm ? "new-password" : "current-password"}"></label>
        ${confirm ? `<label>Type it again<input name="pass2" type="password" required autocomplete="new-password"></label>
                     <p class="muted small">At least 10 characters. Four random words are easy to remember and hard to guess.</p>` : ""}
        <label class="show"><input type="checkbox" name="show"> Show what I type</label>
        ${ack ? `<label class="show ack"><input type="checkbox" name="ack" required> <span></span></label>` : ""}
        <p class="err" role="alert"></p></div>
      <div class="foot">${extra ? `<button type="button" class="extra"></button><span class="spacer"></span>` : ""}
        <button type="button" class="cancel">Cancel</button><button class="primary ok"></button></div></form>`;
    d.querySelector(".head b").textContent = title;
    d.querySelector(".intro").textContent = intro;
    d.querySelector(".ok").textContent = okLabel;
    if (ack) d.querySelector(".ack span").textContent = ack;
    if (extra) d.querySelector(".extra").textContent = extra.label;
    const f = d.querySelector("form"), err = d.querySelector(".err");
    const done = (v) => { d.close(); d.remove(); resolve(v); };
    f.show.addEventListener("change", () => { for (const n of ["pass", "pass2"]) if (f[n]) f[n].type = f.show.checked ? "text" : "password"; });
    d.querySelector(".cancel").addEventListener("click", () => done(null));
    d.addEventListener("cancel", (e) => { e.preventDefault(); done(null); });
    if (extra) d.querySelector(".extra").addEventListener("click", () => done(extra.value));
    f.addEventListener("submit", async (e) => {
      e.preventDefault();
      const pass = f.pass.value;
      if (confirm && pass.length < 10) return (err.textContent = "Use at least 10 characters.");
      if (confirm && pass !== f.pass2.value) return (err.textContent = "The two passphrases are different.");
      if (!check) return done(pass);
      const ok = d.querySelector(".ok"); ok.disabled = true; err.textContent = "Checking…";
      const r = await check(pass);
      ok.disabled = false;
      if (r && r.error) { err.textContent = r.error; f.pass.select(); return; }
      done(r ? r.value : pass);
    });
    document.body.append(d);
    d.showModal();
    f.pass.focus();
  });
}

function downloadBytes(bytes, name, type = "application/octet-stream") {
  const href = URL.createObjectURL(new Blob([bytes], { type }));
  const a = document.createElement("a"); a.href = href; a.download = name;
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(href), 120000);
}

// Backups: encrypted with a passphrase unless the person explicitly asks for a plain zip.
async function acbBackup() {
  let pass = null;
  if (acbCrypto.available()) {
    pass = await askPassphrase({
      title: "Download an encrypted backup", okLabel: "Download encrypted backup", confirm: true,
      intro: "Choose a passphrase for this backup file. You'll need it to restore the backup, and nobody can recover it " +
             "if it's forgotten: keep it in a password manager or somewhere safe.",
      extra: { label: "Without a passphrase…", value: "\u0000plain" } });
    if (pass === null) return;
  }
  if (pass === null || pass === "\u0000plain") {
    const why = acbCrypto.available() ? "" : "This browser can't encrypt here (it needs HTTPS or localhost). ";
    if (!confirm(why + "Download a backup WITHOUT a passphrase? Anyone who gets the file can read all your data.")) return;
    pass = null;
  }
  toast(pass ? "Encrypting the backup…" : "Preparing the backup…");
  const r = await fetch(pass ? "/backup.zip?encrypted=1" : "/backup.zip");
  if (!r.ok) return toast(`Backup failed (error ${r.status})`, true);
  const zip = new Uint8Array(await r.arrayBuffer());
  const name = ((r.headers.get("content-disposition") || "").match(/filename="([^"]+)"/) || [])[1] || "ACB_backup.zip";
  if (pass) downloadBytes(await acbCrypto.sealFile(pass, zip), name.replace(/\.zip$/, "_encrypted.acbbackup"));
  else downloadBytes(zip, name, "application/zip");
  await window.acbPersist?.();                      // browser edition: keep the "last backup" date
  toast(pass ? "Encrypted backup downloaded" : "Backup downloaded");
  setTimeout(reloadPage, 900);
}
document.addEventListener("click", (e) => {
  const a = e.target.closest?.('a[href^="/backup.zip"]');
  if (!a || e.button !== 0 || e.metaKey || e.ctrlKey) return;
  e.preventDefault();
  acbBackup();
});

// Settings > Passphrase lock (browser edition only; window.acbVault comes from bridge.js).
function initLockPanel() {
  const panel = $("#lock-panel");
  if (!panel) return;
  const v = window.acbVault;
  if (!v || !acbCrypto.available()) {
    panel.innerHTML = `<p style="margin:0" class="muted">The passphrase lock needs a browser with Web Crypto over HTTPS.</p>`;
    return;
  }
  const on = v.state() === "on";
  panel.innerHTML = on
    ? `<p style="margin-top:0"><span class="pill ok">On</span> Your data in this browser is encrypted. The app asks for your
         passphrase each time it opens; closing the tab locks it again.</p>
       <div class="row"><button type="button" id="lock-change">Change passphrase</button><button type="button" id="lock-off">Turn off</button></div>`
    : `<p style="margin-top:0"><span class="pill">Off</span> Your data in this browser is not encrypted: anyone who can use this
         computer account can open this page and see it.</p>
       <p class="muted small">With the lock on, the data is stored encrypted (AES-256) and the app asks for your passphrase each time
         it opens. <b>If you forget the passphrase, the data can't be recovered</b>, except from a backup: download an
         encrypted backup first.</p>
       <div class="row"><button type="button" class="primary" id="lock-on">Turn on the passphrase lock</button></div>`;
  const settle = async (job, msg) => {         // run, redraw the page, then say how it went
    let error = null;
    try { await job; } catch (e) { error = String(e.message || e); }
    await reloadPage();
    toast(error || msg, !!error);
  };
  const current = (title) => askPassphrase({ title, intro: "Enter your current passphrase.", okLabel: "Continue",
    check: async (p) => ((await v.verify(p)) ? { value: p } : { error: "That's not the current passphrase." }) });
  $("#lock-on")?.addEventListener("click", async () => {
    const pass = await askPassphrase({ title: "Turn on the passphrase lock", confirm: true, okLabel: "Encrypt my data",
      intro: "The app will ask for this passphrase each time it opens in this browser.",
      ack: "I understand that if I forget it, my data can only be recovered from a backup." });
    if (!pass) return;
    toast("Encrypting your data…");
    await settle(v.enable(pass), "Passphrase lock on: your data is encrypted");
  });
  $("#lock-change")?.addEventListener("click", async () => {
    if (!(await current("Change passphrase"))) return;
    const pass = await askPassphrase({ title: "New passphrase", confirm: true, okLabel: "Change passphrase" });
    if (!pass) return;
    await settle(v.enable(pass), "Passphrase changed");
  });
  $("#lock-off")?.addEventListener("click", async () => {
    if (!(await current("Turn off the passphrase lock"))) return;
    if (!confirm("Store your data in this browser without encryption?")) return;
    await settle(v.disable(), "Passphrase lock off");
  });
}
{
  const init = window.acbInit;
  window.acbInit = () => { init(); initLockPanel(); };
}
// Drop-down menus (Export): open towards the side with room.
document.addEventListener("toggle", (ev) => {
  const list = ev.target.matches?.("details.menu[open]") && $(".menu-list", ev.target); if (!list) return;
  list.classList.remove("from-right");
  list.classList.toggle("from-right", list.getBoundingClientRect().right > document.documentElement.clientWidth - 8);
}, true);
// Drop-down menus: close when something else is clicked, or an item is chosen.
document.addEventListener("click", (ev) => {
  for (const m of $$("details.menu[open]")) if (!m.contains(ev.target) || ev.target.closest(".menu-list a")) m.open = false;
});

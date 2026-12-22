// ACB Tracker, browser edition.
// Starts Python in the browser (Pyodide), loads the app, and routes its pages, forms, downloads and
// API calls to it. There is no server: data is kept in this browser's IndexedDB (mounted at /idb).
window.ACB_BROWSER = true;

// Everything is bundled with the app (scripts/build_web.py): no CDN or PyPI needed at run time.
const PYODIDE_URL = new URL("pyodide/", location.href).href;
const PYODIDE_PACKAGES = ["micropip", "jinja2", "pydantic", "ssl"];
const WHEEL_URLS = (window.ACB_WHEELS || []).map((w) => new URL(w, location.href).href);

let py = null;      // Pyodide instance
let acb = null;     // the acb.browser Python module

function bootStatus(msg, pct) {
  const s = document.getElementById("boot-status"), b = document.getElementById("boot-bar");
  if (s) s.textContent = msg;
  if (b && pct != null) b.style.width = pct + "%";
}
// The app itself, only if it's the version this page was published with.
async function appPackage() {
  for (const cache of ["default", "reload"]) {
    const zip = await (await realFetch(`acb.zip?v=${window.ACB_VERSION}`, { cache })).arrayBuffer();
    if (!window.crypto?.subtle) return zip;             // (not available on a plain http address)
    const sha = [...new Uint8Array(await crypto.subtle.digest("SHA-256", zip))].map(b => b.toString(16).padStart(2, "0")).join("");
    if (sha === window.ACB_ZIP_SHA) return zip;
  }
  return null;
}

function bootError(e) {
  const s = document.getElementById("boot-status");
  if (!s) return toast(String(e), true);
  s.className = "err";
  s.textContent = "Sorry, the app could not start.\n\n" + (e && e.message ? e.message : e) +
    "\n\nPlease reload the page. If it keeps failing, try another browser (Chrome, Edge or Firefox) " +
    "or turn off content blockers for this site.";
}

// ---------- persistence (IndexedDB) ----------
// Two ways to keep /idb between visits:
//  - "idbfs" (default): Emscripten's IDBFS, files stored as they are in IndexedDB "/idb".
//  - "vault" (once the passphrase lock has been used): our own IndexedDB "acb-vault", one record per file, each
//    encrypted with AES-256-GCM (key from the passphrase, never stored) or, after the lock is turned off, plain.
//    Records are written under a generation number; switching (lock on, new passphrase, lock off) writes a complete
//    new generation first, then flips the "meta" record in one step, then deletes the old one. An interruption
//    therefore always leaves one complete, readable copy.
let syncChain = Promise.resolve();
const queue = (job) => (syncChain = syncChain.then(job, job));
function idbfsSync(populate) {
  // populate=true: IndexedDB -> memory (at start); false: memory -> IndexedDB (after every change)
  return new Promise((res, rej) => py.FS.syncfs(populate, (err) => (err ? rej(err) : res())));
}

const VAULT_DB = "acb-vault", IDBFS_DB = "/idb", SMALL = 1 << 20;
const vault = { db: null, meta: null, key: null, stamps: new Map() };   // stamps: path -> what was last saved

const reqP = (r) => new Promise((res, rej) => { r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error); });
const txDone = (tx) => new Promise((res, rej) => { tx.oncomplete = res; tx.onerror = tx.onabort = () => rej(tx.error || new Error("IndexedDB write failed")); });
function openVaultDb() {
  const r = indexedDB.open(VAULT_DB, 1);
  r.onupgradeneeded = () => { r.result.createObjectStore("meta"); r.result.createObjectStore("files"); };
  return reqP(r);
}
const metaGet = () => reqP(vault.db.transaction("meta").objectStore("meta").get("meta"));
function deleteDb(name) {
  return new Promise((res) => { const r = indexedDB.deleteDatabase(name); r.onsuccess = r.onerror = r.onblocked = () => res(); });
}
async function dropIdbfs() {                       // the unencrypted copy, once the vault holds everything
  const fs = py && py.FS.filesystems.IDBFS;
  if (fs && fs.dbs && fs.dbs[IDBFS_DB]) { fs.dbs[IDBFS_DB].close(); delete fs.dbs[IDBFS_DB]; }
  await deleteDb(IDBFS_DB);
}

function walk(dir = "/idb", out = []) {
  for (const name of py.FS.readdir(dir)) {
    if (name === "." || name === "..") continue;
    const path = `${dir}/${name}`, st = py.FS.stat(path);
    if (py.FS.isDir(st.mode)) { out.push({ path, dir: true }); walk(path, out); }
    else out.push({ path, size: st.size, mtime: +st.mtime });
  }
  return out;
}
async function stampOf(e) {
  if (e.dir) return "dir";
  if (e.size >= SMALL) return `${e.size}:${e.mtime}`;          // documents: written once, under their hash
  const h = new Uint8Array(await crypto.subtle.digest("SHA-256", py.FS.readFile(e.path)));
  return acbCrypto.b64(h);
}
const recKey = (gen, path) => `${gen}:${path}`;
async function sealRecord(key, e) {
  if (e.dir) return { dir: true };
  const data = py.FS.readFile(e.path);
  if (!key) return { data };
  const { iv, ct } = await acbCrypto.encrypt(key, data, e.path);
  return { iv, ct };
}

// Save what changed since the last save (only the files whose stamp differs) into generation `gen`.
async function vaultSave(key = vault.key, gen = vault.meta.gen, stamps = vault.stamps) {
  const entries = walk(), seen = new Set(), puts = [];
  for (const e of entries) {
    seen.add(e.path);
    const st = await stampOf(e);
    if (stamps.get(e.path) !== st) puts.push([e, st, await sealRecord(key, e)]);
  }
  const gone = [...stamps.keys()].filter((p) => !seen.has(p));
  if (!puts.length && !gone.length) return;
  const tx = vault.db.transaction("files", "readwrite"), store = tx.objectStore("files");
  for (const [e, , rec] of puts) store.put(rec, recKey(gen, e.path));
  for (const p of gone) store.delete(recKey(gen, p));
  await txDone(tx);
  for (const [e, st] of puts) stamps.set(e.path, st);
  for (const p of gone) stamps.delete(p);
}

// Write everything as a new generation, then make it the current one, then delete the others.
async function vaultSwitch(key, metaExtra) {
  const gen = (vault.meta ? vault.meta.gen : 0) + 1, stamps = new Map();
  await vaultSave(key, gen, stamps);
  const meta = { gen, files: stamps.size, ...metaExtra };
  const tx = vault.db.transaction("meta", "readwrite");
  tx.objectStore("meta").put(meta, "meta");
  await txDone(tx);
  vault.meta = meta; vault.key = key; vault.stamps = stamps;
  await vaultPrune();
  await dropIdbfs();
}
async function vaultPrune() {                       // records of any other generation (an old copy, or an interrupted switch)
  const keep = vault.meta ? `${vault.meta.gen}:` : "\u0000";
  const tx = vault.db.transaction("files", "readwrite"), store = tx.objectStore("files");
  const keys = await reqP(store.getAllKeys());
  for (const k of keys) if (!String(k).startsWith(keep)) store.delete(k);
  await txDone(tx);
}

async function keyFor(pass, meta = vault.meta) {
  const key = await acbCrypto.deriveKey(pass, acbCrypto.unb64(meta.salt), meta.iterations);
  try { await acbCrypto.decrypt(key, meta.check.iv, meta.check.ct, "acb-vault"); return key; } catch (e) { return null; }
}
async function vaultLoad() {
  const tx = vault.db.transaction("files"), store = tx.objectStore("files");
  const prefix = `${vault.meta.gen}:`;
  const range = IDBKeyRange.bound(prefix, prefix + "\uffff");
  const [keys, recs] = await Promise.all([reqP(store.getAllKeys(range)), reqP(store.getAll(range))]);
  const files = [];
  for (let i = 0; i < keys.length; i++) {
    const path = String(keys[i]).slice(prefix.length), r = recs[i];
    if (r.dir) { py.FS.mkdirTree(path); continue; }
    const data = r.data || await acbCrypto.decrypt(vault.key, r.iv, r.ct, path);   // throws if tampered with
    files.push([path, data]);
  }
  for (const [path, data] of files) {
    py.FS.mkdirTree(path.slice(0, path.lastIndexOf("/")));
    py.FS.writeFile(path, data);
  }
  vault.stamps = new Map();
  for (const e of walk()) vault.stamps.set(e.path, await stampOf(e));
}

const persist = () => queue(() => (vault.meta ? vaultSave() : idbfsSync(false))).catch((e) => {
  console.error(e); toast("Couldn't save your changes in this browser: " + (e.message || e), true);
});
window.acbPersist = persist;

// For Settings > Passphrase lock (app.js).
window.acbVault = {
  state: () => (vault.meta && vault.meta.salt ? "on" : "off"),
  verify: async (pass) => !!(vault.meta && vault.meta.salt && (await keyFor(pass))),
  enable: (pass) => queue(async () => {           // also used to change the passphrase
    const salt = acbCrypto.random(16), key = await acbCrypto.deriveKey(pass, salt);
    const check = await acbCrypto.encrypt(key, new TextEncoder().encode("acb-vault-ok"), "acb-vault");
    await vaultSwitch(key, { salt: acbCrypto.b64(salt), iterations: acbCrypto.ITERATIONS, check });
  }),
  disable: () => queue(() => vaultSwitch(null, {})),
  // Erase all (Settings > Start over), once the Python side has deleted the data: also delete this browser's stored
  // copy, encrypted or not, so the passphrase lock is off too and the next start is a first visit. Reload after it.
  wipe: () => queue(async () => {
    if (vault.db) { vault.db.close(); vault.db = null; }
    vault.meta = null; vault.key = null; vault.stamps = new Map();
    await dropIdbfs(); await deleteDb(VAULT_DB);
  }),
};

// Unlock screen (index.html): resolves once the right passphrase is entered.
function askUnlock() {
  return new Promise((resolve) => {
    const f = document.getElementById("unlock"), err = document.getElementById("unlock-err");
    document.getElementById("boot-progress").hidden = true;
    f.hidden = false;
    f.pass.focus();
    f.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = f.querySelector("button"); btn.disabled = true; err.textContent = "Checking…";
      const key = await keyFor(f.pass.value);
      btn.disabled = false;
      if (!key) { err.textContent = "That passphrase isn't right."; f.pass.select(); return; }
      err.textContent = "";
      f.hidden = true;
      document.getElementById("boot-progress").hidden = false;
      resolve(key);
    });
    document.getElementById("unlock-forgot").addEventListener("click", async (e) => {
      e.preventDefault();
      const word = prompt("Without the passphrase your data can't be opened. You can erase it from this browser and " +
                          "start over (then restore a backup from Settings).\n\nType ERASE to delete all ACB Tracker data in this browser:");
      if ((word || "").trim().toUpperCase() !== "ERASE") return;
      vault.db.close();
      await deleteDb(VAULT_DB); await deleteDb(IDBFS_DB);
      location.reload();
    });
  });
}

// ---------- requests to the Python app ----------
async function call(method, url, body = null, headers = {}) {
  // Whether the passphrase lock is on: only this page knows, and Quick start suggests it while it's off.
  const pyHeaders = py.toPy({ ...headers, "x-acb-lock": vault.meta && vault.meta.salt ? "on" : "off" });
  let res;
  try {
    res = await acb.handle(method, url, body, pyHeaders);
  } finally {
    pyHeaders.destroy();
  }
  const [status, hdrs, data] = res.toJs();
  res.destroy();
  return { status, headers: new Headers(hdrs), body: data };
}

// app.js talks to "/api/..." with fetch(): answer those calls in-browser.
const realFetch = window.fetch.bind(window);
window.fetch = async (input, init = {}) => {
  const url = typeof input === "string" ? input : input.url;
  if (!acb || !url.startsWith("/") || url.startsWith("//")) return realFetch(input, init);
  const method = (init.method || "GET").toUpperCase();
  let body = null;
  if (init.body != null) {
    body = typeof init.body === "string" ? new TextEncoder().encode(init.body)
                                          : new Uint8Array(await new Response(init.body).arrayBuffer());
  }
  const headers = init.headers instanceof Headers ? Object.fromEntries(init.headers) : (init.headers || {});
  const r = await call(method, url, body, headers);
  if (method !== "GET") await persist();
  return new Response(r.body, { status: r.status, headers: r.headers });
};

// ---------- pages (address kept after "#", e.g. #/transactions?year=2026) ----------
// An address may end with a section to scroll to (#/settings#drip). Only a section (#health): it's on the dashboard.
const currentUrl = () => { const h = location.hash.slice(1); return h.startsWith("/") ? h : h ? "/#" + h : "/"; };

function scrollToSection(id) {
  const el = id && document.getElementById(id);
  if (el) el.scrollIntoView({ block: "start" });
  return !!el;
}

async function render(url, { scroll = true } = {}) {
  const [path, section] = url.split("#");
  const r = await call("GET", path || "/");
  const html = new TextDecoder().decode(r.body);
  const doc = new DOMParser().parseFromString(html, "text/html");
  document.title = doc.title || "ACB Tracker";
  document.body.innerHTML = doc.body.innerHTML;
  for (const old of document.body.querySelectorAll("script")) {
    if (old.src) { old.remove(); continue; }                          // app.js is already loaded
    if (old.type && old.type !== "text/javascript" && old.type !== "module") continue;   // JSON data blocks
    const s = document.createElement("script");
    s.textContent = old.textContent;
    old.replaceWith(s);
  }
  window.acbInit();
  if (newerVersion) showUpdateBanner();
  if (scroll && !scrollToSection(section)) window.scrollTo(0, 0);
}

// ---------- a newer version published while this tab is open ----------
// The app's code is loaded once per visit: a tab left open keeps the version it started with. Check quietly (when
// the tab comes back into view, and when files are dropped) whether the site now serves another version.
let newerVersion = null, lastVersionCheck = 0;
async function checkVersion(force = false) {
  if (newerVersion || !acb) return newerVersion;
  if (!force && Date.now() - lastVersionCheck < 5 * 60_000) return null;
  lastVersionCheck = Date.now();
  try {
    const html = await (await realFetch(`index.html?check=${Date.now()}`, { cache: "no-store" })).text();
    const m = html.match(/ACB_VERSION = "([0-9a-f]{6,})"/);
    if (m && m[1] !== window.ACB_VERSION) { newerVersion = m[1]; showUpdateBanner(); }
  } catch (e) { /* offline: try again later */ }
  return newerVersion;
}
function showUpdateBanner() {
  if (document.getElementById("update-banner")) return;
  const b = document.createElement("div");
  b.id = "update-banner"; b.className = "update-banner"; b.setAttribute("role", "status");
  b.innerHTML = '<span>A new version of ACB Tracker is available.</span> <button type="button" class="small primary">Reload</button>' +
                '<span class="muted">Your data stays in this browser.</span>';
  b.querySelector("button").addEventListener("click", async () => {
    if (window.acbBusy) return toast("Wait for the upload to finish: leaving now would stop it.", true);
    await syncChain;                                   // the last save is written before reloading
    location.reload();
  });
  document.body.prepend(b);
}
window.acbCheckVersion = checkVersion;
document.addEventListener("visibilitychange", () => { if (!document.hidden) checkVersion(); });

window.acbGo = (url) => {
  if (url === null) return render(currentUrl(), { scroll: false });   // reload the current page
  if ("#" + url === location.hash) return render(url);
  location.hash = url;                                                 // -> hashchange -> render
};

window.acbSetMode = async (mode) => {
  document.body.innerHTML = `<div class="boot"><div class="card"><h1>ACB Tracker</h1><div class="muted">` +
    (mode === "demo" ? "Preparing the demo portfolio…" : "Loading your data…") + `</div></div></div><div id="toast"></div>`;
  await new Promise((r) => setTimeout(r, 50));                         // let the message paint
  try {
    acb.set_mode(mode);
    await persist();
  } catch (e) {
    toast(String(e), true);
  }
  if (location.hash === "#/" || location.hash === "") render("/"); else location.hash = "/";
};

// Files (exports, documents, backups): built in-browser, then downloaded or shown in a new tab.
async function openFile(url, win) {
  try {
    const r = await call("GET", url);
    if (r.status !== 200) throw new Error(`Error ${r.status}`);
    await persist();                                                   // exports and backups are logged
    const type = r.headers.get("content-type") || "application/octet-stream";
    const cd = r.headers.get("content-disposition") || "";
    const name = (cd.match(/filename="([^"]+)"/) || [])[1] || "download";
    const href = URL.createObjectURL(new Blob([r.body], { type }));
    if (win && !cd.startsWith("attachment")) {
      win.location = href;
    } else {
      if (win) win.close();
      const a = document.createElement("a");
      a.href = href; a.download = name;
      document.body.append(a); a.click(); a.remove();
    }
    setTimeout(() => URL.revokeObjectURL(href), 120000);
  } catch (e) {
    if (win) win.close();
    toast(String(e.message || e), true, e.message === "Error 500" ? reportControl("App error while making a file") : null);
  }
}

document.addEventListener("click", (e) => {
  if (!acb || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey) return;
  const a = e.target.closest("a[href]");
  if (!a) return;
  const href = a.getAttribute("href");
  if (href.length > 1 && href.startsWith("#")) {                        // a section of this page: the address stays
    e.preventDefault();
    scrollToSection(href.slice(1));
    return;
  }
  if (!href.startsWith("/") || href.startsWith("//")) return;          // external links behave normally
  e.preventDefault();
  if (/^\/(export|documents\/|backup)/.test(href)) {
    // open the tab now, while the click still counts as a user action (popup blockers)
    const view = (a.target === "_blank" && !href.includes("download=1")) || href.endsWith(".pdf");
    return openFile(href, view ? window.open("", "_blank") : null);
  }
  window.acbGo(href);
});

document.addEventListener("submit", (e) => {
  const f = e.target;
  if (!acb || e.defaultPrevented || (f.getAttribute("method") || "").toLowerCase() !== "get") return;
  e.preventDefault();
  const qs = new URLSearchParams();
  for (const [k, v] of new FormData(f)) if (v !== "") qs.append(k, v);
  const action = f.getAttribute("action") || currentUrl().split(/[?#]/)[0];
  window.acbGo(action + (qs.toString() ? "?" + qs : ""));
});

window.addEventListener("hashchange", () => {
  if (window.acbBusy) {                                   // files are uploading (app.js): stay on this page
    if (location.hash !== window.acbBusy) { location.hash = window.acbBusy; toast("Wait for the upload to finish: leaving now would stop it.", true); }
    return;
  }
  acb && render(currentUrl());
});

// ---------- start ----------
async function boot() {
  try {
    bootStatus("Starting Python in your browser…", 8);
    py = await loadPyodide({ indexURL: PYODIDE_URL });
    py.FS.mkdirTree("/idb");
    vault.db = await openVaultDb();
    vault.meta = (await metaGet()) || null;
    if (vault.meta) {                                  // the passphrase lock has been used in this browser
      if (vault.meta.salt) {
        bootStatus("Locked", 10);
        vault.key = await askUnlock();
      }
      bootStatus("Opening your data…", 20);
      await vaultLoad();
      await vaultPrune();
      await dropIdbfs();                               // an unencrypted copy left from before the lock, if any
    } else {
      await vaultPrune();                              // leftovers of an interrupted first switch
      py.FS.mount(py.FS.filesystems.IDBFS, {}, "/idb");
      await idbfsSync(true);
    }
    bootStatus("Loading components (first visit only)…", 30);
    await py.loadPackage(PYODIDE_PACKAGES);
    bootStatus("Loading components (first visit only)…", 55);
    await py.runPythonAsync(`import micropip\nawait micropip.install(${JSON.stringify(WHEEL_URLS)}, deps=False)`);
    bootStatus("Loading ACB Tracker…", 80);
    const zip = await appPackage();
    if (!zip) return void window.acbStale();           // another version than this page: never mix them
    py.unpackArchive(zip, "zip", { extractDir: "/app" });
    py.runPython("import sys\nsys.path.insert(0, '/app')");
    acb = py.pyimport("acb.browser");
    acb.init();
    await persist();
    bootStatus("Ready", 100);
    if (navigator.storage && navigator.storage.persist) navigator.storage.persist();  // ask the browser not to evict data
    await render(currentUrl());
  } catch (e) {
    console.error(e);
    bootError(e);
  }
}
boot();

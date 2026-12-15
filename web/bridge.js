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
function bootError(e) {
  const s = document.getElementById("boot-status");
  if (!s) return toast(String(e), true);
  s.className = "err";
  s.textContent = "Sorry, the app could not start.\n\n" + (e && e.message ? e.message : e) +
    "\n\nPlease reload the page. If it keeps failing, try another browser (Chrome, Edge or Firefox) " +
    "or turn off content blockers for this site.";
}

// ---------- persistence (IndexedDB) ----------
let syncChain = Promise.resolve();
function syncfs(populate) {
  // populate=true: IndexedDB -> memory (at start); false: memory -> IndexedDB (after every change)
  syncChain = syncChain.then(() => new Promise((res, rej) => py.FS.syncfs(populate, (err) => (err ? rej(err) : res()))));
  return syncChain;
}
const persist = () => syncfs(false);

// ---------- requests to the Python app ----------
async function call(method, url, body = null, headers = {}) {
  const pyHeaders = py.toPy(headers);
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
const currentUrl = () => location.hash.slice(1) || "/";

async function render(url, { scroll = true } = {}) {
  const r = await call("GET", url);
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
  if (scroll) window.scrollTo(0, 0);
  if (r.status >= 500) toast("Something went wrong on this page.", true);
}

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
    toast(String(e.message || e), true);
  }
}

document.addEventListener("click", (e) => {
  if (!acb || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey) return;
  const a = e.target.closest("a[href]");
  if (!a) return;
  const href = a.getAttribute("href");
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
  const action = f.getAttribute("action") || currentUrl().split("?")[0];
  window.acbGo(action + (qs.toString() ? "?" + qs : ""));
});

window.addEventListener("hashchange", () => acb && render(currentUrl()));

// ---------- start ----------
async function boot() {
  try {
    bootStatus("Starting Python in your browser…", 8);
    py = await loadPyodide({ indexURL: PYODIDE_URL });
    py.FS.mkdirTree("/idb");
    py.FS.mount(py.FS.filesystems.IDBFS, {}, "/idb");
    await syncfs(true);
    bootStatus("Loading components (first visit only)…", 30);
    await py.loadPackage(PYODIDE_PACKAGES);
    bootStatus("Loading components (first visit only)…", 55);
    await py.runPythonAsync(`import micropip\nawait micropip.install(${JSON.stringify(WHEEL_URLS)}, deps=False)`);
    bootStatus("Loading ACB Tracker…", 80);
    const zip = await (await realFetch(`acb.zip?v=${window.ACB_VERSION}`)).arrayBuffer();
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

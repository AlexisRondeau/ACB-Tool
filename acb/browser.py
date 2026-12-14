"""Browser edition entry point (runs inside Pyodide, in the user's browser; no server).

The JavaScript shell (web/bridge.js) calls `init()` once, then `handle()` for every page view, form
or API call. Requests go straight to the same FastAPI app the local server uses, so every page,
calculation and test is shared. Data lives in the browser's IndexedDB, mounted at /idb:

    /idb/mine   the user's own data
    /idb/demo   fictional demo portfolio (built on first use)
    /idb/mode.txt  which of the two is active
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path("/idb")
MODES = ("mine", "demo")
_apps: dict = {}
_mode = "mine"


def _patch_threads() -> None:
    """Browsers have no threads: run FastAPI's "sync endpoint in a worker thread" calls inline."""
    async def run_inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    import fastapi.dependencies.utils as dep_utils
    import fastapi.routing as fastapi_routing
    import starlette.concurrency as concurrency
    import starlette.routing as starlette_routing
    for mod in (concurrency, fastapi_routing, dep_utils, starlette_routing):
        if hasattr(mod, "run_in_threadpool"):
            mod.run_in_threadpool = run_inline


def init() -> str:
    global _mode
    _patch_threads()
    ROOT.mkdir(parents=True, exist_ok=True)
    m = ROOT / "mode.txt"
    _mode = m.read_text().strip() if m.exists() else "mine"
    if _mode not in MODES:
        _mode = "mine"
    _app(_mode)
    return _mode


def _app(mode: str):
    if mode not in _apps:
        from acb.web.app import create_app
        root = ROOT / mode
        if mode == "demo" and not (root / "journal.csv").exists():
            from acb.demo import build
            build(root)
        root.mkdir(parents=True, exist_ok=True)
        _apps[mode] = create_app(root, browser=True)
    return _apps[mode]


def set_mode(mode: str) -> str:
    global _mode
    if mode not in MODES:
        raise ValueError(mode)
    _app(mode)
    _mode = mode
    (ROOT / "mode.txt").write_text(mode)
    return mode


def mode() -> str:
    return _mode


async def handle(method: str, url: str, body=None, headers=None):
    """One HTTP-style request to the app. Returns (status, [[header, value], ...], body bytes)."""
    if body is not None and hasattr(body, "to_py"):
        body = bytes(body.to_py())
    if headers is not None and hasattr(headers, "to_py"):
        headers = headers.to_py()
    body = body or b""
    u = urlsplit(url)
    hdrs = [(k.lower().encode(), str(v).encode()) for k, v in (headers or {}).items()]
    if body:
        hdrs.append((b"content-length", str(len(body)).encode()))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method.upper(),
             "scheme": "https", "path": unquote(u.path or "/"), "raw_path": (u.path or "/").encode(),   # ASGI: path is decoded
             "query_string": u.query.encode(), "headers": hdrs, "client": ("127.0.0.1", 0),
             "server": ("acb.local", 443), "root_path": ""}
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    out = {"status": 500, "headers": [], "body": bytearray()}

    async def send(message):
        if message["type"] == "http.response.start":
            out["status"] = message["status"]
            out["headers"] = [[k.decode("latin-1"), v.decode("latin-1")] for k, v in message.get("headers", [])]
        elif message["type"] == "http.response.body":
            out["body"] += message.get("body", b"")

    await _app(_mode)(scope, receive, send)
    return out["status"], out["headers"], bytes(out["body"])

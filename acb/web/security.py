"""Protections for the server edition (the browser edition has no network surface and skips them).

1. Cross-site request forgery: a request that changes data must carry the `X-ACB: 1` header (which
   another website cannot add without a CORS permission we never grant) and, when the browser sends
   an Origin, come from this app's own address.
2. DNS rebinding: only answer requests addressed to localhost, an IP address, a *.local name, or a
   name listed in ACB_ALLOWED_HOSTS (comma-separated), so a hostile site can't point its own domain
   name at this app and read it.
3. Safe responses: protective headers on every response (no framing, no MIME sniffing, a content
   security policy, no caching of financial pages); uploaded documents are shown only when they
   are inert types (PDF, images, plain text), everything else is downloaded.
4. Password: wrong guesses are rate-limited per client (5 per 15 minutes); the password is compared
   in constant time.
"""
from __future__ import annotations

import base64
import ipaddress
import os
import secrets
import time
from collections import deque

from fastapi import FastAPI, Request
from fastapi.responses import Response

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
LOCAL_NAMES = {"localhost", "testserver"}         # testserver: Starlette's test client
MAX_FAILURES, WINDOW_S = 5, 15 * 60
INLINE_TYPES = {"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "text/plain"}

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
       "form-action 'self'; frame-ancestors 'none'")
DOCUMENT_CSP = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"


def host_allowed(host_header: str | None, extra: set[str]) -> bool:
    if not host_header:
        return False
    host = host_header.strip().lower()
    if host.startswith("["):                         # [::1]:8765
        host = host[1:host.find("]")]
    elif host.count(":") == 1:
        host = host.split(":")[0]
    if host in LOCAL_NAMES or host in extra or host.endswith(".local") or host.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def origin_matches(origin: str, host_header: str) -> bool:
    # Origin is "scheme://host[:port]"; compare its authority with the Host header.
    return origin.split("://", 1)[-1].lower() == host_header.lower()


def install(app: FastAPI, password: str | None = None, allowed_hosts: set[str] | None = None) -> None:
    extra = {h.strip().lower() for h in (allowed_hosts or set()) if h.strip()}
    extra |= {h.strip().lower() for h in os.environ.get("ACB_ALLOWED_HOSTS", "").split(",") if h.strip()}
    failures: dict[str, deque] = {}

    def text(status: int, msg: str, **headers) -> Response:
        return Response(msg, status_code=status, media_type="text/plain; charset=utf-8", headers=headers)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = request.headers.get("host", "")
        if not host_allowed(host, extra):
            return text(400, f"Unknown address '{host}'. If you reach ACB Tracker through a name like this one, "
                             "add it to ACB_ALLOWED_HOSTS (comma-separated) when starting the app.")

        if password:
            client = request.client.host if request.client else "?"
            q = failures.get(client, deque())          # only clients with recent wrong guesses are kept
            now = time.monotonic()
            while q and now - q[0] > WINDOW_S:
                q.popleft()
            if not q:
                failures.pop(client, None)
            if len(q) >= MAX_FAILURES:
                wait = int(WINDOW_S - (now - q[0])) + 1
                return text(429, f"Too many wrong passwords. Try again in {wait // 60 + 1} minutes.",
                            **{"Retry-After": str(wait)})
            auth = request.headers.get("authorization", "")
            ok = False
            if auth.lower().startswith("basic "):
                try:
                    _, _, given = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
                    ok = secrets.compare_digest(given.encode(), password.encode())
                except Exception:
                    ok = False
                if not ok:
                    q.append(now)                     # only real wrong guesses count
                    failures[client] = q
            if not ok:
                return text(401, "Password required",
                            **{"WWW-Authenticate": 'Basic realm="ACB Tracker", charset="UTF-8"'})
            failures.pop(client, None)

        if request.method not in SAFE_METHODS:
            origin = request.headers.get("origin")
            if request.headers.get("x-acb") != "1" or (origin is not None and not origin_matches(origin, host)):
                return text(403, "Request refused: it did not come from the ACB Tracker page itself.")

        response = await call_next(request)
        h = response.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "no-referrer")
        h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        h.setdefault("Content-Security-Policy", CSP)
        if not request.url.path.startswith("/static/"):
            h.setdefault("Cache-Control", "no-store")   # don't keep financial pages in the browser's disk cache
        return response


def document_headers(media_type: str, filename: str, download: bool) -> tuple[str, dict]:
    """How to serve an uploaded document: inert types may be shown, anything else is downloaded."""
    inline = not download and media_type.split(";")[0] in INLINE_TYPES
    headers = {"Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{filename}"',
               "X-Content-Type-Options": "nosniff"}
    if inline and not media_type.startswith("application/pdf"):
        headers["Content-Security-Policy"] = DOCUMENT_CSP   # images/text: no scripts even if mislabelled
    return (media_type if inline else "application/octet-stream"), headers

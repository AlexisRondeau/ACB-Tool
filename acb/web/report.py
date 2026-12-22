"""What "Report this problem" puts in the feedback form: technical facts only, never anything from the person's data.

An error is described by its type and its place in the app's code. Its message is left out on purpose: it can quote a file
name, an amount or a line of a broker file. The person sees the text and sends it (or not): the app sends nothing."""
from __future__ import annotations

import logging
import re
import traceback
from pathlib import Path

from starlette.requests import Request

HERE = Path(__file__).resolve().parents[1]
FILE_TYPES = ("csv", "xlsx", "xls", "pdf", "png", "jpg", "jpeg", "heic", "txt", "html", "htm", "zip", "docx", "ofx", "qfx")
SHOW_ERRORS = True          # the tests turn it off, so that an unexpected error fails them


def where(exc: BaseException) -> str:
    """"KeyError in store.py:512 (stage)": the last place in the app's own code."""
    ours = [f for f in traceback.extract_tb(exc.__traceback__) if HERE in Path(f.filename).resolve().parents]
    name = type(exc).__name__
    return f"{name} in {Path(ours[-1].filename).name}:{ours[-1].lineno} ({ours[-1].name})" if ours else name


def of_file(ext: str, fmt: str | None, known, error: str = "") -> dict:
    """About a file that couldn't be imported: its type (never its name) and the broker file it was taken for."""
    e = ext.lower().lstrip(".")
    return {"file": e.upper() if e in FILE_TYPES else "other", "format": fmt if fmt in known else "not recognized", "error": error}


def page_of(path: str) -> str:
    """The page, without what it was about (a stock, an import, a document)."""
    first = path.strip("/").split("/")[0]
    return "/" + first if re.fullmatch(r"[a-z-]{1,30}", first) else "/"


class ShowErrors:
    """An unexpected error becomes a page (or an answer to a button) that says so and offers to report it. Innermost, so
    the security headers are still added."""

    def __init__(self, app, respond):
        self.app, self.respond = app, respond

    async def __call__(self, scope, receive, send):
        started = False

        async def watch(message):
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)
        try:
            await self.app(scope, receive, watch)
        except Exception as exc:
            if scope["type"] != "http" or started or not SHOW_ERRORS:
                raise
            logging.getLogger("acb").exception("Unexpected error")        # the terminal keeps the details
            await self.respond(Request(scope), where(exc))(scope, receive, send)

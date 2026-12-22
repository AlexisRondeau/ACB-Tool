"""Which version of the app is running, when it was last updated, and what changed.

The version is date-based (YYYY.MM.DD-<commit>), taken from the last git commit. The browser build stores it
in acb/_build.json inside the package; a source checkout reads git directly.
"""
from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent


def from_commit(iso: str, commit: str) -> dict:
    when = datetime.fromisoformat(iso).astimezone(timezone.utc)
    return {"version": f"{when:%Y.%m.%d}-{commit[:7]}", "commit": commit[:7],
            "updated": when.strftime("%Y-%m-%dT%H:%M:%SZ")}


def git_info(root: Path = HERE.parent) -> dict | None:
    try:
        out = subprocess.run(["git", "log", "-1", "--format=%cI %H"], cwd=root, capture_output=True,
                             text=True, timeout=5, check=True).stdout.split()
        return from_commit(out[0], out[1]) if len(out) == 2 else None
    except Exception:
        return None


@lru_cache(maxsize=1)
def info() -> dict:
    built = HERE / "_build.json"
    if built.exists():
        try:
            return json.loads(built.read_text())
        except ValueError:
            pass
    return git_info() or {"version": "dev", "commit": "", "updated": ""}


NEWS_MAX = 10


@lru_cache(maxsize=1)
def whats_new() -> list[dict]:
    """Plain-language release notes, newest first: [{"date", "fixes", "items", "smaller"}].

    The box shown after an update has only the major changes: "fixes" that can change someone's numbers, and "items"
    (new features), each {"id", "text"} in one short line. Aim for 5 or 6 per release, at most 10. Everything else goes
    in "smaller", folded in Settings. "at" is only for the release of 2026-12-22 (see whatsNew in app.js). Releases from
    before that have plain texts in "items"."""
    return json.loads((HERE / "web" / "whatsnew.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def news() -> dict[str, list[dict]]:
    """The latest major changes for the box shown after an update, at most NEWS_MAX of them, fixes first."""
    major = [(kind, i) for r in whats_new() for kind in ("fixes", "items") for i in r.get(kind, [])
             if isinstance(i, dict)][:NEWS_MAX]
    return {kind: [i for k, i in major if k == kind] for kind in ("fixes", "items")}


def report_entry() -> str:
    """The form's field for the technical details of "Report this problem" ("" = they're shown, to be copied)."""
    try:
        entry = json.loads((HERE / "web" / "feedback.json").read_text()).get("details_entry") or ""
    except (OSError, ValueError):
        return ""
    return entry.strip() if re.fullmatch(r"entry\.\d+", entry.strip()) else ""


def feedback_url(app_version: str = "") -> str:
    """Link for the Feedback button (a Google Form), with the app version pre-filled when configured."""
    try:
        cfg = json.loads((HERE / "web" / "feedback.json").read_text())
    except (OSError, ValueError):
        return ""
    url = (cfg.get("url") or "").strip()
    if not url.startswith("https://"):
        return ""
    entry = (cfg.get("version_entry") or "").strip()
    if entry and app_version:
        from urllib.parse import quote
        url += ("&" if "?" in url else "?") + f"usp=pp_url&{quote(entry)}={quote(app_version)}"
    return url

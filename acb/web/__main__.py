"""python3 -m acb.web [--data DIR] [--port 8765] [--host 0.0.0.0] [--demo [--regenerate]]

Password: set the ACB_PASSWORD environment variable (any user name works in the browser prompt).
"""
import argparse
import os
import sys
from pathlib import Path

import uvicorn

from .app import create_app

ap = argparse.ArgumentParser(description="ACB Tracker web app (local only)")
ap.add_argument("--data", default=None, help="private data folder (default: data, or demo-data with --demo)")
ap.add_argument("--port", type=int, default=8765)
ap.add_argument("--host", default="127.0.0.1",
                help="127.0.0.1 = this machine only; 0.0.0.0 = reachable through Docker port mapping")
ap.add_argument("--demo", action="store_true", help="run on a fictional portfolio, safe to present to others")
ap.add_argument("--regenerate", action="store_true", help="with --demo: rebuild the demo data from scratch")
a = ap.parse_args()
password = os.environ.get("ACB_PASSWORD") or None
if a.host not in ("127.0.0.1", "localhost") and not password and not a.demo:
    sys.exit("Refusing to listen on the network without a password. Set ACB_PASSWORD, e.g.\n"
             "  ACB_PASSWORD='choose-a-long-passphrase' python3 -m acb.web --host 0.0.0.0")
data = a.data or ("demo-data" if a.demo else "data")
if a.demo:
    from ..demo import build
    if a.regenerate or not (Path(data) / "journal.csv").exists():
        build(data)
        print(f"Demo data generated in {data}/")
print(f"ACB Tracker{' [DEMO]' if a.demo else ''}: open http://localhost:{a.port}  (data folder: {data})", flush=True)
if password and len(password) < 12:
    print("WARNING: ACB_PASSWORD is short. Anyone who can reach this app can try to guess it; use a passphrase "
          "of 12+ characters (e.g. four random words).", flush=True)
if a.host not in ("127.0.0.1", "localhost"):
    print("Note: the password travels unencrypted on your network. For access away from home, or on shared "
          "networks, put the app behind HTTPS (e.g. `tailscale serve`); see the README.", flush=True)
if password:
    print("Password protection on (the browser asks for it; any user name).", flush=True)
uvicorn.run(create_app(data, password=password), host=a.host, port=a.port, log_level="warning")

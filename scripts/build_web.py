"""Build the browser edition into a static folder (default: web/dist), ready for GitHub Pages.

    python3 scripts/build_web.py [OUT_DIR]

Everything the app needs is bundled in the output, so it loads only from its own address: no CDN or
PyPI at run time (blockers, work networks and outages can't stop it, and no third party sees who uses
it). Downloads made at build time are checked against published SHA-256 hashes and cached in
web/.cache.

Output: index.html, bridge.js, app.js, app.css, acb.zip (the Python package with its templates),
pyodide/ (Python for the browser + the packages it needs), wheels/ (pure-Python libraries), .nojekyll.
"""
import hashlib
import io
import json
import re
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "web" / "dist"
CACHE = ROOT / "web" / ".cache"

PYODIDE_VERSION = "0.28.3"
PYODIDE_CDN = f"https://cdn.jsdelivr.net/pyodide/v{PYODIDE_VERSION}/full/"
PYODIDE_CORE = ["pyodide.js", "pyodide.asm.js", "pyodide.asm.wasm", "python_stdlib.zip", "pyodide-lock.json"]
PYODIDE_PACKAGES = ["micropip", "jinja2", "pydantic", "ssl"]   # + their dependencies, from the lock file
WHEELS = [("fastapi", "0.115.12"), ("starlette", "0.46.2"), ("anyio", "4.9.0"), ("sniffio", "1.3.1"),
          ("idna", "3.10"), ("openpyxl", "3.1.5"), ("et-xmlfile", "2.0.0"), ("pypdf", "5.4.0")]


def download(url: str, cache_name: str, sha256: str | None = None) -> bytes:
    CACHE.mkdir(parents=True, exist_ok=True)
    cached = CACHE / cache_name
    if cached.exists():
        data = cached.read_bytes()
    else:
        print(f"  downloading {url}")
        with urllib.request.urlopen(url, timeout=120) as r:
            data = r.read()
    if sha256 and hashlib.sha256(data).hexdigest() != sha256:
        cached.unlink(missing_ok=True)
        raise SystemExit(f"Checksum mismatch for {url}")
    cached.write_bytes(data)
    return data


def bundle_pyodide(out: Path) -> None:
    dest = out / "pyodide"
    dest.mkdir()
    for name in PYODIDE_CORE:
        (dest / name).write_bytes(download(PYODIDE_CDN + name, f"pyodide-{PYODIDE_VERSION}-{name}"))
    lock = json.loads((dest / "pyodide-lock.json").read_text())
    norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()
    packages = {norm(k): v for k, v in lock["packages"].items()}
    need, todo = set(), list(PYODIDE_PACKAGES)
    while todo:
        n = norm(todo.pop())
        if n not in need:
            need.add(n)
            todo += packages[n].get("depends", [])
    for n in sorted(need):
        p = packages[n]
        (dest / p["file_name"]).write_bytes(download(PYODIDE_CDN + p["file_name"], p["file_name"], p.get("sha256")))


def bundle_wheels(out: Path) -> list[str]:
    dest = out / "wheels"
    dest.mkdir()
    names = []
    for name, version in WHEELS:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=60) as r:
            meta = json.load(r)
        wheel = next(u for u in meta["urls"] if u["filename"].endswith("-none-any.whl"))
        (dest / wheel["filename"]).write_bytes(download(wheel["url"], wheel["filename"], wheel["digests"]["sha256"]))
        names.append(f"wheels/{wheel['filename']}")
    return names


def package_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted((ROOT / "acb").rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts and p.suffix in (".py", ".html", ".css", ".js", ".json", ".csv") \
                    and p.name != "_build.json":
                info = zipfile.ZipInfo(str(p.relative_to(ROOT)), date_time=(2020, 1, 1, 0, 0, 0))  # reproducible
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, p.read_bytes())
        info = zipfile.ZipInfo("acb/_build.json", date_time=(2020, 1, 1, 0, 0, 0))   # version shown in the app
        z.writestr(info, json.dumps(build_info()))
    return buf.getvalue()


def build_info() -> dict:
    sys.path.insert(0, str(ROOT))
    from acb.version import git_info
    return git_info(ROOT) or {"version": "dev", "commit": "", "updated": ""}


def main() -> None:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    print("Bundling Python for the browser (Pyodide) and libraries…")
    bundle_pyodide(OUT)
    wheels = bundle_wheels(OUT)
    pkg = package_zip()
    static = ROOT / "acb" / "web" / "static"
    files = {"acb.zip": pkg, "bridge.js": (ROOT / "web" / "bridge.js").read_bytes(),
             "app.js": (static / "app.js").read_bytes(), "app.css": (static / "app.css").read_bytes()}
    files.update({f"fonts/{p.name}": p.read_bytes() for p in sorted((static / "fonts").iterdir()) if p.is_file()})
    version = hashlib.sha256(b"".join(files[k] for k in sorted(files)) + json.dumps(wheels).encode()).hexdigest()[:10]
    for name, data in files.items():
        (OUT / name).parent.mkdir(parents=True, exist_ok=True)
        (OUT / name).write_bytes(data)
    html = (ROOT / "web" / "index.html").read_text().replace("__VERSION__", version)
    html = html.replace("__WHEELS__", json.dumps(wheels))
    (OUT / "index.html").write_text(html)
    (OUT / ".nojekyll").write_text("")
    size = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())
    print(f"Browser edition built in {OUT} (app {build_info()['version']}, build {version}, {size / 1e6:.1f} MB in total)")


if __name__ == "__main__":
    main()

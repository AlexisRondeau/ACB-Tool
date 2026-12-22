"""Build the browser edition into a static folder (default: web/dist), ready for GitHub Pages.

    python3 scripts/build_web.py [OUT_DIR]

Everything the app needs is bundled in the output, so it loads only from its own address: no CDN or
PyPI at run time (blockers, work networks and outages can't stop it, and no third party sees who uses
it). Downloads made at build time are checked against published SHA-256 hashes and cached in
web/.cache. The Pyodide core files and the libraries are pinned to fixed SHA-256 checksums (the Pyodide files
were checked against the official pyodide npm package): a file that differs by one byte stops the build, so a
tampered download can't be published. Changing a version means updating its checksums here.

Output: index.html, bridge.js, app.js, app.css, acb.zip (the Python package with its templates),
pyodide/ (Python for the browser + the packages it needs), wheels/ (pure-Python libraries), .nojekyll.
"""
import base64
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
PYODIDE_CORE = {      # pyodide-lock.json lists the checksum of every package file, so pinning it covers those too
    "pyodide.js": "24a458425dcb4ea9836eb5ce26701d18cb769374e2b79247602ba605bf093278",
    "pyodide.asm.js": "b22e5831eade9ff10e6fe2c811c68688cd91f10154377b4f80debcf5bafa1e56",
    "pyodide.asm.wasm": "5effb6a1a6cc4a1a85bec4622701aa797c031e1de923cbbaf2ad47abdc4ab325",
    "python_stdlib.zip": "71fee17f88a6260ec8c9c7c063533ee59c021fdc88a1ce76247378d3c4a35f4c",
    "pyodide-lock.json": "f6e6f42f451f42affbbcddb00e8c9a3278dcbf399f57aab9f3f568839a7ff4a6",
}
PYODIDE_PACKAGES = ["micropip", "jinja2", "pydantic", "ssl"]   # + their dependencies, from the lock file
WHEELS = [   # (name, version, SHA-256 of its py3-none-any wheel)
    ("fastapi", "0.115.12", "e94613d6c05e27be7ffebdd6ea5f388112e5e430c8f7d6494a9d1d88d43e814d"),
    ("starlette", "0.46.2", "595633ce89f8ffa71a015caed34a5b2dc1c0cdb3f0f1fbd1e69339cf2abeec35"),
    ("anyio", "4.9.0", "9f76d541cad6e36af7beb62e978876f3b41e3e04f2c1fbf0884604c0a9c4d93c"),
    ("sniffio", "1.3.1", "2f6da418d1f1e0fddd844478f41680e794e6051915791a034ff65e5f100525a2"),
    ("idna", "3.10", "946d195a0d259cbba61165e88e65941f16e9b36ea6ddb97f00452bae8b1287d3"),
    ("openpyxl", "3.1.5", "5282c12b107bffeef825f4617dc029afaf41d0ea60823bbb665ef3079dc79de2"),
    ("et-xmlfile", "2.0.0", "7a91720bc756843502c3b7504c77b8fe44217c85c537d85037f0f536151b2caa"),
    ("pypdf", "5.4.0", "db994ab47cadc81057ea1591b90e5b543e2b7ef2d0e31ef41a9bfe763c119dab"),
]


def download(url: str, cache_name: str, sha256: str | None = None) -> bytes:
    CACHE.mkdir(parents=True, exist_ok=True)
    cached = CACHE / cache_name
    if cached.exists():
        data = cached.read_bytes()
    else:
        print(f"  downloading {url}")
        with urllib.request.urlopen(url, timeout=120) as r:
            data = r.read()
    if not sha256:
        raise SystemExit(f"No checksum for {url}: every download must be pinned")
    if hashlib.sha256(data).hexdigest() != sha256:
        cached.unlink(missing_ok=True)
        raise SystemExit(f"Checksum mismatch for {url}")
    cached.write_bytes(data)
    return data


def bundle_pyodide(out: Path) -> None:
    dest = out / "pyodide"
    dest.mkdir()
    for name, sha in PYODIDE_CORE.items():
        (dest / name).write_bytes(download(PYODIDE_CDN + name, f"pyodide-{PYODIDE_VERSION}-{name}", sha))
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
    for name, version, sha in WHEELS:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=60) as r:
            meta = json.load(r)
        wheel = next(u for u in meta["urls"] if u["filename"].endswith("-none-any.whl"))
        if wheel["digests"]["sha256"] != sha:
            raise SystemExit(f"PyPI lists another checksum for {wheel['filename']} than the one pinned here")
        (dest / wheel["filename"]).write_bytes(download(wheel["url"], wheel["filename"], sha))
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
    html = html.replace("__WHEELS__", json.dumps(wheels)).replace("__ZIP_SHA__", hashlib.sha256(pkg).hexdigest())
    for name in ("app.js", "bridge.js"):         # the browser refuses a script of another version than this page
        html = html.replace(f"__SRI_{name}__", "sha256-" + base64.b64encode(hashlib.sha256(files[name]).digest()).decode())
    (OUT / "index.html").write_text(html)
    (OUT / ".nojekyll").write_text("")
    size = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())
    print(f"Browser edition built in {OUT} (app {build_info()['version']}, build {version}, {size / 1e6:.1f} MB in total)")


if __name__ == "__main__":
    main()

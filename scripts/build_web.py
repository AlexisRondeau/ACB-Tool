"""Build the browser edition into a static folder (default: web/dist), ready for GitHub Pages.

    python3 scripts/build_web.py [OUT_DIR]

Output: index.html, bridge.js, app.js, app.css, acb.zip (the Python package with its templates),
.nojekyll. Everything runs in the visitor's browser; there is no server.
"""
import hashlib
import io
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "web" / "dist"


def package_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted((ROOT / "acb").rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts and p.suffix in (".py", ".html", ".css", ".js"):
                info = zipfile.ZipInfo(str(p.relative_to(ROOT)), date_time=(2020, 1, 1, 0, 0, 0))  # reproducible
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, p.read_bytes())
    return buf.getvalue()


def main() -> None:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    pkg = package_zip()
    static = ROOT / "acb" / "web" / "static"
    files = {"acb.zip": pkg, "bridge.js": (ROOT / "web" / "bridge.js").read_bytes(),
             "app.js": (static / "app.js").read_bytes(), "app.css": (static / "app.css").read_bytes()}
    version = hashlib.sha256(b"".join(files[k] for k in sorted(files))).hexdigest()[:10]
    for name, data in files.items():
        (OUT / name).write_bytes(data)
    (OUT / "index.html").write_text((ROOT / "web" / "index.html").read_text().replace("__VERSION__", version))
    (OUT / ".nojekyll").write_text("")
    print(f"Browser edition built in {OUT} (version {version}, package {len(pkg) // 1024} KB)")


if __name__ == "__main__":
    main()

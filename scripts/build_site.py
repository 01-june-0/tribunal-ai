"""Assembles the landing page (GitHub Pages) into build/site/: the pages in site/ plus the console screenshots from
docs/images/ (as assets/shots/), so the pictures are not stored twice in the repository.

    python3 scripts/build_site.py                 # build/site
    python3 -m http.server -d build/site 8196     # look at it
"""
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHOTS = ("overview.jpg", "inside-core.jpg", "inside-cloud.jpg")


def build(out: Path) -> Path:
    out = out.resolve()
    for keep in (ROOT, ROOT / "site", ROOT / "docs"):
        if out == keep or out in keep.parents or (keep != ROOT and keep in out.parents):
            raise SystemExit(f"refusing to build into {out}: it would delete source files")
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(ROOT / "site", out, ignore=shutil.ignore_patterns(".*"))
    (out / "assets" / "shots").mkdir(parents=True, exist_ok=True)
    for name in SHOTS:
        shutil.copy2(ROOT / "docs" / "images" / name, out / "assets" / "shots" / name)
    (out / ".nojekyll").touch()
    return out


if __name__ == "__main__":
    target = build(Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "build" / "site")
    print(target)

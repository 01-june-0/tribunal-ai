"""Is there a newer Tribunal AI? (docs/PACKAGING.md, phase 5)

Asks GitHub for the latest release of the public repository at most every four hours (or when asked to, 「업데이트
확인」) and remembers the answer in data/update-check.json: its version, notes and files with their sha256
(core/self_update.py installs from them). Nothing about the person or the machine is sent: a plain GET with a generic User-Agent.
It never blocks for long (a few seconds at most), never raises, and stays quiet in tests and CI
(TRIBUNAL_NO_UPDATE_CHECK=1).

The installers only ever get a release; the one-line installer installs the main branch, so for those copies "newer"
means a release with a higher number than the one they report.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from typing import Any, Dict, Optional, Tuple

from core.paths import data_dir

REPO = os.environ.get("TRIBUNAL_UPDATE_REPO") or "01-june-0/tribunal-ai"      # another one only for trying it out
API = (os.environ.get("TRIBUNAL_UPDATE_API") or "https://api.github.com").rstrip("/")   # a local server in the tests
LATEST = f"{API}/repos/{REPO}/releases/latest"
RELEASES = f"https://github.com/{REPO}/releases"
DAY = 24 * 3600
EVERY = 4 * 3600                                   # how old a remembered answer may get before GitHub is asked again
BODY_MAX = 6000


def current() -> str:
    try:
        from importlib.metadata import version
        return version("tribunal-ai")
    except Exception:
        found = re.search(r'^version\s*=\s*"([^"]+)"', _pyproject(), re.M)
        return found.group(1) if found else "0"


def _pyproject() -> str:
    from core.paths import CODE_ROOT
    try:
        return (CODE_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return ""


def parse(text: str) -> Tuple:
    """A comparable key for "v3.2.0", "3.2.0", "3.2.0.dev0", "3.2.0rc1": a development or pre-release comes before
    the release of the same number."""
    found = re.match(r"v?(\d+(?:\.\d+)*)(?:[.-]?(dev|a|alpha|b|beta|rc)\.?(\d+)?)?", (text or "").strip(), re.I)
    if not found:
        return ()
    numbers = tuple(int(n) for n in found.group(1).split("."))
    numbers += (0,) * (4 - len(numbers))
    stage = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "rc": 3}.get((found.group(2) or "").lower(), 4)
    return numbers + (stage, int(found.group(3) or 0))


def newer(latest: str, mine: str) -> bool:
    a, b = parse(latest), parse(mine)
    return bool(a and b) and a > b


def _cache_path():
    return data_dir() / "update-check.json"


def _fetch(timeout: float) -> Optional[Dict[str, Any]]:
    request = urllib.request.Request(LATEST, headers={"Accept": "application/vnd.github+json",
                                                      "User-Agent": "tribunal-ai-update-check"})
    with urllib.request.urlopen(request, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    tag = str(data.get("tag_name") or "").strip()
    url = str(data.get("html_url") or "")
    if not tag or not url.startswith(f"https://github.com/{REPO}/"):
        return None
    return {"latest": tag, "url": url, "notes": str(data.get("body") or "")[:BODY_MAX], "assets": _assets(data, tag)}


def download_prefix(tag: str) -> str:
    """Where this repository's release files are served from; any other address is never downloaded."""
    if os.environ.get("TRIBUNAL_UPDATE_API"):
        return f"{API}/download/{tag}/"
    return f"https://github.com/{REPO}/releases/download/{tag}/"


def _assets(data: Dict[str, Any], tag: str) -> list:
    """The release's files that can be installed: a name, an address of this repository and a sha256 digest. A file
    without a digest is left out - nothing is installed that cannot be checked."""
    out = []
    for item in data.get("assets") or []:
        if not isinstance(item, dict):
            continue
        name, link, digest = str(item.get("name") or ""), str(item.get("browser_download_url") or ""), str(item.get("digest") or "")
        if not name or not link.startswith(download_prefix(tag)) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            continue
        out.append({"name": name, "url": link, "size": int(item.get("size") or 0), "sha256": digest.split(":", 1)[1]})
    return out


def check(timeout: float = 4.0, now: Optional[float] = None, force: bool = False, fetch: bool = True) -> Dict[str, Any]:
    """{"current", "latest", "newer", "url", "notes", "assets", "checked_at"}; latest is None when nothing is known (no
    release yet, offline, switched off). force: ask GitHub now, whatever was remembered (the 「업데이트 확인」 button)."""
    mine = current()
    result: Dict[str, Any] = {"current": mine, "latest": None, "newer": False, "url": RELEASES, "checked_at": None}
    if os.environ.get("TRIBUNAL_NO_UPDATE_CHECK"):
        return result
    now = time.time() if now is None else now
    try:
        cached = json.loads(_cache_path().read_text(encoding="utf-8"))
        checked = float(cached["checked_at"])
    except (OSError, ValueError, TypeError, KeyError):
        cached, checked = {}, None                   # none yet, or damaged: ask again
    if not isinstance(cached, dict):
        cached, checked = {}, None
    if force or (fetch and (checked is None or now - checked > EVERY)):        # fetch=False: only what is remembered
        try:
            found = _fetch(timeout)
        except Exception:
            found = None                             # offline, rate-limited, no release yet (404): try again tomorrow
        # A failed check keeps what was known; only an answer replaces it.
        cached = {**{k: cached[k] for k in ("latest", "url", "notes", "assets") if k in cached}, **(found or {}),
                  "checked_at": now, "ok": bool(found)}
        try:
            _cache_path().parent.mkdir(parents=True, exist_ok=True)
            _cache_path().write_text(json.dumps(cached), encoding="utf-8")
        except OSError:
            pass
    latest = cached.get("latest")
    if latest:
        result.update(latest=latest, url=cached.get("url") or RELEASES, newer=newer(latest, mine),
                      notes=str(cached.get("notes") or ""), assets=cached.get("assets") if isinstance(cached.get("assets"), list) else [])
    result["checked_at"] = cached.get("checked_at")
    result["last_ok"] = cached.get("ok", True)
    return result

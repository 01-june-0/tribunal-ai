"""Installing a newer release from inside the console (「지금 업데이트」 on the update card).

What a copy is decides how it is replaced (docs/PACKAGING.md):

    mac-app        the app from the dmg       mount the new dmg, copy its app beside the old one, swap, open it
    windows-setup  the Inno Setup install     run the new setup.exe silently for this user, start the shortcut target
    appimage       the Linux AppImage         put the new file in place of $APPIMAGE, start it
    uv-tool        the one-line install       `uv tool install --force --reinstall` the release's checked wheel
    source, other  a checkout, or pip/pipx    never replaced: the card only says that there is a newer release

The installers write tribunal-bundle.json into their Python folder (scripts/build_bundle.py): that marker, never a
guess from paths, says which of the first three a copy is. Without it an installed package is a uv tool and anything
else a checkout.

A program cannot replace the files it runs from, so the work is done by a helper script written to a folder of its
own and run by the system's shell (/bin/sh, or PowerShell on Windows), never by the Python being replaced. The console
first downloads the release's file for this copy and checks its sha256 against the digest GitHub published for it
(core/updates.py keeps only files with one, from this repository's own download address), then starts the helper and
shuts itself and its windows down. The helper waits until those processes are gone (by number and start time, so a
reused number is not waited on), replaces, starts the new version and writes what happened to data/update-result.json,
which the next start shows.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core import updates
from core.paths import data_dir, installed

MARKER = "tribunal-bundle.json"
APP_NAME = "Tribunal AI"
LAUNCH_ARGS = ["-I", "-B", "-m", "tribunal_cli", "app", "--from-shortcut"]      # the shortcut's own command
WAIT_SECONDS = 90                                  # for the console and its windows to end before they are made to

_lock = threading.Lock()
_state: Dict[str, Any] = {"phase": "idle", "progress": None, "error": None, "version": None}


# ---- what this copy is ------------------------------------------------------------------------------------------------

def marker() -> Optional[Dict[str, Any]]:
    for base in dict.fromkeys([sys.prefix, sys.base_prefix]):
        path = Path(base) / MARKER
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("kind") in ("mac-app", "windows-setup", "appimage"):
            return {**data, "python": str(Path(base))}
    return None


def kind() -> Dict[str, Any]:
    """{"kind", "target" (what gets replaced), "suffix" (the end of the release file's name), ...}."""
    found = marker()
    if found:
        python = Path(found["python"])
        if found["kind"] == "mac-app":
            app = next((p for p in python.parents if p.suffix == ".app"), None)
            return {"kind": "mac-app", "target": str(app) if app else None, "suffix": found.get("suffix")}
        if found["kind"] == "windows-setup":
            return {"kind": "windows-setup", "target": str(python.parent), "suffix": found.get("suffix")}
        image = os.environ.get("APPIMAGE")
        return {"kind": "appimage", "target": image if image and Path(image).is_file() else None, "suffix": found.get("suffix")}
    if installed():
        # only a copy uv installed is reinstalled with uv; a pip or pipx copy would get a second, unused one
        if _under_uv_tools():
            return {"kind": "uv-tool", "target": None, "suffix": WHEEL_SUFFIX}
        return {"kind": "other", "target": None, "suffix": None}
    return {"kind": "source", "target": None, "suffix": None}


WHEEL_SUFFIX = "py3-none-any.whl"                 # tribunal_ai-<version>-py3-none-any.whl, attached to each release


def _uv_tool_dirs() -> List[Path]:
    found = []
    uv = _uv()
    if uv:
        try:
            out = subprocess.run([uv, "tool", "dir"], capture_output=True, text=True, timeout=10).stdout.strip()
            if out:
                found.append(Path(out))
        except Exception:
            pass
    if os.environ.get("UV_TOOL_DIR"):
        found.append(Path(os.environ["UV_TOOL_DIR"]))
    if os.name == "nt":
        found.append(Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "uv" / "tools")
    else:
        found.append(Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "uv" / "tools")
    return found


def _under_uv_tools() -> bool:
    here = Path(sys.prefix).resolve()
    for folder in _uv_tool_dirs():
        try:
            here.relative_to(folder.resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


def _uv() -> Optional[str]:
    found = shutil.which("uv")
    if found:
        return found
    for candidate in (Path.home() / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv"),
                      Path.home() / ".cargo" / "bin" / ("uv.exe" if os.name == "nt" else "uv")):
        if candidate.is_file():
            return str(candidate)
    return None


def _tribunal() -> Optional[str]:
    found = shutil.which("tribunal")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / ("tribunal.exe" if os.name == "nt" else "tribunal")
    return str(candidate) if candidate.is_file() else None


# ---- what an update would do ------------------------------------------------------------------------------------------

def plan(check: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """For the card: the newer release (if any), its highlights, and whether and how this copy can install it."""
    check = check if check is not None else updates.check()
    copy = kind()
    out: Dict[str, Any] = {"current": check.get("current"), "latest": check.get("latest"), "newer": bool(check.get("newer")),
                           "url": check.get("url"), "highlights": highlights(check.get("notes") or ""),
                           "checked_at": check.get("checked_at"), "last_ok": check.get("last_ok", True),
                           "kind": copy["kind"], "can_install": False, "why_not": None, "asset": None,
                           "state": dict(_state), "result": last_result()}
    if not out["newer"]:
        return out
    if copy["kind"] == "source":
        out["why_not"] = "source checkout"
        return out
    if copy["kind"] == "other":
        out["why_not"] = "installed some other way"
        return out
    if copy["kind"] == "uv-tool" and not _uv():
        out["why_not"] = "uv not found"
        return out
    if copy["kind"] != "uv-tool" and not copy.get("target"):
        out["why_not"] = "cannot find the installed program"
        return out
    asset = _asset_for(check, copy)
    if not asset:
        out["why_not"] = "no file for this system in the release"
        return out
    if copy["kind"] == "mac-app" and not (os.access(Path(copy["target"]).parent, os.W_OK)):
        out["why_not"] = "the app's folder is not writable"
        return out
    if copy["kind"] == "appimage" and not os.access(Path(copy["target"]).parent, os.W_OK):
        out["why_not"] = "the AppImage's folder is not writable"
        return out
    out.update(can_install=True, asset={"name": asset["name"], "size": asset["size"]})
    return out


def _asset_for(check: Dict[str, Any], copy: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    suffix = copy.get("suffix")
    if not suffix:
        return None
    if copy["kind"] == "uv-tool":
        return next((a for a in check.get("assets") or [] if a["name"].startswith("tribunal_ai-") and a["name"].endswith("-" + suffix)), None)
    return next((a for a in check.get("assets") or [] if a["name"].endswith("-" + suffix)), None)


def highlights(notes: str, limit: int = 3) -> List[str]:
    """The first bullet lines of the release notes, as plain text (the card shows them as text, never as HTML)."""
    found = []
    for line in (notes or "").splitlines():
        item = re.match(r"\s*[-*]\s+(.*\S)", line)
        if item:
            text = re.sub(r"[`*_]|\[([^\]]*)\]\([^)]*\)", lambda m: m.group(1) or "", item.group(1)).strip()
            if text:
                found.append(text[:120])
        if len(found) >= limit:
            break
    return found


def state() -> Dict[str, Any]:
    with _lock:
        return dict(_state)


def _set(**kw) -> None:
    with _lock:
        _state.update(kw)


def last_result() -> Optional[Dict[str, Any]]:
    """What the helper of the last update wrote (shown once on the next start)."""
    try:
        data = json.loads((data_dir() / "update-result.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def clear_result() -> None:
    (data_dir() / "update-result.json").unlink(missing_ok=True)


# ---- download and check -----------------------------------------------------------------------------------------------

def download(asset: Dict[str, Any], folder: Path, progress: Callable[[Optional[int]], None]) -> Path:
    """The file, checked against its sha256; anything else is deleted and refused."""
    if not asset["url"].startswith(updates.download_prefix(asset["url"].split("/download/", 1)[1].split("/", 1)[0])):
        raise ValueError("not a download address of this repository")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / Path(asset["name"]).name
    digest, done, total = hashlib.sha256(), 0, int(asset.get("size") or 0)
    request = urllib.request.Request(asset["url"], headers={"User-Agent": "tribunal-ai-update", "Accept": "application/octet-stream"})
    with urllib.request.urlopen(request, timeout=60) as r, open(target, "wb") as out:
        total = int(r.headers.get("Content-Length") or total or 0)
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            out.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            progress(min(100, done * 100 // total) if total else None)
    if digest.hexdigest() != asset["sha256"]:
        target.unlink(missing_ok=True)
        raise ValueError("the downloaded file does not match its published sha256")
    return target


# ---- the processes to wait for ----------------------------------------------------------------------------------------

def _started(pid: int) -> Optional[str]:
    """A start-time stamp the helper can read again for the same process: `ps -o lstart=` on macOS and Linux, the
    start time in ticks on Windows."""
    try:
        if os.name == "nt":
            import psutil
            return str(int(psutil.Process(pid).create_time()))
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or None
    except Exception:
        return None


def processes(pids: List[int]) -> List[Dict[str, Any]]:
    return [{"pid": pid, "started": stamp} for pid in dict.fromkeys(pids) if pid and (stamp := _started(pid))]


# ---- the helper -------------------------------------------------------------------------------------------------------

def _q(value: Any) -> str:
    return shlex.quote(str(value))


def sh_helper(job: Dict[str, Any]) -> str:
    """The replacement as a /bin/sh script (macOS, Linux)."""
    result, log = job["result"], job["log"]
    lines = [
        "#!/bin/sh",
        "# Written by Tribunal AI to install an update (core/self_update.py). It deletes itself when done.",
        f"RESULT={_q(result)}; LOG={_q(log)}; VERSION={_q(job['version'])}",
        'say() { printf "%s\\n" "$*" >> "$LOG"; }',
        'finish() { printf \'{"version": "%s", "ok": %s, "step": "%s", "at": "%s"}\\n\' "$VERSION" "$1" "$2" '
        '"$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$RESULT"; say "done: $1 $2"; rm -f "$0"; exit 0; }',
        "alive() {",
        "  pid=$1; want=$2",
        '  case "$(ps -o stat= -p "$pid" 2>/dev/null)" in *Z*|"") return 1;; esac      # ended (a zombie waits only for its parent)',
        '  now="$(ps -o lstart= -p "$pid" 2>/dev/null | sed \'s/^ *//;s/ *$//\')"',
        '  [ -n "$now" ] && [ "$now" = "$want" ]',
        "}",
        'say "update to $VERSION: waiting for Tribunal to close"',
        "waited=0",
        "while :; do",
        "  busy=0",
    ]
    for proc in job["wait"]:
        lines.append(f"  alive {proc['pid']} {_q(proc['started'])} && busy=1")
    lines += [
        '  [ "$busy" = 0 ] && break',
        f'  waited=$((waited + 1)); if [ "$waited" -ge {WAIT_SECONDS} ]; then',
    ]
    for proc in job["wait"]:
        lines.append(f"    alive {proc['pid']} {_q(proc['started'])} && kill {proc['pid']} 2>/dev/null")
    lines += ["    sleep 3", "  fi"]
    lines += [f'  if [ "$waited" -ge {WAIT_SECONDS + 10} ]; then finish false wait; fi', "  sleep 1", "done"]
    k = job["kind"]
    launch = " ".join(_q(x) for x in job["launch"]) if job.get("launch") else None
    if k == "mac-app":
        reopen = launch or 'open "$APP"'
        lines += [
            f"DMG={_q(job['file'])}; APP={_q(job['target'])}",
            'DIR="$(dirname "$APP")"; NEW="$DIR/.Tribunal AI.app.new"; OLD="$DIR/.Tribunal AI.app.old"',
            # a failure keeps (or puts back) the old app and opens it again: never no app, never a silent end
            f'fail() {{ {reopen} >> "$LOG" 2>&1; finish false "$1"; }}',
            'rm -rf "$NEW" "$OLD"',
            '{ [ -e "$NEW" ] || [ -e "$OLD" ]; } && fail swap      # leftovers that cannot be removed: mv would nest into them',
            'MNT="$(mktemp -d)" || fail mount',
            'hdiutil attach -nobrowse -readonly -mountpoint "$MNT" "$DMG" >> "$LOG" 2>&1 || fail mount',
            'ditto "$MNT/Tribunal AI.app" "$NEW" >> "$LOG" 2>&1 || { hdiutil detach "$MNT" >/dev/null 2>&1; rm -rf "$NEW"; fail copy; }',
            'hdiutil detach "$MNT" >/dev/null 2>&1; rmdir "$MNT" 2>/dev/null',
            'mv "$APP" "$OLD" || { rm -rf "$NEW"; fail swap; }',
            'mv "$NEW" "$APP" || { mv "$OLD" "$APP"; fail swap; }',
            'rm -rf "$OLD" "$DMG"',
            'xattr -dr com.apple.quarantine "$APP" 2>/dev/null',
            f'{reopen} >> "$LOG" 2>&1',
            "finish true installed",
        ]
    elif k == "appimage":
        start_it = (launch or 'nohup "$IMAGE"') + ' >/dev/null 2>&1 &'
        lines += [
            f"NEWFILE={_q(job['file'])}; IMAGE={_q(job['target'])}",
            f'fail() {{ {start_it} finish false "$1"; }}',
            'cp "$NEWFILE" "$IMAGE.new" && chmod +x "$IMAGE.new" || { rm -f "$IMAGE.new"; fail copy; }',
            'mv "$IMAGE.new" "$IMAGE" || { rm -f "$IMAGE.new"; fail swap; }',
            'rm -f "$NEWFILE"',
            start_it,
            "finish true installed",
        ]
    elif k == "uv-tool":
        install = [job["uv"], "tool", "install", "--force", "--reinstall", *job.get("uv_flags", []), "--python", "3.13", job["file"]]
        again = (" ".join(_q(x) for x in job["relaunch"]) + ' >> "$LOG" 2>&1 &') if job.get("relaunch") else ":;"
        lines += [
            f'fail() {{ {again} finish false "$1"; }}',
            " ".join(_q(x) for x in install) + ' >> "$LOG" 2>&1 || fail install',
            f"rm -f {_q(job['file'])}",
            again,
            "finish true installed",
        ]
    else:
        raise ValueError(f"no sh helper for {k}")
    return "\n".join(lines) + "\n"


def _ps(value: Any) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def ps_helper(job: Dict[str, Any]) -> str:
    """The replacement as a PowerShell script (Windows)."""
    # hashtables, not nested arrays: @(@(1, 'x')) is unrolled by PowerShell into two items (critic 2026-12-05)
    waits = ", ".join(f"@{{p = {proc['pid']}; s = {_ps(proc['started'])}}}" for proc in job["wait"]) or ""
    lines = [
        "# Written by Tribunal AI to install an update (core/self_update.py). It deletes itself when done.",
        "$ErrorActionPreference = 'Continue'",
        f"$Result = {_ps(job['result'])}; $Log = {_ps(job['log'])}; $Version = {_ps(job['version'])}",
        "function Say($t) { Add-Content -LiteralPath $Log -Value $t -Encoding UTF8 }",
        "function Finish($ok, $step) {",
        "  $o = [ordered]@{ version = $Version; ok = $ok; step = $step; at = (Get-Date).ToUniversalTime().ToString('s') + 'Z' }",
        "  [IO.File]::WriteAllText($Result, ($o | ConvertTo-Json -Compress), (New-Object Text.UTF8Encoding $false))",
        "  Say \"done: $ok $step\"; Remove-Item -LiteralPath $PSCommandPath -ErrorAction SilentlyContinue; exit 0",
        "}",
        "function Alive($p, $want) {",
        "  try { $x = Get-Process -Id $p -ErrorAction Stop } catch { return $false }",
        "  return ([DateTimeOffset]$x.StartTime).ToUnixTimeSeconds().ToString() -eq $want",
        "}",
        f"$Wait = @({waits})",
        "Say \"update to ${Version}: waiting for Tribunal to close\"",
        "$waited = 0",
        "while ($true) {",
        "  $busy = $false; foreach ($w in $Wait) { if (Alive $w.p $w.s) { $busy = $true } }",
        "  if (-not $busy) { break }",
        f"  $waited++; if ($waited -ge {WAIT_SECONDS}) {{ foreach ($w in $Wait) {{ if (Alive $w.p $w.s) {{ Stop-Process -Id $w.p -Force -ErrorAction SilentlyContinue }} }} }}",
        f"  if ($waited -ge {WAIT_SECONDS + 10}) {{ Finish $false 'wait' }}",
        "  Start-Sleep -Seconds 1",
        "}",
    ]
    k = job["kind"]
    if k == "windows-setup":
        start_app = (f"Start-Process -FilePath {_ps(job['launch'][0])} -ArgumentList " + ",".join(_ps(a) for a in job["launch"][1:]) + " -WindowStyle Hidden"
                     if job.get("launch") else
                     "Start-Process -FilePath (Join-Path $App 'python\\pythonw.exe') -ArgumentList " + ",".join(_ps(a) for a in LAUNCH_ARGS)
                     + " -WorkingDirectory ([Environment]::GetFolderPath('MyDocuments'))")
        lines += [
            f"$Setup = {_ps(job['file'])}; $App = {_ps(job['target'])}",
            "$p = Start-Process -FilePath $Setup -ArgumentList '/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/CURRENTUSER' -PassThru -Wait",
            "if ($p.ExitCode -ne 0) {",
            # the installer is kept: running it by hand puts a working copy back (it may have removed the old one)
            '  Say "setup exited $($p.ExitCode); the installer stays at $Setup"',
            f"  try {{ {start_app} }} catch {{ Say \"could not start the old version: $_\" }}",
            "  Finish $false 'install'",
            "}",
            "Remove-Item -LiteralPath $Setup -ErrorAction SilentlyContinue",
            start_app,
            "Finish $true 'installed'",
        ]
    elif k == "uv-tool":
        args = ["tool", "install", "--force", "--reinstall", *job.get("uv_flags", []), "--python", "3.13", job["file"]]
        again = ""
        if job.get("relaunch"):
            exe, *rest = job["relaunch"]
            again = f"Start-Process -FilePath {_ps(exe)} -ArgumentList " + ",".join(_ps(a) for a in rest) + " -WindowStyle Hidden"
        lines += [
            f"& {_ps(job['uv'])} " + " ".join(_ps(a) for a in args) + " *>> $Log",
            "if ($LASTEXITCODE -ne 0) { " + (f"try {{ {again} }} catch {{ }}; " if again else "") + "Finish $false 'install' }",
            f"Remove-Item -LiteralPath {_ps(job['file'])} -ErrorAction SilentlyContinue",
        ]
        if again:
            lines.append(again)
        lines.append("Finish $true 'installed'")
    else:
        raise ValueError(f"no PowerShell helper for {k}")
    return "\n".join(lines) + "\n"


def _uv_flags(uv: str) -> List[str]:
    """--managed-python where uv knows it (the installers do the same): never a system Python that may lack pieces."""
    try:
        text = subprocess.run([uv, "tool", "install", "--help"], capture_output=True, text=True, timeout=20).stdout
        return ["--managed-python"] if "--managed-python" in text else ["--python-preference=only-managed"]
    except Exception:
        return ["--python-preference=only-managed"]


def write_helper(job: Dict[str, Any], folder: Path) -> List[str]:
    """Write the helper for this job; returns the command that runs it."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        script = folder / "tribunal-update.ps1"
        script.write_text("﻿" + ps_helper(job), encoding="utf-8")         # a BOM: PowerShell 5 reads UTF-8 then
        return ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", str(script)]
    script = folder / "tribunal-update.sh"
    script.write_text(sh_helper(job), encoding="utf-8")
    script.chmod(0o700)
    return ["/bin/sh", str(script)]


def spawn(command: List[str]) -> None:
    """Start the helper so that it outlives this console and the window that started it."""
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0x8) \
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)
    else:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)


# ---- the whole update -------------------------------------------------------------------------------------------------

def fetch(check: Dict[str, Any], progress: Callable[[Optional[int]], None] = lambda p: None) -> Dict[str, Any]:
    """The download half: the job with its checked file, no helper yet. Raises with a reason."""
    the_plan = plan(check)
    if not the_plan["can_install"]:
        raise RuntimeError(the_plan["why_not"] or "nothing to install")
    copy, tag = kind(), str(check["latest"])
    work = data_dir() / "updates" / re.sub(r"[^A-Za-z0-9._-]", "_", tag)
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    job: Dict[str, Any] = {"kind": copy["kind"], "target": copy.get("target"), "version": tag,   # "launch": tests only
                           "result": str(data_dir() / "update-result.json"), "log": str(data_dir() / "update.log")}
    job["file"] = str(download(_asset_for(check, copy), work, progress))
    if copy["kind"] == "uv-tool":
        uv = _uv()
        job.update(uv=uv, uv_flags=_uv_flags(uv))
    return job


def hand_over(job: Dict[str, Any], wait_pids: List[int], windows_open: bool) -> List[str]:
    """The second half, at the last moment: the processes to wait for as they are now, how to open the new version,
    the helper written. Returns the command that runs it."""
    job = {**job, "wait": processes(wait_pids)}
    if job["kind"] == "uv-tool":
        tribunal = _tribunal()
        if tribunal:
            # a window was open: open one again; in the browser the old tab reloads when the console answers again
            job["relaunch"] = [tribunal, "app", "--detach"] if windows_open and sys.platform != "linux" else [tribunal, "start"]
    return write_helper(job, Path(tempfile.mkdtemp(prefix="tribunal-update-")))


def begin(check: Dict[str, Any], current: Callable[[], Dict[str, Any]], still_idle: Callable[[], bool],
          shutdown: Callable[[List[int]], None]) -> bool:
    """Start an update in the background: download and check, then - if nothing started meanwhile - read which
    processes run now (current() -> {"pids", "windows"}), hand over to the helper and shut down. False when one is
    already under way."""
    with _lock:
        if _state["phase"] in ("downloading", "restarting"):
            return False
        _state.update(phase="downloading", progress=0, error=None, version=check.get("latest"))

    def work() -> None:
        try:
            job = fetch(check, progress=lambda p: _set(progress=p))
            if not still_idle():
                raise RuntimeError("work started while downloading")
            now = current()
            command = hand_over(job, now["pids"], bool(now["windows"]))
            clear_result()
            data_dir().mkdir(parents=True, exist_ok=True)
            (data_dir() / "update.log").write_text(f"{datetime.utcnow().isoformat()} update to {check.get('latest')}\n", encoding="utf-8")
            spawn(command)
            _set(phase="restarting", progress=100)
            time.sleep(0.8)                        # the page reads "다시 켜는 중" before the console goes
            shutdown(now["windows"])
        except Exception as exc:
            _set(phase="failed", error=str(exc)[:300])
    threading.Thread(target=work, name="tribunal-update", daemon=True).start()
    return True

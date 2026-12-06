"""The in-app update (core/self_update.py, core/updates.py): which copy this is, what the card offers, a download that
must match its published sha256, and the helper scripts that replace the program once it has closed. Nothing here
reaches the network or replaces a real installation: a local HTTP server stands in for GitHub, fake files for the
installed program."""
import hashlib
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from core import self_update, updates
from tests.test_v301_companion_http import http_server, request  # noqa: F401

POSIX = os.name != "nt"


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("TRIBUNAL_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("TRIBUNAL_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(updates, "current", lambda: "3.2.0")
    monkeypatch.setattr(self_update, "_state", {"phase": "idle", "progress": None, "error": None, "version": None})
    return tmp_path


def release(assets, notes="- One\n- Two `code`\n- [Three](https://x)\n- Four"):
    return {"current": "3.2.0", "latest": "v3.3.0", "newer": True, "url": "https://github.com/01-june-0/tribunal-ai/releases/tag/v3.3.0",
            "notes": notes, "assets": assets, "checked_at": 1, "last_ok": True}


def asset(name, data=b"x"):
    return {"name": name, "url": f"https://github.com/01-june-0/tribunal-ai/releases/download/v3.3.0/{name}",
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def fake_bundle(monkeypatch, prefix: Path, kind: str, suffix: str):
    prefix.mkdir(parents=True, exist_ok=True)
    (prefix / "tribunal-bundle.json").write_text(json.dumps({"kind": kind, "suffix": suffix}), encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "base_prefix", str(prefix))


# ---- what this copy is and what the card offers -----------------------------------------------------------------------

def test_the_highlights_are_the_first_bullet_lines_as_plain_text():
    assert self_update.highlights("## 3.3.0\n- One\n* Two `code`\n- [Three](https://x)\n- Four") == ["One", "Two code", "Three"]
    assert self_update.highlights("no bullets here") == []


def test_the_kind_comes_from_the_marker_never_from_paths(home, monkeypatch, tmp_path):
    app = tmp_path / "Applications" / "Tribunal AI.app"
    fake_bundle(monkeypatch, app / "Contents" / "Resources" / "python", "mac-app", "macos-arm64.dmg")
    assert self_update.kind() == {"kind": "mac-app", "target": str(app), "suffix": "macos-arm64.dmg"}
    fake_bundle(monkeypatch, tmp_path / "Programs" / "Tribunal AI" / "python", "windows-setup", "windows-x64-setup.exe")
    assert self_update.kind()["target"] == str(tmp_path / "Programs" / "Tribunal AI")
    image = tmp_path / "Tribunal.AppImage"
    image.write_text("x")
    fake_bundle(monkeypatch, tmp_path / "mnt" / "usr" / "python", "appimage", "linux-x86_64.AppImage")
    monkeypatch.setenv("APPIMAGE", str(image))
    assert self_update.kind()["target"] == str(image)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "nothing"))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "nothing"))
    monkeypatch.setattr(self_update, "installed", lambda: True)
    monkeypatch.setattr(self_update, "_under_uv_tools", lambda: True)
    assert self_update.kind()["kind"] == "uv-tool"
    monkeypatch.setattr(self_update, "_under_uv_tools", lambda: False)
    assert self_update.kind()["kind"] == "other"                          # pip or pipx: not reinstalled with uv
    monkeypatch.setattr(self_update, "installed", lambda: False)
    assert self_update.kind()["kind"] == "source"


def test_a_uv_tool_copy_takes_the_releases_wheel(home, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "tools" / "tribunal-ai"))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "tools" / "tribunal-ai"))
    monkeypatch.setattr(self_update, "installed", lambda: True)
    monkeypatch.setattr(self_update, "_uv_tool_dirs", lambda: [tmp_path / "tools"])
    monkeypatch.setattr(self_update, "_uv", lambda: "/usr/bin/uv")
    files = [asset("Tribunal-AI-3.3.0-macos-arm64.dmg"), asset("tribunal_ai-3.3.0-py3-none-any.whl")]
    p = self_update.plan(release(files))
    assert p["kind"] == "uv-tool" and p["can_install"] and p["asset"]["name"] == "tribunal_ai-3.3.0-py3-none-any.whl"
    assert self_update.plan(release(files[:1]))["why_not"] == "no file for this system in the release"


def test_the_plan_picks_this_systems_file_or_says_why_not(home, monkeypatch, tmp_path):
    app = tmp_path / "Applications" / "Tribunal AI.app"
    fake_bundle(monkeypatch, app / "Contents" / "Resources" / "python", "mac-app", "macos-x86_64.dmg")
    files = [asset("Tribunal-AI-3.3.0-macos-arm64.dmg"), asset("Tribunal-AI-3.3.0-macos-x86_64.dmg")]
    p = self_update.plan(release(files))
    assert p["can_install"] and p["asset"]["name"] == "Tribunal-AI-3.3.0-macos-x86_64.dmg" and p["highlights"] == ["One", "Two code", "Three"]
    assert self_update.plan(release(files[:1]))["why_not"] == "no file for this system in the release"
    assert self_update.plan({**release(files), "newer": False})["can_install"] is False
    monkeypatch.setattr(self_update, "installed", lambda: False)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "x"))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "x"))
    assert self_update.plan(release(files))["why_not"] == "source checkout"


def test_only_files_of_this_repository_with_a_sha256_are_kept():
    tag = "v3.3.0"
    data = {"assets": [
        {"name": "a.dmg", "browser_download_url": f"https://github.com/{updates.REPO}/releases/download/{tag}/a.dmg", "digest": "sha256:" + "a" * 64, "size": 3},
        {"name": "b.dmg", "browser_download_url": "https://evil.example/b.dmg", "digest": "sha256:" + "b" * 64},
        {"name": "c.dmg", "browser_download_url": f"https://github.com/{updates.REPO}/releases/download/{tag}/c.dmg", "digest": None},
        {"name": "d.dmg", "browser_download_url": f"https://github.com/{updates.REPO}/releases/download/v9/d.dmg", "digest": "sha256:" + "d" * 64}]}
    assert [a["name"] for a in updates._assets(data, tag)] == ["a.dmg"]


# ---- the download -----------------------------------------------------------------------------------------------------

@pytest.fixture
def server(monkeypatch):
    files = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = files.get(self.path)
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *a):
            pass
    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    monkeypatch.setenv("TRIBUNAL_UPDATE_API", base)
    monkeypatch.setattr(updates, "API", base)
    yield base, files
    httpd.shutdown()


def test_a_download_is_kept_only_when_it_matches_its_published_sha256(home, server, tmp_path):
    base, files = server
    files["/download/v3.3.0/T.dmg"] = b"the real installer" * 1000
    good = {"name": "T.dmg", "url": f"{base}/download/v3.3.0/T.dmg", "size": 18000,
            "sha256": hashlib.sha256(files["/download/v3.3.0/T.dmg"]).hexdigest()}
    seen = []
    path = self_update.download(good, tmp_path / "dl", seen.append)
    assert path.read_bytes() == files["/download/v3.3.0/T.dmg"] and seen[-1] == 100
    with pytest.raises(ValueError, match="sha256"):
        self_update.download({**good, "sha256": "0" * 64}, tmp_path / "dl2", lambda p: None)
    assert not (tmp_path / "dl2" / "T.dmg").exists()                         # a file that does not match is not kept
    with pytest.raises(ValueError, match="repository"):
        self_update.download({**good, "url": "http://127.0.0.2:1/download/v3.3.0/T.dmg"}, tmp_path / "dl3", lambda p: None)


# ---- the helper scripts -----------------------------------------------------------------------------------------------

def run_helper(job, tmp_path, timeout=60):
    command = self_update.write_helper(job, tmp_path / "helper")
    done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    assert done.returncode == 0, done.stderr
    return json.loads(Path(job["result"]).read_text(encoding="utf-8-sig"))


def a_process(seconds):
    """A process to wait for, ending by itself after a while."""
    proc = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})"])
    return proc, self_update.processes([proc.pid])


@pytest.mark.skipif(not POSIX, reason="the /bin/sh helper")
def test_the_appimage_is_replaced_after_tribunal_has_closed_and_the_new_one_started(home, tmp_path):
    image = tmp_path / "Tribunal.AppImage"
    image.write_text("old\n")
    new = tmp_path / "dl" / "new.AppImage"
    new.parent.mkdir()
    started = tmp_path / "started"
    new.write_text(f"#!/bin/sh\necho new > {started}\n")
    proc, wait = a_process(2)
    t0 = time.time()
    result = run_helper({"kind": "appimage", "target": str(image), "file": str(new), "version": "v3.3.0", "wait": wait,
                         "result": str(tmp_path / "result.json"), "log": str(tmp_path / "update.log"),
                         "launch": [str(image)]}, tmp_path)
    assert time.time() - t0 >= 1.5                                             # it waited for the running copy
    assert result == {"version": "v3.3.0", "ok": True, "step": "installed", "at": result["at"]}
    assert image.read_text().startswith("#!/bin/sh") and os.access(image, os.X_OK) and not new.exists()
    for _ in range(50):
        if started.exists():
            break
        time.sleep(0.1)
    assert started.read_text().strip() == "new"
    proc.wait()


@pytest.mark.skipif(not POSIX, reason="the /bin/sh helper")
def test_a_failed_appimage_update_keeps_and_reopens_the_old_one(home, tmp_path):
    image = tmp_path / "Tribunal.AppImage"
    image.write_text("old\n")
    reopened = tmp_path / "reopened"
    result = run_helper({"kind": "appimage", "target": str(image), "file": str(tmp_path / "missing.AppImage"), "version": "v3.3.0",
                         "wait": [], "result": str(tmp_path / "result.json"), "log": str(tmp_path / "update.log"),
                         "launch": ["/bin/sh", "-c", f"echo old > {reopened}"]}, tmp_path)
    assert result["ok"] is False and result["step"] == "copy" and image.read_text() == "old\n"
    for _ in range(50):
        if reopened.exists():
            break
        time.sleep(0.1)
    assert reopened.read_text().strip() == "old"                              # never left with nothing open


@pytest.mark.skipif(sys.platform != "darwin", reason="hdiutil")
def test_the_mac_app_is_swapped_from_the_dmg_and_kept_when_the_copy_fails(home, tmp_path):
    source = tmp_path / "src"
    (source / "Tribunal AI.app" / "Contents").mkdir(parents=True)
    (source / "Tribunal AI.app" / "Contents" / "version").write_text("new\n")
    dmg = tmp_path / "dl" / "T.dmg"
    dmg.parent.mkdir()
    subprocess.run(["hdiutil", "create", "-quiet", "-volname", "T", "-srcfolder", str(source), "-format", "UDZO", str(dmg)], check=True)
    apps = tmp_path / "Applications"
    (apps / "Tribunal AI.app" / "Contents").mkdir(parents=True)
    (apps / "Tribunal AI.app" / "Contents" / "version").write_text("old\n")
    job = {"kind": "mac-app", "target": str(apps / "Tribunal AI.app"), "file": str(dmg), "version": "v3.3.0", "wait": [],
           "result": str(tmp_path / "result.json"), "log": str(tmp_path / "update.log"), "launch": ["true"]}
    assert run_helper(job, tmp_path)["ok"] is True
    assert (apps / "Tribunal AI.app" / "Contents" / "version").read_text() == "new\n"
    assert sorted(p.name for p in apps.iterdir()) == ["Tribunal AI.app"]       # no .new / .old left behind
    broken = {**job, "file": str(tmp_path / "missing.dmg"), "result": str(tmp_path / "r2.json")}
    assert run_helper(broken, tmp_path)["step"] == "mount"
    assert (apps / "Tribunal AI.app" / "Contents" / "version").read_text() == "new\n"   # the working app stays


@pytest.mark.skipif(not POSIX, reason="the /bin/sh helper")
def test_the_uv_install_reinstalls_the_checked_wheel_and_opens_it_again(home, tmp_path):
    calls = tmp_path / "calls"
    uv = tmp_path / "uv"
    uv.write_text(f"#!/bin/sh\necho uv \"$@\" >> {calls}\n")
    uv.chmod(0o755)
    tribunal = tmp_path / "tribunal"
    tribunal.write_text(f"#!/bin/sh\necho tribunal \"$@\" >> {calls}\n")
    tribunal.chmod(0o755)
    wheel = tmp_path / "tribunal_ai-3.3.0-py3-none-any.whl"
    wheel.write_text("w")
    result = run_helper({"kind": "uv-tool", "uv": str(uv), "uv_flags": ["--managed-python"], "version": "v3.3.0", "wait": [],
                         "file": str(wheel),
                         "relaunch": [str(tribunal), "app", "--detach"],
                         "result": str(tmp_path / "result.json"), "log": str(tmp_path / "update.log")}, tmp_path)
    assert result["ok"] is True
    for _ in range(50):
        if calls.exists() and "\ntribunal app" in calls.read_text():
            break
        time.sleep(0.1)
    lines = calls.read_text().splitlines()
    assert lines[0] == f"uv tool install --force --reinstall --managed-python --python 3.13 {wheel}"
    assert not wheel.exists()
    assert lines[1] == "tribunal app --detach"
    failing = tmp_path / "uv-fails"
    failing.write_text("#!/bin/sh\nexit 1\n")
    failing.chmod(0o755)
    again = run_helper({"kind": "uv-tool", "uv": str(failing), "version": "v3.3.0", "wait": [], "file": str(tmp_path / "x.whl"),
                        "result": str(tmp_path / "r2.json"), "log": str(tmp_path / "update.log")}, tmp_path)
    assert again["ok"] is False and again["step"] == "install"


@pytest.mark.skipif(os.name != "nt", reason="the PowerShell helper")
def test_the_windows_setup_runs_silently_after_tribunal_has_closed(home, tmp_path):
    marker = tmp_path / "installed.txt"
    setup = tmp_path / "dl" / "setup.cmd"
    setup.parent.mkdir()
    setup.write_text(f"@echo off\r\necho %* > \"{marker}\"\r\nexit /b 0\r\n")
    started = tmp_path / "started.txt"
    proc, wait = a_process(2)
    t0 = time.time()
    result = run_helper({"kind": "windows-setup", "target": str(tmp_path / "Programs" / "Tribunal AI"), "file": str(setup),
                         "version": "v3.3.0", "wait": wait, "result": str(tmp_path / "result.json"),
                         "log": str(tmp_path / "update.log"),
                         "launch": ["cmd.exe", "/c", f"echo ok> \"{started}\""]}, tmp_path, timeout=120)
    assert time.time() - t0 >= 1.5                                             # one process to wait for is waited for
    assert result["ok"] is True and result["step"] == "installed"
    assert "/VERYSILENT" in marker.read_text() and "/CURRENTUSER" in marker.read_text()
    for _ in range(50):
        if started.exists():
            break
        time.sleep(0.2)
    assert started.exists()
    proc.wait()


# ---- starting it from the console -------------------------------------------------------------------------------------

def test_begin_hands_over_only_while_nothing_works_and_reads_the_processes_at_the_last_moment(home, monkeypatch):
    monkeypatch.setattr(self_update, "fetch", lambda check, progress: {"kind": "appimage"})
    handed = []
    monkeypatch.setattr(self_update, "hand_over", lambda job, pids, windows: handed.append((pids, windows)) or ["helper"])
    spawned, stopped = [], []
    monkeypatch.setattr(self_update, "spawn", spawned.append)
    now = {"pids": [1], "windows": []}
    assert self_update.begin(release([]), lambda: now, lambda: False, stopped.append)
    for _ in range(50):
        if self_update.state()["phase"] != "downloading":
            break
        time.sleep(0.05)
    assert self_update.state()["phase"] == "failed" and not spawned and not stopped
    self_update._state.update(phase="idle")
    now = {"pids": [1, 7], "windows": [7]}                                     # a window opened while downloading
    assert self_update.begin(release([]), lambda: now, lambda: True, stopped.append)
    for _ in range(60):
        if stopped:
            break
        time.sleep(0.05)
    assert handed == [([1, 7], True)] and spawned == [["helper"]] and stopped == [[7]]
    assert self_update.state()["phase"] == "restarting"
    assert self_update.begin(release([]), lambda: now, lambda: True, stopped.append) is False     # one at a time


def test_the_console_refuses_an_update_while_work_runs_and_holds_new_work_while_installing(home, monkeypatch, http_server):
    import dashboard_server
    ok = {"X-Tribunal-Token": "test-token", "Content-Type": "application/json"}
    monkeypatch.setattr(updates, "check", lambda *a, **k: release([]))
    monkeypatch.setattr(self_update, "plan", lambda check=None: {"can_install": True, "why_not": None, "newer": True})
    monkeypatch.setattr(dashboard_server, "work_idle", lambda: False)
    assert request(http_server, path="/ops/update/install", body="{}")[0] == 403              # the token is needed
    code, data = request(http_server, path="/ops/update/install", body="{}", headers=ok)
    assert code == 409 and json.loads(data)["status"] == "busy" and not dashboard_server.UPDATING.is_set()
    monkeypatch.setattr(dashboard_server, "work_idle", lambda: True)
    begun = []
    monkeypatch.setattr(self_update, "begin", lambda check, current, idle, shutdown: begun.append(current()["pids"]) or True)
    try:
        code, data = request(http_server, path="/ops/update/install", body="{}", headers=ok)
        assert code == 200 and json.loads(data) == {"status": "started", "version": "v3.3.0"}
        assert begun and begun[0][0] == os.getpid() and dashboard_server.UPDATING.is_set()
        assert dashboard_server.submit_chat("hello")["status"] == "busy"           # nothing new starts meanwhile
    finally:
        dashboard_server.UPDATING.clear()


def test_the_card_reads_the_plan_and_the_switch_is_kept(home, monkeypatch, http_server):
    ok = {"X-Tribunal-Token": "test-token", "Content-Type": "application/json"}
    seen = []
    monkeypatch.setattr(updates, "check", lambda *a, **k: seen.append(k) or release([]))
    code, data = request(http_server, method="GET", path="/ops/update", body=None)
    assert code == 200 and json.loads(data)["auto"] is True and seen[-1] == {"fetch": True}
    code, data = request(http_server, path="/ops/update/auto", body=json.dumps({"auto": False}), headers=ok)
    assert json.loads(data) == {"auto": False}
    request(http_server, method="GET", path="/ops/update", body=None)
    assert seen[-1] == {"fetch": False}                                         # switched off: only what is remembered
    request(http_server, path="/ops/update/check", body="{}", headers=ok)
    assert seen[-1] == {"force": True}                                          # 「지금 확인」 always asks

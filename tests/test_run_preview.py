"""core/run_preview.py: "실행해 보기" - how a finished result is started, and that only the plan shown is started.

Nothing here opens a terminal or a browser: the launcher is replaced in every test that starts something."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import run_preview as rp

PY = rp._python(Path('.no-venv-here'))          # what a bare Python is called here: python3, or python on Windows


def test_a_powershell_call_becomes_a_line_cmd_and_sh_can_run():
    # seen on Windows: the Maker wrote PowerShell's call operator and cmd said "& was unexpected at this time"
    py = r"C:\Users\u\AppData\Roaming\uv\tools\tribunal-ai\Scripts\python.exe"
    got = rp.clean_spec({"command": f"& '{py}' -m http.server 8000 --bind 127.0.0.1", "kind": "web"})
    assert got["command"] == f'{py} -m http.server 8000 --bind 127.0.0.1'
    assert rp._from_powershell("& python main.py") == "python main.py"          # still found by _real_python
    assert rp._from_powershell('& "C:\\a b\\py.exe" main.py') == '"C:\\a b\\py.exe" main.py'
    assert rp._from_powershell(r"& .\venv\Scripts\python.exe 'my game.py' --x 'y'") == \
        r'.\venv\Scripts\python.exe "my game.py" --x "y"'
    pct = "%%" if rp.os.name == "nt" else "%"
    assert rp._from_powershell("& x '50%'") == f'x "50{pct}"'
    for left in ("npm install && npm start", "python3 app.py 'a b'", "&& x", "& ''", "echo a & echo b"):
        assert rp._from_powershell(left) == left                                  # anything else stays as it was
    assert "cmd.exe" in rp.RUN_SHELL or "/bin/sh" in rp.RUN_SHELL


def test_the_maker_run_field_is_kept_only_when_safe():
    ok = rp.clean_spec({"command": "npm run dev", "kind": "web", "url": "http://localhost:5173/", "open": ""})
    assert ok == {"command": "npm run dev", "kind": "web", "url": "http://localhost:5173/", "open": ""}
    assert rp.clean_spec({"command": "a\nrm -rf ~"}) is None                       # one line only
    assert rp.clean_spec({"command": "x" * 301}) is None
    assert rp.clean_spec({"command": "", "open": "../outside.html"}) is None        # nothing usable left
    assert rp.clean_spec({"open": "web/index.html"}) == {"command": "", "kind": "web", "url": "", "open": "web/index.html"}
    assert rp.clean_spec({"command": "python3 app.py", "url": "http://evil.example/"})["url"] == ""   # only local pages
    assert rp.clean_spec({"command": "python3 app.py", "kind": "rocket"})["kind"] == "terminal"
    assert rp.clean_spec({"open": "Tool.app"}) is None and rp.clean_spec("npm start") is None


def _write(root: Path, files: dict) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def test_guessing_from_the_files(tmp_path):
    web = _write(tmp_path / "web", {"package.json": json.dumps({"scripts": {"dev": "vite", "test": "vitest"}})})
    assert rp.guess(web) == {"command": "npm install && npm run dev", "kind": "web", "url": "", "open": ""}
    (web / "node_modules").mkdir()
    assert rp.guess(web)["command"] == "npm run dev"
    app = _write(tmp_path / "app", {"package.json": json.dumps({"scripts": {"start": "electron ."}, "devDependencies": {"electron": "1"}})})
    assert rp.guess(app)["kind"] == "gui" and rp.guess(app)["command"].endswith("npm start")
    page = _write(tmp_path / "page", {"public/index.html": "<h1>hi</h1>"})
    assert rp.guess(page) == {"command": "", "kind": "web", "url": "", "open": "public/index.html"}
    gui = _write(tmp_path / "gui", {"src/mines.py": "import tkinter\nif __name__ == '__main__':\n    pass\n",
                                    "src/util.py": "x = 1\n", "tests/test_mines.py": "if __name__ == '__main__': pass\n"})
    assert rp.guess(gui) == {"command": f"{PY} -m src.mines", "kind": "gui", "url": "", "open": ""}
    cli = _write(tmp_path / "cli", {"main.py": "def main(): pass\nif __name__ == \"__main__\":\n    main()\n"})
    assert rp.guess(cli) == {"command": f"{PY} main.py", "kind": "terminal", "url": "", "open": ""}
    import os
    rel = (".venv", "Scripts", "python.exe") if os.name == "nt" else (".venv", "bin", "python")
    (cli.joinpath(*rel[:-1])).mkdir(parents=True); cli.joinpath(*rel).write_text("")
    sep = "\\" if os.name == "nt" else "/"
    assert rp.guess(cli)["command"] == sep.join(rel) + " main.py"                  # the project's own environment
    assert rp.guess(_write(tmp_path / "lib", {"src/calc.py": "def add(a, b):\n    return a + b\n"})) is None


@pytest.fixture
def python_commands(monkeypatch):
    """These plans assume both command names work, even on a Windows Store-only PATH."""
    which = rp.shutil.which

    def resolve(name, *args, **kwargs):
        if name in ("python", "python3"):
            return sys.executable
        return which(name, *args, **kwargs)

    monkeypatch.setattr(rp.shutil, "which", resolve)


class _RM:
    """Just enough of ResultManager for plan()."""
    def __init__(self, tmp, state="READY", run_state="PASS", worktree=True):
        self.base = tmp
        self.project = _write(tmp / "proj", {"README.md": "x"}); (self.project / ".git").mkdir(exist_ok=True)
        self.wt = self.project / ".director_worktrees" / "RUN-1"
        if worktree:
            _write(self.wt, {"main.py": "if __name__ == '__main__':\n    print('hi')\n"})
        self.state = state
        self.sm = SimpleNamespace(get_run=lambda rid: {"current_state": run_state, "project_path": str(self.project),
                                                        "worktree_path": str(self.wt)})
        self.runs = tmp / "runs"

    def result_state(self, run_id): return {"state": self.state}
    def builds_on(self, run_id): return ["RUN-0"]
    def run_dir(self, run_id): return self.runs / run_id
    def worktree_contained(self, project, wt): return str(wt).startswith(str(Path(project) / ".director_worktrees"))


def test_the_plan_runs_a_waiting_result_in_a_copy_and_an_applied_one_in_the_project(tmp_path, python_commands):
    rm = _RM(tmp_path)
    p = rp.plan("RUN-1", rm=rm)
    assert p["found"] and p["where"] == "copy" and p["command"] == f"{PY} main.py" and p["source"] == "guess"
    _write(rm.runs / "RUN-0", {"maker.json": json.dumps({"run": {"command": "python3 main.py --big", "kind": "gui"}})})
    assert rp.plan("RUN-1", rm=rm)["command"] == "python3 main.py --big"           # an earlier step said how
    _write(rm.runs / "RUN-1", {"maker.json": json.dumps({"run": None})})
    assert rp.plan("RUN-1", rm=rm)["source"] == "maker"
    rm.state = "APPLIED"
    _write(rm.project, {"index.html": "<p>"})
    assert rp.plan("RUN-1", rm=rm)["where"] == "project"
    rm.state = "DISCARDED"
    assert rp.plan("RUN-1", rm=rm) == {"found": False, "reason": "discarded"}
    assert rp.plan("RUN-1", rm=_RM(tmp_path / "b", run_state="FAIL"))["found"] is False
    assert rp.plan("RUN-1", rm=_RM(tmp_path / "c", worktree=False))["reason"] == "worktree missing"


def test_a_static_page_is_served_on_a_free_local_port(tmp_path, python_commands):
    rm = _RM(tmp_path)
    (rm.wt / "main.py").unlink(); _write(rm.wt, {"index.html": "<p>hi</p>"})
    p = rp.plan("RUN-1", rm=rm)
    assert p["command"] == f"{PY} -m http.server --bind 127.0.0.1 <port>" and p["open"] == "index.html"
    seen = []
    out = rp.start("RUN-1", p["command"], launcher=lambda rid, folder, command, page: seen.append((folder, command, page)) or True, rm=rm)
    folder, command, page = seen[0]
    port = command.rsplit(" ", 1)[1]
    assert out["status"] == "started" and port.isdigit() and page == f"http://127.0.0.1:{port}/index.html"
    assert folder != rm.wt and (folder / "index.html").is_file() and not (folder / ".git").exists()   # a copy


def test_only_the_plan_that_was_shown_starts(tmp_path, python_commands):
    rm = _RM(tmp_path)
    started = []
    launcher = lambda *a: started.append(a) or True
    assert rp.start("RUN-1", "rm -rf ~", launcher=launcher, rm=rm)["status"] == "stale" and started == []
    out = rp.start("RUN-1", f"{PY} main.py", launcher=launcher, rm=rm)
    assert out["status"] == "started" and out["where"] == "copy"
    copy = Path(out["folder"])
    assert copy != rm.wt and (copy / "main.py").is_file()
    (copy / "save.dat").write_text("x")                                            # what the program writes
    assert not (rm.wt / "save.dat").exists()                                        # never reaches the result
    assert rp.start("RUN-1", f"{PY} main.py", launcher=lambda *a: False, rm=rm)["status"] == "manual"
    rm.state = "DISCARDED"
    assert rp.start("RUN-1", f"{PY} main.py", launcher=launcher, rm=rm)["status"] == "refused"


def test_the_terminal_script_runs_the_command_as_shown_and_waits(tmp_path):
    text = rp.posix_script(tmp_path / "my proj", "npm run dev", "http://127.0.0.1:5173/")
    lines = text.splitlines()
    assert lines[2] == f"cd '{tmp_path / 'my proj'}' || exit 1" and "npm run dev" in lines
    assert any(l.startswith("( sleep 3;") and "http://127.0.0.1:5173/" in l for l in lines) and lines[-1] == "read _"
    win = rp.windows_script(Path("C:/w/p"), "npm start", "")
    assert f'cd /d "{Path("C:/w/p")}"' in win and "npm start" in win and win.rstrip().endswith("pause")


def test_the_maker_reply_carries_the_run_field():
    src = (Path(__file__).resolve().parents[1] / "agents" / "proposal_maker.py").read_text(encoding="utf-8")
    assert '"run":{"command":"one shell line' in src and "run=clean_spec(proposal.get('run'))" in src


def test_guessing_stays_away_from_scripts_docs_and_odd_names(tmp_path):
    """critic: a scripts/ helper or a docs site must not be taken for the program; a broken package.json must not
    break the plan; a folder name a shell would read differently is never put into a command."""
    proj = _write(tmp_path / "p", {"scripts/reset_db.py": "if __name__ == '__main__':\n    drop()\n",
                                   "docs/index.html": "<p>docs</p>",
                                   "src/game_cli.py": "if __name__ == '__main__':\n    play()\n",
                                   "src/aaa_helper.py": "if __name__ == '__main__':\n    pass\n"})
    assert rp.guess(proj)["command"] == f"{PY} -m src.game_cli"                   # an entry-point name first
    assert rp.guess(_write(tmp_path / "d", {"docs/index.html": "<p>", "scripts/x.py": "if __name__ == '__main__': pass\n"})) is None
    assert rp.guess(_write(tmp_path / "j", {"package.json": "[]", "main.py": "if __name__ == '__main__': pass\n"}))["command"] == f"{PY} main.py"
    assert rp.guess(_write(tmp_path / "s", {"my app/run.py": "if __name__ == '__main__': pass\n"})) is None
    deep = _write(tmp_path / "n", {"node_modules/pkg/cli.py": "if __name__ == '__main__': pass\n",
                                   "a/b/c/main2.py": "if __name__ == '__main__': pass\n"})
    assert rp.guess(deep) is None                                                   # not inside dependencies, not deep down


def test_a_plan_that_moved_to_another_place_is_not_started(tmp_path):
    """Shown as "a temporary copy", applied meanwhile: it would run in the project now, so it is refused."""
    rm = _RM(tmp_path)
    p = rp.plan("RUN-1", rm=rm)
    shown = p["where"] + ":" + p["folder"]
    rm.state = "APPLIED"
    _write(rm.project, {"main.py": "if __name__ == '__main__':\n    print('hi')\n"})    # the same command works there
    assert rp.plan("RUN-1", rm=rm)["command"] == p["command"]
    started = []
    out = rp.start("RUN-1", p["command"], launcher=lambda *a: started.append(a) or True, rm=rm, expected_folder=shown)
    assert out["status"] == "stale" and started == []


def test_the_windows_script_shows_the_command_without_running_it_twice():
    win = rp.windows_script(Path("C:/w/100% p"), "npm install && npm run dev > log.txt", "http://127.0.0.1:5173/")
    lines = win.split("\r\n")
    assert lines[1] == "chcp 65001 >nul"                                                 # a Korean folder name survives
    assert lines[2] == f'cd /d "{Path("C:/w/100%% p")}"'
    assert lines[3] == "echo [Tribunal AI] npm install ^&^& npm run dev ^> log.txt"       # shown, not run
    assert "npm install && npm run dev > log.txt" in lines and not any(l.startswith('start ""') for l in lines)


def test_a_tkinter_app_gets_a_python_that_has_tkinter(tmp_path, monkeypatch):
    """Found on this Mac: Homebrew's python3 has no tkinter, so a windowed app only showed an import error. The plan
    names a Python that can open the window, and says so; nothing else is changed."""
    app = _write(tmp_path / "app", {"app.py": "import tkinter\nif __name__ == '__main__':\n    tkinter.Tk().mainloop()\n"})
    monkeypatch.setattr(rp, "_has_tk", lambda python: python == "/usr/bin/python3")
    monkeypatch.setattr(rp, "_version", lambda python: tuple(rp.sys.version_info[:2]))
    monkeypatch.setattr(rp.shutil, "which", lambda name: None)
    monkeypatch.setattr(rp.Path, "is_file", lambda self: True if self.as_posix() == "/usr/bin/python3" else Path.exists(self) and not Path.is_dir(self))
    assert rp._with_tk("python3 app.py", app) == ("/usr/bin/python3 app.py", {"tk": "switched", "from": "python3", "to": "/usr/bin/python3"})
    assert rp._with_tk("npm start", app) == ("npm start", None)                     # not a bare python
    assert rp._with_tk(".venv/bin/python app.py", app) == (".venv/bin/python app.py", None)
    plain = _write(tmp_path / "cli", {"main.py": "if __name__ == '__main__':\n    print(1)\n"})
    assert rp._with_tk("python3 main.py", plain) == ("python3 main.py", None)       # no tkinter in the project
    # Found running it: the only Python with tkinter was 3.9, the app was written for Tribunal's 3.13 (`float | None`
    # in a class body) and stopped at start. An older one is still offered, but with the reason and the fix.
    monkeypatch.setattr(rp, "_version", lambda python: (3, 0))       # older than any Python these tests run on
    monkeypatch.setattr(rp, "_tk_fix", lambda wanted: "brew install python-tk@%d.%d" % wanted)
    cmd, note = rp._with_tk("python3 app.py", app)
    want = "%d.%d" % tuple(rp.sys.version_info[:2])
    assert cmd == "/usr/bin/python3 app.py" and note == {"tk": "old", "from": "python3", "to": "/usr/bin/python3", "version": "3.0",
                                                         "wants": want, "fix": "brew install python-tk@" + want}
    monkeypatch.setattr(rp, "_has_tk", lambda python: False)
    assert rp._with_tk("python3 app.py", app) == ("python3 app.py", {"tk": "missing", "from": "python3", "fix": "brew install python-tk@" + want})


# ------------------------------------------------------------------ a `python` that is not really there

STUB = r"C:\Users\u\AppData\Local\Microsoft\WindowsApps\python.exe"


def _no_python(monkeypatch, which=lambda name: STUB):
    from core import run_preview, pythons
    monkeypatch.setattr(run_preview.shutil, "which", which)
    monkeypatch.setattr(run_preview, "_runs", lambda python: False)          # the stand-in prints "Python" and ends
    monkeypatch.setattr(run_preview, "_uses_tk", lambda root: False)
    monkeypatch.setattr(pythons, "project_python", lambda root, needs=None: "/tribunal/bin/python")
    return run_preview


def test_a_python_that_cannot_run_is_replaced_by_tribunals_own(tmp_path, monkeypatch):
    # seen on Windows: "실행해 보기" ran `python -m http.server`, the Store stand-in printed "Python" and it ended
    rp = _no_python(monkeypatch)
    command, note = rp._real_python("python -m http.server --bind 127.0.0.1 <port>", tmp_path)
    assert command.endswith(" -m http.server --bind 127.0.0.1 <port>") and "/tribunal/bin/python" in command
    assert note == {"python": "switched", "from": "python", "to": "/tribunal/bin/python"}
    rp = _no_python(monkeypatch, which=lambda name: None)                     # not installed at all
    assert rp._real_python("python3 app.py", tmp_path)[1]["from"] == "python3"


def test_every_part_and_the_py_launcher_options_are_handled(tmp_path, monkeypatch):
    rp = _no_python(monkeypatch)
    command, _ = rp._real_python("python -m pip install -r requirements.txt && python app.py", tmp_path)
    assert "python " not in command.replace("/tribunal/bin/python", "") and command.count("/tribunal/bin/python") == 2
    command, _ = rp._real_python("py -3.12 app.py", tmp_path)
    assert command.endswith(" app.py") and "-3.12" not in command


def test_a_python_that_runs_is_kept_even_from_the_store_folder(tmp_path, monkeypatch):
    # a Python installed from the Microsoft Store lives in WindowsApps too, and does run
    from core import run_preview
    monkeypatch.setattr(run_preview.shutil, "which", lambda name: STUB)
    monkeypatch.setattr(run_preview, "_runs", lambda python: True)
    assert run_preview._real_python("python app.py", tmp_path) == ("python app.py", None)


def test_other_commands_are_left_alone(tmp_path, monkeypatch):
    rp = _no_python(monkeypatch, which=lambda name: None)
    assert rp._real_python("npm start", tmp_path) == ("npm start", None)
    assert rp._real_python("python", tmp_path) == ("python", None)
    assert rp._real_python("mypython app.py", tmp_path) == ("mypython app.py", None)


def test_runs_asks_the_interpreter_itself():
    import sys
    from core.run_preview import _runs
    assert _runs(sys.executable) is True
    assert _runs("/nonexistent/python") is False


def test_the_page_opens_only_once_the_server_answers():
    """Reported on Windows: the window only printed the address. Tribunal now opens the page itself, and only after
    the server accepts a connection, so a slow start never shows an error page."""
    import socket as _s
    import threading as _t
    opened = []
    with _s.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    page = f"http://127.0.0.1:{port}/index.html"
    assert rp._open_when_up(page, wait=0.6, opener=opened.append) is False and opened == []   # nothing there: not opened
    server = _s.socket()
    server.bind(("127.0.0.1", port))
    timer = _t.Timer(0.4, server.listen)                                                    # comes up a moment later
    timer.start()
    try:
        assert rp._open_when_up(page, wait=10, opener=opened.append) is True and opened == [page]
    finally:
        timer.join()
        server.close()
    assert rp._open_when_up("not a url", wait=0.1, opener=opened.append) is False and len(opened) == 1


def test_the_windows_window_says_the_browser_opens_by_itself():
    win = rp.windows_script(Path("C:/w/p"), "python -m http.server", "http://127.0.0.1:5052/index.html")
    assert "echo [Tribunal AI] the browser opens once the server is up; if not, open: http://127.0.0.1:5052/index.html" in win


def test_a_page_already_served_by_something_else_is_not_opened(tmp_path, monkeypatch):
    """critic: a fixed port another program already uses would open that program's page, not the result's."""
    calls, threads = [], []
    monkeypatch.setattr(rp.os, "name", "nt")
    monkeypatch.setattr(rp.sys, "platform", "win32")
    monkeypatch.setattr(rp.subprocess, "Popen", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(rp.threading, "Thread", lambda *a, **k: threads.append(k) or type("T", (), {"start": lambda self: None})())
    import core.cli_accounts as ca
    monkeypatch.setattr(ca, "_write_script", lambda name, text, folder: tmp_path / name)
    monkeypatch.setattr(rp, "_answers", lambda page: True)
    assert rp._open_terminal("RUN-1", tmp_path, "npm run dev", "http://localhost:3000/") and calls and threads == []
    monkeypatch.setattr(rp, "_answers", lambda page: False)
    assert rp._open_terminal("RUN-1", tmp_path, "npm run dev", "http://localhost:3000/") and len(threads) == 1


def test_a_fixed_port_still_held_by_an_earlier_try_becomes_a_free_one(tmp_path, python_commands):
    """Windows 2026-12-01: the window of the first try kept serving on 8000, so the second try failed at once and
    its page was never opened. A port the command names that is already taken is swapped for a free one."""
    import socket
    held = socket.socket(); held.bind(("127.0.0.1", 0)); held.listen(16)
    busy = held.getsockname()[1]
    try:
        rm = _RM(tmp_path)
        (rm.wt / "main.py").unlink(); _write(rm.wt, {"index.html": "<p>hi</p>"})
        run = {"command": f"{PY} -m http.server {busy} --bind 127.0.0.1", "kind": "web", "url": f"http://127.0.0.1:{busy}/"}
        _write(rm.runs / "RUN-1", {"maker.json": json.dumps({"run": run})})
        p = rp.plan("RUN-1", rm=rm)
        assert p["busy_port"] == busy and p["command"] == f"{PY} -m http.server <port> --bind 127.0.0.1"
        assert p["url"] == "http://127.0.0.1:<port>/"
        seen = []
        out = rp.start("RUN-1", p["command"], launcher=lambda rid, folder, command, page: seen.append((command, page)) or True, rm=rm)
        command, page = seen[0]
        port = command.split()[-3]
        assert out["status"] == "started" and port.isdigit() and int(port) != busy and page == f"http://127.0.0.1:{port}/"
        assert rp._busy_port(f"{PY} -m http.server 9 --bind 127.0.0.1", f"http://127.0.0.1:{busy}/")[2] is None   # not its own port
        fixed = rp.start("RUN-1", run["command"], launcher=lambda *a: True, rm=rm)   # shown while the port was free
        assert fixed["status"] == "started" and str(busy) not in fixed["command"]
    finally:
        held.close()
    p = rp.plan("RUN-1", rm=rm)                                   # free again: the command stays as the Maker wrote it
    assert p["busy_port"] is None and p["command"] == run["command"] and p["url"] == run["url"]
    seen.clear()                                                  # shown while it was taken, started once it came free
    assert rp.start("RUN-1", f"{PY} -m http.server <port> --bind 127.0.0.1", launcher=lambda rid, folder, command, page: seen.append(command) or True, rm=rm)["status"] == "started"
    assert seen == [run["command"]]


_HOLDER = """
import socket, subprocess, sys, time
if sys.argv[1] == 'child':
    s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(16)
    print(s.getsockname()[1], flush=True); time.sleep(120)
else:
    kid = subprocess.Popen([sys.executable, '-c', sys.argv[2], 'child', sys.argv[2]], stdout=subprocess.PIPE, text=True)
    print(kid.stdout.readline().strip(), flush=True); time.sleep(120)
"""


def _window(marker):
    """A stand-in for a try-out window: a process running `marker` (the script) whose child serves on a port."""
    import subprocess, sys
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, "parent", _HOLDER, marker], stdout=subprocess.PIPE, text=True)
    return proc, int(proc.stdout.readline().strip())


def test_an_earlier_try_window_is_closed_so_its_fixed_port_comes_free(tmp_path, python_commands):
    """Windows 2026-12-01 (follow-up): instead of moving to another port, the next try closes the window Tribunal
    opened before - with the server running in it - and starts on the port the Maker chose."""
    import psutil
    proc, busy = _window(str(tmp_path / "try-1.cmd"))
    try:
        rp._remember_try({"run_id": "RUN-0", "pid": proc.pid, "script": str(tmp_path / "try-1.cmd"), "port": busy})
        assert [t["port"] for t in rp.running_tries()] == [busy] and rp._answers(f"http://127.0.0.1:{busy}/")
        rm = _RM(tmp_path)
        (rm.wt / "main.py").unlink(); _write(rm.wt, {"index.html": "<p>hi</p>"})
        run = {"command": f"{PY} -m http.server {busy} --bind 127.0.0.1", "kind": "web", "url": f"http://127.0.0.1:{busy}/"}
        _write(rm.runs / "RUN-1", {"maker.json": json.dumps({"run": run})})
        p = rp.plan("RUN-1", rm=rm)
        assert p["busy_port"] is None and p["command"] == run["command"] and p["earlier_tries"] == 1   # ours: kept
        seen = []
        out = rp.start("RUN-1", p["command"], launcher=lambda rid, folder, command, page: seen.append((command, page)) or True, rm=rm)
        assert out["status"] == "started" and out["closed"] == 1 and seen == [(run["command"], run["url"])]
        proc.wait(timeout=10)
        assert not rp._answers(f"http://127.0.0.1:{busy}/")                # the child server ended with its window
        assert rp.running_tries() == [] and rp.plan("RUN-1", rm=rm)["earlier_tries"] == 0
    finally:
        for p in [proc] + [c for c in (psutil.Process(proc.pid).children(recursive=True) if proc.poll() is None else [])]:
            p.kill()


def test_only_the_windows_tribunal_opened_are_closed(tmp_path):
    """A number the system gave to another program since, or a process running something else, is never touched."""
    import psutil
    proc, _port = _window(str(tmp_path / "someone-else.cmd"))
    try:
        rp._remember_try({"run_id": "RUN-0", "pid": proc.pid, "script": str(tmp_path / "try-1.cmd"), "port": 1})
        rp._remember_try({"run_id": "RUN-0", "pid": proc.pid, "script": str(tmp_path / "someone-else.cmd"), "port": 2})
        rp._write_tries([dict(t, created=t["created"] - 100) if t["port"] == 2 else t for t in rp._read_tries()])
        assert rp.running_tries() == [] and rp.stop_tries() == 0 and proc.poll() is None
    finally:
        for p in psutil.Process(proc.pid).children(recursive=True) + [proc]:
            p.kill()


def test_the_macos_window_writes_its_number_for_tribunal():
    import shlex
    pidfile = Path("/data/run-scripts/try 1.pid")
    text = rp.posix_script(Path("/w/p"), "npm run dev", "", pidfile)
    assert text.splitlines()[2] == "echo $$ > " + shlex.quote(str(pidfile))       # this system's separators
    assert "$$" not in rp.posix_script(Path("/w/p"), "npm run dev", "")


def test_a_macos_window_is_found_by_the_number_it_writes(tmp_path, monkeypatch):
    """critic: a window that has not written its number yet is kept (not dropped), and found once it has."""
    import os, time
    pidfile, script = tmp_path / "try-1.pid", tmp_path / "try-1.command"
    pidfile.write_text("")
    rp._remember_try({"run_id": "RUN-0", "pidfile": str(pidfile), "script": str(script), "port": 1})
    assert rp.stop_tries() == 0 and len(rp._read_tries()) == 1                   # still starting: kept
    proc, _port = _window(str(script))
    try:
        pidfile.write_text(f"{proc.pid}\n")
        assert [t["port"] for t in rp.running_tries()] == [1]
        assert rp.stop_tries() == 1 and proc.wait(timeout=10) is not None and rp._read_tries() == []
    finally:
        if proc.poll() is None:
            proc.kill()
    rp._write_tries([{"pidfile": str(pidfile), "script": str(script), "at": time.time() - 60}])
    assert rp.stop_tries() == 0 and rp._read_tries() == []                       # never wrote it: given up


def test_the_windows_window_is_its_own_and_ends_with_its_script(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(rp.os, "name", "nt")
    monkeypatch.setattr(rp.sys, "platform", "win32")
    monkeypatch.setattr(rp.subprocess, "Popen", lambda args, **k: calls.append((args, k)) or SimpleNamespace(pid=None))
    import core.cli_accounts as ca
    monkeypatch.setattr(ca, "_write_script", lambda name, text, folder: tmp_path / name)
    kept = []
    monkeypatch.setattr(rp, "_remember_try", kept.append)                         # Windows paths cannot be written here
    assert rp._open_terminal("RUN-1", tmp_path, "python app.py", "")
    (args, kwargs), = calls
    assert args[:2] == ["cmd", "/c"] and "stdin" not in kwargs and "creationflags" in kwargs
    assert kept == [{"run_id": "RUN-1", "pid": None, "script": args[2], "port": None}]

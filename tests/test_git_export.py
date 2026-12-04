"""「git으로 내보내기」 (core/git_export.py): a finished result becomes a branch on the project's HEAD that holds only the
AIs' files, without touching HEAD, the index or the working copy; publishing it is a separate push (+ draft PR)."""
import http.client
import json
import subprocess
import sys
from pathlib import Path

import pytest

from core import git_export
from core.bootstrap import snapshot
from tests.test_v312_delivery import RUNS, cleanup_runs, fake_run, project  # noqa: F401
from tests.test_v301_companion_http import http_server, request  # noqa: F401


def out(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8").stdout.strip()


def state(proj):
    """Everything an export must leave as it was."""
    return (out(proj, "rev-parse", "HEAD"), out(proj, "symbolic-ref", "HEAD"), out(proj, "status", "--porcelain"),
            out(proj, "ls-files", "-s"), sorted(p.name for p in Path(proj).iterdir()))


def finished(tmp_path, rid, cleanup_runs):
    proj = project(tmp_path)                       # a.py, b.py committed; u.txt untracked
    (proj / "a.py").write_text("a = 1  # mine, not committed\n", encoding="utf-8")
    base = snapshot(str(proj))
    cleanup_runs.append(rid)
    wt = fake_run(proj, rid, base)
    (wt / "a.py").write_text("a = 2  # AI on top of my edit\n", encoding="utf-8")
    (wt / "new.py").write_text("new = 1\n", encoding="utf-8")
    (wt / "b.py").write_text("b = 2\n", encoding="utf-8")
    return proj, wt


def test_the_branch_holds_head_plus_the_ais_files_and_nothing_of_the_project_changes(tmp_path, cleanup_runs):
    proj, wt = finished(tmp_path, "RUN-TEST-GX1", cleanup_runs)
    before = state(proj)
    plan = git_export.preview("RUN-TEST-GX1")
    assert plan["ok"], plan["blocks"]
    assert plan["branch"] == "tribunal/run-test-gx1" and plan["base"]["branch"] in ("master", "main")
    assert sorted(f["path"] for f in plan["files"]) == ["a.py", "b.py", "new.py"]
    assert plan["carries_user_edits"] == ["a.py"]                   # the AI's a.py was made on my uncommitted edit
    assert plan["user_edits_not_included"] == ["u.txt"]             # my untracked file stays out of the branch
    done = git_export.export_branch("RUN-TEST-GX1", plan["branch"], "Add the thing\n\nBody line")
    assert done["status"] == "exported", done
    assert state(proj) == before                                    # HEAD, branch, index, files: as they were
    head = before[0]
    assert out(proj, "rev-parse", "tribunal/run-test-gx1^") == head
    names = out(proj, "diff", "--name-only", head, "tribunal/run-test-gx1").splitlines()
    assert sorted(names) == ["a.py", "b.py", "new.py"]
    assert out(proj, "show", "tribunal/run-test-gx1:new.py") == "new = 1"
    msg = out(proj, "log", "-1", "--format=%B", "tribunal/run-test-gx1")
    assert msg.startswith("Add the thing\n\nBody line") and "Made with Tribunal AI (RUN-TEST-GX1)" in msg
    assert out(proj, "log", "-1", "--format=%an <%ae>", "tribunal/run-test-gx1") == "t <t@t>"
    assert "u.txt" not in out(proj, "ls-tree", "-r", "--name-only", "tribunal/run-test-gx1").splitlines()
    rec = json.loads((RUNS / "RUN-TEST-GX1" / "git_export.json").read_text(encoding="utf-8"))
    assert rec["branch"] == "tribunal/run-test-gx1" and rec["base_commit"] == head
    view = git_export.card_view("RUN-TEST-GX1")
    assert view == {"branch": "tribunal/run-test-gx1", "mode": "branch", "commit": view["commit"], "files": 3, "pushed": False,
                    "remote": None, "pr_url": None, "compare_url": None} and len(view["commit"]) == 7
    # the result is still waiting: exporting is not applying
    from core.result_manager import ResultManager
    assert ResultManager().result_state("RUN-TEST-GX1").get("state") != "APPLIED"
    assert git_export.preview("RUN-TEST-GX1")["branch"] == "tribunal/run-test-gx1-2"


def test_a_file_the_person_committed_since_the_work_started_is_left_out_not_overwritten(tmp_path, cleanup_runs):
    proj, wt = finished(tmp_path, "RUN-TEST-GX2", cleanup_runs)
    (proj / "b.py").write_text("b = 99  # committed after the work started\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "mine"], cwd=proj, check=True, capture_output=True)
    plan = git_export.preview("RUN-TEST-GX2")
    assert plan["ok"] and plan["conflicts"] == ["b.py"] and "b.py" not in [f["path"] for f in plan["files"]]
    done = git_export.export_branch("RUN-TEST-GX2", "tribunal/x", "msg")
    assert done["status"] == "exported" and done["skipped_conflicts"] == ["b.py"]
    assert out(proj, "show", "tribunal/x:b.py") == "b = 99  # committed after the work started"
    assert out(proj, "rev-parse", "tribunal/x^") == out(proj, "rev-parse", "HEAD")


@pytest.mark.parametrize("name,why", [("", "empty"), ("RUN-TEST-GX3", "not allowed"), ("-x", "not allowed"),
                                      ("bad..name", "valid"), ("main", "exists")])
def test_branch_names_that_are_refused(tmp_path, cleanup_runs, name, why):
    proj, _ = finished(tmp_path, "RUN-TEST-GX3", cleanup_runs)
    if name == "main":
        subprocess.run(["git", "branch", "-f", "main"], cwd=proj, capture_output=True)
    before = out(proj, "for-each-ref", "refs/heads")
    done = git_export.export_branch("RUN-TEST-GX3", name, "msg")
    assert done["status"] == "blocked" and why in done["blocks"][0]
    assert out(proj, "for-each-ref", "refs/heads") == before


def test_without_a_git_name_nothing_is_made(tmp_path, cleanup_runs, monkeypatch):
    proj, _ = finished(tmp_path, "RUN-TEST-GX4", cleanup_runs)
    subprocess.run(["git", "config", "--unset", "user.name"], cwd=proj, check=True)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(proj / "no-such-config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    plan = git_export.preview("RUN-TEST-GX4")
    assert not plan["ok"] and "user.name" in plan["blocks"][0] and plan["branch"]
    assert git_export.export_branch("RUN-TEST-GX4", "tribunal/y", "msg")["status"] == "blocked"
    assert "tribunal/y" not in out(proj, "branch")


def test_push_goes_to_the_remote_and_opens_a_draft_pull_request(tmp_path, cleanup_runs, monkeypatch):
    proj, _ = finished(tmp_path, "RUN-TEST-GX5", cleanup_runs)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=proj, check=True)
    branch = out(proj, "symbolic-ref", "--short", "HEAD")
    subprocess.run(["git", "push", "-q", "-u", "origin", branch], cwd=proj, check=True, capture_output=True)
    assert git_export.push("RUN-TEST-GX5")["status"] == "refused"                  # nothing exported yet
    assert git_export.export_branch("RUN-TEST-GX5", "tribunal/z", "Title here\n\nWhy")["status"] == "exported"
    seen = tmp_path / "gh-args.json"
    fake = tmp_path / "fake_gh.py"
    fake.write_text("import json, sys\n"
                    f"json.dump({{'args': sys.argv[1:], 'body': sys.stdin.read()}}, open({str(seen)!r}, 'w'))\n"
                    "print('https://github.com/o/r/pull/7')\n", encoding="utf-8")
    monkeypatch.setattr(git_export, "_gh_command", lambda: [sys.executable, str(fake)])
    monkeypatch.setattr(git_export, "github_slug", lambda url: "o/r")
    done = git_export.push("RUN-TEST-GX5")
    assert done["status"] == "pushed" and done["pr_url"] == "https://github.com/o/r/pull/7", done
    assert done["compare_url"] == f"https://github.com/o/r/compare/{branch}...tribunal/z?expand=1"
    assert out(str(bare), "rev-parse", "refs/heads/tribunal/z") == out(proj, "rev-parse", "tribunal/z")
    call = json.loads(seen.read_text(encoding="utf-8"))
    assert call["args"][:3] == ["pr", "create", "--draft"] and "--head=tribunal/z" in call["args"]
    assert f"--base={branch}" in call["args"] and call["args"][call["args"].index("--title") + 1] == "Title here"
    assert call["body"].startswith("Why") and "`new.py`" in call["body"]
    view = git_export.card_view("RUN-TEST-GX5")
    assert view["pushed"] and view["pr_url"] == "https://github.com/o/r/pull/7" and view["remote"] == "origin"


def test_push_without_gh_still_pushes_and_gives_the_compare_address(tmp_path, cleanup_runs, monkeypatch):
    proj, _ = finished(tmp_path, "RUN-TEST-GX6", cleanup_runs)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=proj, check=True)
    git_export.export_branch("RUN-TEST-GX6", "tribunal/w", "msg")
    monkeypatch.setattr(git_export, "_gh_command", lambda: None)
    monkeypatch.setattr(git_export, "github_slug", lambda url: "o/r")
    done = git_export.push("RUN-TEST-GX6")
    assert done["status"] == "pushed" and done["pr_error"] == "gh is not installed"
    assert done["compare_url"] == "https://github.com/o/r/compare/tribunal/w?expand=1"     # no upstream: GitHub picks the base


def test_a_failed_push_is_reported_and_not_recorded_as_pushed(tmp_path, cleanup_runs):
    proj, _ = finished(tmp_path, "RUN-TEST-GX7", cleanup_runs)
    subprocess.run(["git", "remote", "add", "origin", str(tmp_path / "missing.git")], cwd=proj, check=True)
    git_export.export_branch("RUN-TEST-GX7", "tribunal/v", "msg")
    done = git_export.push("RUN-TEST-GX7")
    assert done["status"] == "failed" and done["stage"] == "push"
    assert git_export.card_view("RUN-TEST-GX7")["pushed"] is False


@pytest.mark.parametrize("url,slug", [("git@github.com:o/r.git", "o/r"), ("https://github.com/o/r", "o/r"),
                                      ("https://x@github.com/o/r.git", "o/r"), ("ssh://git@github.com/o/r.git", "o/r"),
                                      ("https://gitlab.com/o/r.git", None), ("/srv/repos/r.git", None), ("C:\\repos\\r.git", None)])
def test_github_slug(url, slug):
    assert git_export.github_slug(url) == slug


def slow_request(server, path, body, headers):
    """The plan and the export run some twenty git commands: slower than the shared 3-second helper allows on a
    Windows runner, where every process start is expensive."""
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=60)
    conn.request("POST", path, body=body, headers=headers)
    response = conn.getresponse(); data = response.read(); code = response.status
    conn.close(); return code, data


def test_the_console_endpoints_need_the_local_token(http_server, tmp_path, cleanup_runs):
    finished(tmp_path, "RUN-TEST-GX8", cleanup_runs)
    body = json.dumps({"run_id": "RUN-TEST-GX8"})
    assert request(http_server, path="/ops/export-plan", body=body, headers={"Content-Type": "application/json"})[0] == 403
    ok = {"X-Tribunal-Token": "test-token", "Content-Type": "application/json"}
    code, data = slow_request(http_server, "/ops/export-plan", body, ok)
    assert code == 200 and json.loads(data)["ok"]
    code, data = slow_request(http_server, "/ops/export", json.dumps({"run_id": "RUN-TEST-GX8", "branch": "RUN-x", "message": "m"}), ok)
    assert code == 409 and json.loads(data)["status"] == "blocked"
    code, data = slow_request(http_server, "/ops/export", json.dumps({"run_id": "RUN-TEST-GX8", "branch": "tribunal/ok", "message": "m"}), ok)
    assert code == 200 and json.loads(data)["status"] == "exported"
    assert request(http_server, path="/ops/export", body=json.dumps({"run_id": "../x"}), headers=ok)[0] == 400


def test_the_commit_is_the_one_the_window_showed(tmp_path, cleanup_runs):
    """critic 2026-12-03: export_branch planned again from scratch, so a moved HEAD or a new edit between opening the
    window and pressing 내보내기 committed something nobody had seen. The window's fingerprint must still match."""
    proj, wt = finished(tmp_path, "RUN-TEST-GX9", cleanup_runs)
    seen = git_export.preview("RUN-TEST-GX9")["fingerprint"]
    (wt / "late.py").write_text("late = 1\n", encoding="utf-8")                # the result changed after it was shown
    done = git_export.export_branch("RUN-TEST-GX9", "tribunal/seen", "msg", expected=seen)
    assert done["status"] == "blocked" and "changed since" in done["blocks"][0]
    assert "tribunal/seen" not in out(proj, "branch")
    again = git_export.preview("RUN-TEST-GX9")["fingerprint"]
    assert git_export.export_branch("RUN-TEST-GX9", "tribunal/seen", "msg", expected=again)["status"] == "exported"


def test_a_push_names_the_local_commits_it_would_publish_and_pushes_only_the_exported_commit(tmp_path, cleanup_runs):
    """critic 2026-12-03: the export's parent is HEAD, so a push also publishes the person's local commits that the
    remote does not have. Both the window and the push confirm say how many; a branch moved since is not pushed."""
    proj, _ = finished(tmp_path, "RUN-TEST-GX10", cleanup_runs)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=proj, check=True)
    branch = out(proj, "symbolic-ref", "--short", "HEAD")
    subprocess.run(["git", "push", "-q", "-u", "origin", branch], cwd=proj, check=True, capture_output=True)
    (proj / "c.py").write_text("c = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "c.py"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-qm", "local only"], cwd=proj, check=True, capture_output=True)
    plan = git_export.preview("RUN-TEST-GX10")
    assert plan["remote"]["unpublished"] == 1 and plan["remote"]["unpublished_log"][0].endswith("local only")
    git_export.export_branch("RUN-TEST-GX10", "tribunal/u", "msg", expected=plan["fingerprint"])
    ask = git_export.push_plan("RUN-TEST-GX10")
    assert ask["ok"] and ask["remote"] == "origin" and ask["unpublished"] == 1 and ask["file_count"] == 3
    assert git_export.push("RUN-TEST-GX10", pull_request=False, expected_remote="upstream")["status"] == "refused"
    subprocess.run(["git", "branch", "-f", "tribunal/u", "HEAD"], cwd=proj, check=True)          # moved after the export
    assert git_export.push_plan("RUN-TEST-GX10")["ok"] is False
    assert git_export.push("RUN-TEST-GX10", pull_request=False)["status"] == "refused"
    assert subprocess.run(["git", "rev-parse", "-q", "--verify", "refs/heads/tribunal/u"], cwd=bare, capture_output=True).returncode != 0


def test_files_committed_after_the_work_started_are_not_called_uncommitted_edits(tmp_path, cleanup_runs):
    """critic 2026-12-03: the 'not in this branch' warning compared the snapshot with the current HEAD, so a file the
    person committed after the work started was listed as an uncommitted edit the result was built on."""
    proj, _ = finished(tmp_path, "RUN-TEST-GX11", cleanup_runs)
    (proj / "later.py").write_text("later = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "later.py"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-qm", "after the start"], cwd=proj, check=True, capture_output=True)
    plan = git_export.preview("RUN-TEST-GX11")
    assert plan["user_edits_not_included"] == ["u.txt"] and plan["user_edits_not_included_count"] == 1


@pytest.mark.skipif(sys.platform == "win32", reason="no executable bit to read on Windows")
def test_file_modes_follow_the_executable_bit_unless_git_ignores_it(tmp_path, cleanup_runs):
    proj, wt = finished(tmp_path, "RUN-TEST-GX12", cleanup_runs)
    (wt / "run.sh").write_text("echo hi\n", encoding="utf-8")
    (wt / "run.sh").chmod(0o755)
    (wt / "new.py").chmod(0o755)
    def modes(branch):
        return {line.split("\t")[1]: line.split()[0] for line in out(proj, "ls-tree", "-r", branch).splitlines()}
    git_export.export_branch("RUN-TEST-GX12", "tribunal/x-bit", "msg")
    assert modes("tribunal/x-bit")["run.sh"] == "100755" and modes("tribunal/x-bit")["a.py"] == "100644"
    subprocess.run(["git", "config", "core.fileMode", "false"], cwd=wt, check=True)        # e.g. a shared or exFAT drive
    git_export.export_branch("RUN-TEST-GX12", "tribunal/m", "msg")
    assert modes("tribunal/m")["new.py"] == "100644" and modes("tribunal/m")["run.sh"] == "100644"


def test_the_commit_message_keeps_plain_line_ends(tmp_path, cleanup_runs, monkeypatch):
    """Found on Windows (2026-12-04): the message went to git through a text-mode pipe, which writes "\\r\\n" there,
    and the exported commit carried a carriage return on every line. The message is sent as bytes now; a message
    pasted with Windows line ends is stored with plain ones too."""
    proj, _ = finished(tmp_path, "RUN-TEST-GX13", cleanup_runs)
    git_export.export_branch("RUN-TEST-GX13", "tribunal/lf", "Title\r\n\r\nBody line")
    raw = subprocess.run(["git", "cat-file", "commit", "tribunal/lf"], cwd=proj, check=True, capture_output=True).stdout
    assert b"\r" not in raw and raw.endswith(b"Title\n\nBody line\n\nMade with Tribunal AI (RUN-TEST-GX13)\n")
    seen = tmp_path / "gh-body.bin"
    fake = tmp_path / "fake_gh_body.py"
    fake.write_text("import sys\n"
                    f"open({str(seen)!r}, 'wb').write(sys.stdin.buffer.read())\n"
                    "print('https://github.com/o/r/pull/9')\n", encoding="utf-8")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=proj, check=True)
    monkeypatch.setattr(git_export, "_gh_command", lambda: [sys.executable, str(fake)])
    monkeypatch.setattr(git_export, "github_slug", lambda url: "o/r")
    assert git_export.push("RUN-TEST-GX13")["pr_url"] == "https://github.com/o/r/pull/9"
    body = seen.read_bytes()
    assert b"\r" not in body and body.startswith(b"Body line")


# ---------------------------------------------------------------- 「git으로 커밋」: a result already applied (2026-12-04)
def applied(tmp_path, rid, cleanup_runs):
    from core.result_manager import ResultManager
    proj, wt = finished(tmp_path, rid, cleanup_runs)
    done = ResultManager(config={"verification": {"test_command": None}}).apply_tree(rid, request_id=rid + "-apply")
    assert done["status"] == "applied", done
    return proj


def test_an_applied_result_is_committed_to_the_current_branch_and_only_its_files_change(tmp_path, cleanup_runs):
    proj = applied(tmp_path, "RUN-TEST-GXA1", cleanup_runs)
    (proj / "mine.txt").write_text("staged by me\n", encoding="utf-8")
    subprocess.run(["git", "add", "mine.txt"], cwd=proj, check=True)         # the person's own staging stays as it is
    head, branch = out(proj, "rev-parse", "HEAD"), out(proj, "symbolic-ref", "--short", "HEAD")
    plan = git_export.preview("RUN-TEST-GXA1")
    assert plan["ok"] and plan["mode"] == "current_branch" and plan["branch"] == branch
    assert sorted(f["path"] for f in plan["files"]) == ["a.py", "b.py", "new.py"]
    assert plan["carries_user_edits"] == ["a.py"]
    done = git_export.export_branch("RUN-TEST-GXA1", "ignored", "Apply it", expected=plan["fingerprint"])
    assert done["status"] == "committed" and done["index_fix"] is None, done
    assert out(proj, "symbolic-ref", "--short", "HEAD") == branch and out(proj, "rev-parse", "HEAD^") == head
    assert sorted(out(proj, "diff", "--name-only", head, "HEAD").splitlines()) == ["a.py", "b.py", "new.py"]
    status = out(proj, "status", "--porcelain").splitlines()
    assert status == ["A  mine.txt", "?? u.txt"], status                        # committed files clean, mine still staged
    assert (proj / "a.py").read_text(encoding="utf-8") == "a = 2  # AI on top of my edit\n"
    view = git_export.card_view("RUN-TEST-GXA1")
    assert view["mode"] == "current_branch" and view["branch"] == branch and view["files"] == 3
    again = git_export.preview("RUN-TEST-GXA1")
    assert not again["ok"] and "already has every file" in again["blocks"][0]


def test_applied_files_changed_or_staged_differently_since_are_left_out(tmp_path, cleanup_runs):
    proj = applied(tmp_path, "RUN-TEST-GXA2", cleanup_runs)
    (proj / "b.py").write_text("b = 3  # I changed it after the apply\n", encoding="utf-8")
    (proj / "new.py").write_text("new = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "new.py"], cwd=proj, check=True)
    (proj / "new.py").write_text("new = 1\n", encoding="utf-8")              # back to the AI's text, but staged otherwise
    plan = git_export.preview("RUN-TEST-GXA2")
    assert plan["changed_since_applied"] == ["b.py"] and plan["staged_differently"] == ["new.py"]
    assert [f["path"] for f in plan["files"]] == ["a.py"]
    assert git_export.export_branch("RUN-TEST-GXA2", "", "m", expected=plan["fingerprint"])["status"] == "committed"
    assert out(proj, "show", "HEAD:b.py") == "b = 1" and out(proj, "show", ":new.py") == "new = 2"


def test_a_branch_that_moved_after_the_window_opened_is_not_committed_to(tmp_path, cleanup_runs):
    proj = applied(tmp_path, "RUN-TEST-GXA3", cleanup_runs)
    seen = git_export.preview("RUN-TEST-GXA3")["fingerprint"]
    (proj / "other.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "other.txt"], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-qm", "meanwhile"], cwd=proj, check=True, capture_output=True)
    head = out(proj, "rev-parse", "HEAD")
    done = git_export.export_branch("RUN-TEST-GXA3", "", "m", expected=seen)
    assert done["status"] == "blocked" and out(proj, "rev-parse", "HEAD") == head


def test_the_applied_commit_is_pushed_to_the_branchs_upstream_without_force(tmp_path, cleanup_runs):
    proj = applied(tmp_path, "RUN-TEST-GXA4", cleanup_runs)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=proj, check=True)
    branch = out(proj, "symbolic-ref", "--short", "HEAD")
    subprocess.run(["git", "push", "-q", "-u", "origin", branch], cwd=proj, check=True, capture_output=True)
    plan = git_export.preview("RUN-TEST-GXA4")
    assert plan["remote"]["name"] == "origin" and plan["remote"]["target"] == branch and plan["remote"]["unpublished"] == 0
    git_export.export_branch("RUN-TEST-GXA4", "", "m", expected=plan["fingerprint"])
    ask = git_export.push_plan("RUN-TEST-GXA4")
    assert ask["ok"] and ask["mode"] == "current_branch" and ask["target"] == branch and ask["unpublished"] == 0
    done = git_export.push("RUN-TEST-GXA4", expected_remote="origin")
    assert done["status"] == "pushed" and "pr_url" not in done
    assert out(str(bare), "rev-parse", f"refs/heads/{branch}") == out(proj, "rev-parse", "HEAD")
    # the remote moved on: a non-fast-forward push is refused by git, never forced
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=o", "-c", "user.email=o@o", "commit", "-q", "--allow-empty", "-m", "theirs"], cwd=other, check=True)
    subprocess.run(["git", "push", "-q"], cwd=other, check=True, capture_output=True)
    subprocess.run(["git", "reset", "-q", "--soft", "HEAD^"], cwd=proj, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "redo"], cwd=proj, check=True)
    assert git_export.push("RUN-TEST-GXA4")["status"] == "refused"            # the branch no longer holds that commit


def test_a_staged_deletion_of_an_applied_file_is_kept_and_an_earlier_export_record_survives(tmp_path, cleanup_runs):
    """critic 2026-12-04: a file the person removed from the index (git rm --cached) read as "not staged", was
    committed and tracked again; and committing an applied result overwrote the record of an earlier branch export."""
    proj = applied(tmp_path, "RUN-TEST-GXA5", cleanup_runs)
    rec = RUNS / "RUN-TEST-GXA5" / "git_export.json"
    rec.write_text(json.dumps({"mode": "branch", "branch": "tribunal/old", "commit": "x" * 40, "files": ["a.py"]}), encoding="utf-8")
    subprocess.run(["git", "rm", "-q", "--cached", "b.py"], cwd=proj, check=True)
    plan = git_export.preview("RUN-TEST-GXA5")
    assert "b.py" in plan["staged_differently"] and "b.py" not in [f["path"] for f in plan["files"]]
    assert git_export.export_branch("RUN-TEST-GXA5", "", "m", expected=plan["fingerprint"])["status"] == "committed"
    assert "D  b.py" in out(proj, "status", "--porcelain").splitlines()          # still staged for deletion
    saved = json.loads(rec.read_text(encoding="utf-8"))
    assert saved["mode"] == "current_branch" and saved["previous"]["branch"] == "tribunal/old"

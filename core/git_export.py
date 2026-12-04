"""Hand a finished result to git: a new branch in the project, and on request a push and a draft pull request.

A result's worktree sits on a PRIVATE snapshot commit (core/bootstrap.snapshot): the project's working copy at the
time, the person's uncommitted edits and some untracked files included. That commit and the run's RUN-* branch must
never leave the machine. The export therefore builds a commit of its own:

  parent  = the project's HEAD now (the branch the person is on)
  content = HEAD's tree + the files applying the result would write (ResultManager.tree_manifest), nothing else

It is written through a temporary index (GIT_INDEX_FILE), so the project's HEAD, index and files are not touched, and
the branch is created only if no branch of that name exists. Files the person changed since the work started
(conflicts) and the AIs' deletions are left out, as applying leaves them out. The commit is made in the person's git
name (user.name / user.email of the project); `commit-tree` does not run the project's commit hooks.

Pushing is a separate, explicit step: it publishes the branch. A draft pull request is opened with the GitHub CLI when
the remote is on github.com and `gh` is installed; otherwise the branch is only pushed and a compare address is given.
Nothing here signs in to anything: when `gh` is not signed in, the push stands and the error is reported.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

EXPORT_FILE = "git_export.json"
BRANCH_PREFIX = "tribunal/"
TRAILER = "Made with Tribunal AI"
MESSAGE_MAX = 5000
LIST_MAX = 50                                   # paths kept per list in a preview or a record
FILES_MAX = 500                                 # files named in the export window (all of them, short of a huge result)


def _env(extra: Optional[dict] = None) -> dict:
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        env.pop(key, None)                      # a stray one would point every command at another repository
    env["GIT_TERMINAL_PROMPT"] = "0"            # never wait for a password nobody can type
    env.update(extra or {})
    return env


def _run(cmd: List[str], cwd: str, env: dict, input: Optional[str], timeout: float) -> subprocess.CompletedProcess:
    """A command with its input sent as UTF-8 bytes, exactly as written. In text mode Python turns every "\n" of the
    input into "\r\n" on Windows, and git stores a commit message as it is given: the first commits exported from
    Windows (2026-12-04) carried a carriage return on every line. Output is read back as text with "\n" line ends."""
    p = subprocess.run(cmd, cwd=str(cwd), env=env, input=(input or "").encode("utf-8"), capture_output=True, timeout=timeout)
    text = lambda b: (b or b"").decode("utf-8", errors="replace").replace("\r\n", "\n")
    return subprocess.CompletedProcess(p.args, p.returncode, text(p.stdout), text(p.stderr))


def _git(args: List[str], cwd: str, env: Optional[dict] = None, input: Optional[str] = None,
         timeout: float = 60) -> Tuple[int, str, str]:
    try:
        p = _run(["git", "-c", "core.quotepath=false", *args], cwd, env or _env(), input, timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "git " + (args[0] if args else "") + " timed out"
    except OSError as exc:
        return 127, "", str(exc)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def _tree_blobs(root: str, ref: str) -> Dict[str, Tuple[str, str]]:
    """path -> (mode, blob id) of every file in a commit."""
    rc, out, _ = _git(["ls-tree", "-r", "-z", ref], root)
    blobs: Dict[str, Tuple[str, str]] = {}
    if rc != 0:
        return blobs
    for rec in out.split("\0"):
        if "\t" in rec:
            meta, rel = rec.split("\t", 1)
            parts = meta.split()
            if len(parts) == 3 and parts[1] == "blob":
                blobs[rel.replace("\\", "/")] = (parts[0], parts[2])
    return blobs


def github_slug(url: str) -> Optional[str]:
    """owner/name of a github.com remote address, or None."""
    url = (url or "").strip()
    m = re.match(r"^(?:git@github\.com:|ssh://git@github\.com/|https://(?:[^@/]+@)?github\.com/|git://github\.com/)"
                 r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _remote(proj: str, branch: Optional[str]) -> Dict[str, Any]:
    """Where a push would go: the remote of the current branch's upstream, else `origin`, else the only remote."""
    name, base = None, None
    if branch:
        rc, out, _ = _git(["config", "--get", f"branch.{branch}.remote"], proj)
        if rc == 0 and out and out != ".":
            name = out
            rc, merge, _ = _git(["config", "--get", f"branch.{branch}.merge"], proj)
            if rc == 0 and merge.startswith("refs/heads/"):
                base = merge[len("refs/heads/"):]
    rc, out, _ = _git(["remote"], proj)
    remotes = out.split() if rc == 0 else []
    if not name:
        name = "origin" if "origin" in remotes else (remotes[0] if len(remotes) == 1 else None)
    if not name or name not in remotes:
        return {"name": None, "url": None, "github": None, "base": None}
    rc, url, _ = _git(["remote", "get-url", "--push", name], proj)
    url = url if rc == 0 else ""
    return {"name": name, "url": url, "github": github_slug(url), "base": base}


def _gh_command() -> Optional[List[str]]:
    """The GitHub CLI as a command prefix, or None when it is not installed."""
    found = shutil.which("gh")
    return [found] if found else None


def _identity(proj: str) -> Optional[Dict[str, str]]:
    rc1, name, _ = _git(["config", "--get", "user.name"], proj)
    rc2, email, _ = _git(["config", "--get", "user.email"], proj)
    if rc1 or rc2 or not name.strip() or not email.strip():
        return None
    return {"name": name.strip(), "email": email.strip()}


def _goal(rm, run_id: str) -> str:
    try:
        from core.mission import MissionStore
        mid = rm._task_of(run_id)
        if mid:
            goal = ((MissionStore().load(mid) or {}).get("goal") or "").strip()
            if goal:
                return goal
    except Exception:
        pass
    return str(((rm.sm.get_run(run_id) or {}).get("goal") or "")).strip()


def default_message(goal: str, run_id: str) -> str:
    first = " ".join((goal or "").split()) or f"Tribunal AI result {run_id}"
    return first if len(first) <= 72 else first[:71].rstrip() + "…"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40].strip("-")


def _branch_exists(proj: str, name: str) -> bool:
    return _git(["show-ref", "--verify", "--quiet", f"refs/heads/{name}"], proj)[0] == 0


def suggest_branch(proj: str, rm, run_id: str) -> str:
    stem = BRANCH_PREFIX + (_slug(rm._task_of(run_id) or "") or _slug(run_id) or "result")
    name, n = stem, 2
    while _branch_exists(proj, name) and n < 100:
        name, n = f"{stem}-{n}", n + 1
    return name


def check_branch(proj: str, name: str) -> Optional[str]:
    """Why this branch name cannot be used, or None."""
    name = (name or "").strip()
    if not name:
        return "branch name is empty"
    if name.startswith("-") or name.upper().startswith("RUN-") or name in ("HEAD",) or len(name) > 200:
        return "branch name is not allowed"            # RUN-* branches are removed after every apply and discard
    if _git(["check-ref-format", "--branch", name], proj)[0] != 0:
        return "not a valid branch name"
    if _branch_exists(proj, name):
        return "a branch of that name already exists"
    return None


def load_record(run_id: str) -> Optional[Dict[str, Any]]:
    from core.result_manager import ResultManager
    p = ResultManager.run_dir(run_id) / EXPORT_FILE
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
    except (OSError, ValueError):
        return None


def _save_record(run_id: str, record: Dict[str, Any]) -> None:
    from core.result_manager import ResultManager
    d = ResultManager.run_dir(run_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / EXPORT_FILE).write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


def card_view(run_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """What a result card says about an export: the branch, and whether and where it was published."""
    rec = load_record(run_id) if run_id else None
    if not rec:
        return None
    pushed = rec.get("pushed") or {}
    return {"branch": rec.get("branch"), "files": rec.get("file_count", len(rec.get("files") or [])), "pushed": bool(pushed.get("at")),
            "remote": pushed.get("remote"), "pr_url": pushed.get("pr_url"), "compare_url": pushed.get("compare_url")}


def _plan(rm, run_id: str) -> Dict[str, Any]:
    """Everything an export of this result would do, and what stops it. Reads only."""
    run = rm.sm.get_run(run_id) if run_id else None
    if not run:
        return {"ok": False, "blocks": ["run not found"]}
    if not (rm.run_dir(run_id) / "source_snapshot.json").exists():
        return {"ok": False, "blocks": ["this result was not made from a project snapshot and cannot be exported"]}
    pre = rm.tree_preconditions(run_id, on_conflict="skip")
    blocks = list(pre.get("blocks") or [])
    proj, wt = pre.get("project_path") or run.get("project_path") or "", pre.get("worktree_path") or ""
    plan: Dict[str, Any] = {"ok": False, "blocks": blocks, "run_id": run_id, "project_path": proj, "worktree_path": wt,
                            "manifest": pre.get("manifest") or [],
                            "conflicts": [c.get("path") for c in pre.get("conflicts") or []],
                            "deleted_not_included": list(pre.get("deleted") or []),
                            "origin_ref": pre.get("base_commit")}
    if blocks:
        return plan
    rc, head, _ = _git(["rev-parse", "--verify", "-q", "HEAD^{commit}"], proj)
    if rc != 0 or not head:
        plan["blocks"] = ["the project has no commit yet"]
        return plan
    rc, branch, _ = _git(["symbolic-ref", "--short", "-q", "HEAD"], proj)
    plan.update(head=head, base_branch=branch if rc == 0 and branch else None)
    origin, head_tree = plan["origin_ref"], _tree_blobs(proj, head)
    origin_tree = _tree_blobs(proj, origin) if origin else {}
    started = _tree_blobs(proj, origin + "^") if origin else {}      # the commit the snapshot was taken on
    blob = lambda tree, p: (tree.get(p) or ("", ""))[1]
    files = [m["path"] for m in plan["manifest"]]
    # the AIs' version of these files was made on top of edits that are not in HEAD: the commit carries those too
    plan["carries_user_edits"] = [p for p in files if p in origin_tree and origin_tree[p][1] != blob(head_tree, p)]
    # uncommitted edits the work was built on (in the snapshot, not in the commit it was taken on) that are still not
    # committed and that the branch will not have: the result may need them to run
    chosen = set(files)
    left = [p for p, (_, b) in origin_tree.items() if p not in chosen and b != blob(started, p) and b != blob(head_tree, p)]
    plan["user_edits_not_included"] = sorted(left)
    plan["origin_modes"] = {p: origin_tree[p][0] for p in files if p in origin_tree}
    # what the window shows, so the commit made later is the one that was seen (core: export_branch's `expected`)
    plan["fingerprint"] = hashlib.sha256(json.dumps([head, sorted((m["path"], m["sha256"]) for m in plan["manifest"]),
                                                     sorted(plan["conflicts"])]).encode()).hexdigest()[:24]
    plan["identity"] = _identity(proj)
    if not plan["identity"]:
        plan["blocks"] = ["git user.name and user.email are not set for this project"]
        return plan
    plan["ok"] = True
    return plan


def preview(run_id: str, rm=None) -> Dict[str, Any]:
    """For the export window: what would be committed, on top of what, under which name, and where a push would go."""
    from core.result_manager import ResultManager
    rm = rm or ResultManager()
    plan = _plan(rm, run_id)
    proj = plan.get("project_path") or ""
    out = {"ok": plan["ok"], "blocks": plan["blocks"], "run_id": run_id, "existing": load_record(run_id),
           "files": [{"path": m["path"], "type": m["type"]} for m in plan.get("manifest") or []][:FILES_MAX],
           "file_count": len(plan.get("manifest") or []), "identity": plan.get("identity"),
           "project": Path(proj).name if proj else None, "fingerprint": plan.get("fingerprint")}
    for key in ("conflicts", "deleted_not_included", "carries_user_edits", "user_edits_not_included"):
        found = plan.get(key) or []
        out[key], out[key + "_count"] = found[:LIST_MAX], len(found)
    if plan.get("head"):
        out.update(base={"branch": plan.get("base_branch"), "commit": plan["head"][:12]},
                   branch=suggest_branch(proj, rm, run_id), message=default_message(_goal(rm, run_id), run_id))
        remote = _remote(proj, plan.get("base_branch"))
        out["remote"] = {"name": remote["name"], "github": remote["github"],
                         **(_unpublished(proj, plan["head"], remote["name"]) if remote["name"] else {})}
        out["gh"] = bool(_gh_command())
    return out


def _unpublished(proj: str, ref: str, remote: str) -> Dict[str, Any]:
    """Commits reachable from `ref` that the remote is not known to have: a push of a branch on top of `ref` publishes
    them too (the person's local commits on the branch they are on). Judged from the remote-tracking refs, so a remote
    never fetched counts the whole history."""
    rc, out, _ = _git(["rev-list", "--count", ref, "--not", f"--remotes={remote}"], proj)
    count = int(out) if rc == 0 and out.isdigit() else 0
    rc, log, _ = _git(["log", "--format=%h %s", "-5", ref, "--not", f"--remotes={remote}"], proj)
    return {"unpublished": count, "unpublished_log": log.splitlines()[:5] if rc == 0 else []}


def push_plan(run_id: str, rm=None) -> Dict[str, Any]:
    """What a push of the exported branch would do: the remote, and how many commits besides the export become
    public. For the confirm before 「올리고 PR 만들기」. Reads only."""
    from core.result_manager import ResultManager
    rm = rm or ResultManager()
    rec = load_record(run_id)
    if not rec or not rec.get("branch"):
        return {"ok": False, "blocks": ["this result has not been exported to a branch"]}
    proj = (rm.sm.get_run(run_id) or {}).get("project_path") or ""
    if not proj or not Path(proj).exists():
        return {"ok": False, "blocks": ["project missing"]}
    remote = _remote(proj, rec.get("base_branch"))
    if not remote["name"]:
        return {"ok": False, "blocks": ["the project has no remote to push to"]}
    if _git(["rev-parse", "-q", "--verify", f"refs/heads/{rec['branch']}"], proj)[1] != rec.get("commit"):
        return {"ok": False, "blocks": ["the branch was changed after the export"]}
    extra = _unpublished(proj, rec["commit"] + "^", remote["name"])
    return {"ok": True, "blocks": [], "branch": rec["branch"], "remote": remote["name"], "github": remote["github"],
            "gh": bool(_gh_command()), "file_count": rec.get("file_count", len(rec.get("files") or [])), **extra}


def _mode(src: Path, origin_mode: Optional[str], exec_bit: bool = True) -> str:
    if os.name == "nt" or not exec_bit:         # no trustworthy executable bit (Windows, core.fileMode=false): keep what it had
        return origin_mode if origin_mode in ("100644", "100755") else "100644"
    try:
        return "100755" if src.stat().st_mode & 0o111 else "100644"
    except OSError:
        return "100644"


def export_branch(run_id: str, branch: str, message: str, by: str = "HUMAN", rm=None,
                  expected: Optional[str] = None) -> Dict[str, Any]:
    """Make the branch. Returns {status: exported|blocked|failed, ...}. Never touches HEAD, the index or files.
    `expected`: the preview's fingerprint; when the base commit or the files changed since, nothing is made."""
    from core.result_manager import ResultManager
    rm = rm or ResultManager()
    plan = _plan(rm, run_id)
    if not plan["ok"]:
        return {"status": "blocked", "blocks": plan["blocks"]}
    proj, wt, head = plan["project_path"], plan["worktree_path"], plan["head"]
    if expected is not None and expected != plan.get("fingerprint"):
        return {"status": "blocked", "blocks": ["the project or the result changed since the window was opened"]}
    branch = (branch or "").strip()
    why = check_branch(proj, branch)
    if why:
        return {"status": "blocked", "blocks": [why]}
    body = (message or "").replace("\r\n", "\n").strip()
    if not body:
        return {"status": "blocked", "blocks": ["commit message is empty"]}
    if len(body) > MESSAGE_MAX:
        return {"status": "blocked", "blocks": ["commit message is too long"]}
    if TRAILER not in body:
        body += f"\n\n{TRAILER} ({run_id})"
    files = [m["path"] for m in plan["manifest"]]
    wt_root = Path(wt).resolve()
    exec_bit = _git(["config", "--bool", "core.fileMode"], str(wt_root))[1] != "false"
    rc, out, err = _git(["hash-object", "-w", "--stdin-paths"], str(wt_root), input="\n".join(files) + "\n")
    blobs = out.split()
    if rc != 0 or len(blobs) != len(files):
        return {"status": "failed", "error": "could not store the files: " + err[:300]}
    with tempfile.TemporaryDirectory(prefix="tribunal-export-") as tmp:
        env = _env({"GIT_INDEX_FILE": str(Path(tmp) / "index")})
        steps = [(["read-tree", head], None)]
        entries = "".join(f"{_mode(wt_root / p, plan['origin_modes'].get(p), exec_bit)} {b}\t{p}\0" for p, b in zip(files, blobs))
        steps.append((["update-index", "-z", "--index-info"], entries))
        for args, data in steps:
            rc, _, err = _git(args, proj, env=env, input=data)
            if rc != 0:
                return {"status": "failed", "error": f"git {args[0]} failed: {err[:300]}"}
        rc, tree, err = _git(["write-tree"], proj, env=env)
        if rc != 0:
            return {"status": "failed", "error": "git write-tree failed: " + err[:300]}
    rc, head_tree, _ = _git(["rev-parse", head + "^{tree}"], proj)
    if rc == 0 and head_tree == tree:
        return {"status": "blocked", "blocks": ["the current commit already has every file of this result"]}
    rc, commit, err = _git(["commit-tree", tree, "-p", head, "-F", "-"], proj, input=body + "\n")
    if rc != 0 or not commit:
        return {"status": "failed", "error": "git commit-tree failed: " + err[:300]}
    rc, _, err = _git(["update-ref", "-m", "Tribunal AI export", f"refs/heads/{branch}", commit, ""], proj)
    if rc != 0:                                  # "" as the old value: only if no such branch exists (a race is refused)
        return {"status": "failed", "error": "could not create the branch: " + err[:300]}
    record = {"branch": branch, "commit": commit, "base_commit": head, "base_branch": plan.get("base_branch"),
              "files": files[:FILES_MAX], "file_count": len(files), "skipped_conflicts": (plan.get("conflicts") or [])[:LIST_MAX],
              "deleted_not_included": (plan.get("deleted_not_included") or [])[:LIST_MAX],
              "carries_user_edits": (plan.get("carries_user_edits") or [])[:LIST_MAX],
              "message": body[:MESSAGE_MAX + 200], "author": plan["identity"], "at": datetime.utcnow().isoformat(), "by": by}
    _save_record(run_id, record)
    try:
        rm.sm.log_audit(run_id, by, "RESULT_EXPORTED", json.dumps({"branch": branch, "commit": commit, "base": head,
                                                                   "files": len(files)}, ensure_ascii=False))
    except Exception:
        pass
    return {"status": "exported", "run_id": run_id, "branch": branch, "commit": commit[:12], "files": files[:LIST_MAX],
            "file_count": len(files), "skipped_conflicts": record["skipped_conflicts"]}


def _push_env(proj: str) -> dict:
    extra = {}
    if not os.environ.get("GIT_SSH_COMMAND") and not os.environ.get("GIT_SSH") and _git(["config", "--get", "core.sshCommand"], proj)[0] != 0:
        extra["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"     # a key that needs a passphrase fails instead of waiting
    return _env(extra)


def push(run_id: str, pull_request: bool = True, by: str = "HUMAN", rm=None,
         expected_remote: Optional[str] = None) -> Dict[str, Any]:
    """Publish an exported branch: push it, then (on github.com, with `gh`) open a draft pull request.
    `expected_remote`: the remote the person was asked about; another one is refused.
    Returns {status: pushed|failed|refused, pr_url?, compare_url?, pr_error?}."""
    from core.result_manager import ResultManager
    rm = rm or ResultManager()
    rec = load_record(run_id)
    if not rec or not rec.get("branch"):
        return {"status": "refused", "reason": "this result has not been exported to a branch"}
    run = rm.sm.get_run(run_id) or {}
    proj, branch = run.get("project_path") or "", rec["branch"]
    if not proj or not Path(proj).exists():
        return {"status": "refused", "reason": "project missing"}
    if _git(["rev-parse", "-q", "--verify", f"refs/heads/{branch}"], proj)[1] != rec.get("commit"):
        return {"status": "refused", "reason": "the branch was changed after the export"}     # gone, moved or reset
    remote = _remote(proj, rec.get("base_branch"))
    if not remote["name"]:
        return {"status": "refused", "reason": "the project has no remote to push to"}
    if expected_remote is not None and expected_remote != remote["name"]:
        return {"status": "refused", "reason": "the remote changed since you were asked"}
    rc, _, err = _git(["push", "--porcelain", remote["name"], f"{rec['commit']}:refs/heads/{branch}"], proj,
                      env=_push_env(proj), timeout=180)
    if rc != 0:
        return {"status": "failed", "stage": "push", "error": err[-500:]}
    slug, base = remote["github"], remote["base"]
    result: Dict[str, Any] = {"status": "pushed", "run_id": run_id, "branch": branch, "remote": remote["name"]}
    if slug:
        result["compare_url"] = f"https://github.com/{slug}/compare/" + (f"{base}...{branch}" if base else branch) + "?expand=1"
    if pull_request and slug:
        gh = _gh_command()
        if not gh:
            result["pr_error"] = "gh is not installed"
        else:
            msg = rec.get("message") or branch
            title, _, rest = msg.partition("\n")
            files = rec.get("files") or []
            body = (rest.strip() + "\n\n" if rest.strip() else "") + f"Files ({rec.get('file_count', len(files))}):\n" + \
                "\n".join(f"- `{p}`" for p in files[:LIST_MAX]) + ("\n- …" if len(files) > LIST_MAX else "")
            args = [*gh, "pr", "create", "--draft", "--repo", slug, f"--head={branch}", "--title", title.strip()[:250] or branch,
                    "--body-file", "-"]
            if base:
                args.append(f"--base={base}")
            try:
                p = _run(args, proj, _env({"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}), body, 90)
                urls = re.findall(r"https://github\.com/\S+/pull/\d+", p.stdout or "")
                if p.returncode == 0 and urls:
                    result["pr_url"] = urls[-1]
                else:
                    result["pr_error"] = ((p.stderr or p.stdout or "").strip()[-400:]) or f"gh exited with {p.returncode}"
            except (subprocess.TimeoutExpired, OSError) as exc:
                result["pr_error"] = str(exc)[:300]
    rec["pushed"] = {"remote": remote["name"], "at": datetime.utcnow().isoformat(), "by": by,
                     "pr_url": result.get("pr_url"), "compare_url": result.get("compare_url"), "pr_error": result.get("pr_error")}
    _save_record(run_id, rec)
    try:
        rm.sm.log_audit(run_id, by, "RESULT_PUSHED", json.dumps({"branch": branch, "remote": remote["name"],
                                                                 "pr_url": result.get("pr_url")}, ensure_ascii=False))
    except Exception:
        pass
    return result

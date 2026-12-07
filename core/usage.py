"""AI work ledger: every official-CLI call (Claude / Codex / Antigravity) with its role, stage, time and tokens.

Recorded at the single choke point every AI CLI call passes through (ProcessTreeRunner), so nothing escapes it.
A row is written when a call STARTS (status RUNNING) and completed when it ends; the dashboard can therefore show
which AI is working right now even when the mission runs in another process. Tokens are the CLI's own numbers when
it reports them (Claude's JSON envelope, Codex's "tokens used" line, Antigravity usage metadata); otherwise an
estimate from the text size, flagged as such.
"""
import contextvars
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

PROVIDER_BY_CLI = {"claude": "ANTHROPIC", "codex": "OPENAI", "agy": "GOOGLE"}
PROVIDER_NAME = {"ANTHROPIC": "Claude", "OPENAI": "Codex", "GOOGLE": "Antigravity"}
ROLE_NAME = {"ARCHITECT": "ARCHITECT · 설계", "MAKER": "MAKER · 제작", "INSPECTOR": "INSPECTOR · 감리"}
STALE_AFTER = timedelta(minutes=30)          # longer than any CLI timeout: a RUNNING row older than this died with its process

_CTX: contextvars.ContextVar = contextvars.ContextVar("director_usage_ctx", default=None)


def set_context(**fields) -> None:
    current = dict(_CTX.get() or {})
    current.update(fields)
    _CTX.set(current)


def context() -> Dict[str, Any]:
    return dict(_CTX.get() or {})


def provider_of(argv0: str) -> Optional[str]:
    from core.env_utils import cli_name_of
    return PROVIDER_BY_CLI.get(cli_name_of(argv0) or "")


def estimate_tokens(text: Optional[str]) -> int:
    """~4 chars/token for ASCII (code, English), ~1.5 for Hangul and other scripts."""
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    return int(ascii_chars / 4 + (len(text) - ascii_chars) / 1.5) + 1


def reported_tokens(provider: str, stdout: str, stderr: str) -> Optional[Dict[str, int]]:
    """Token counts the CLI itself reported, when it did."""
    try:
        if provider == "ANTHROPIC":
            envelope = _last_event(stdout, lambda e: e.get("type") == "result") if "\n{" in (stdout or "").strip() else json.loads(stdout)
            use = (envelope or {}).get("usage") or {}
            tin = sum(int(use.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            tout = int(use.get("output_tokens") or 0)
            if tin or tout:
                return {"in": tin, "out": tout}
        if provider == "OPENAI":
            done = _last_event(stdout, lambda e: e.get("type") == "turn.completed")      # codex exec --json (agent mode)
            if done and isinstance(done.get("usage"), dict):
                use = done["usage"]
                tin, tout = int(use.get("input_tokens") or 0), int(use.get("output_tokens") or 0)
                if tin or tout:
                    return {"in": tin, "out": tout}
            match = re.search(r"tokens used[:\s]*([\d,]+)", (stdout or "") + "\n" + (stderr or ""), re.I)
            if match:
                total = int(match.group(1).replace(",", ""))
                return {"in": None, "out": None, "total": total}
        if provider == "GOOGLE":
            ins = [int(x) for x in re.findall(r'"promptTokenCount"\s*:\s*(\d+)', stdout or "")]
            outs = [int(x) for x in re.findall(r'"candidatesTokenCount"\s*:\s*(\d+)', stdout or "")]
            if ins or outs:
                return {"in": max(ins or [0]), "out": sum(outs)}
            ag_in = ag_out = 0
            def _take_ag_usage(u: Any) -> None:
                nonlocal ag_in, ag_out
                if isinstance(u, dict):
                    ag_in = max(ag_in, sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_tokens", "cache_creation_tokens")))
                    ag_out = max(ag_out, int(u.get("output_tokens") or 0))
            for raw_line in (stdout or "").splitlines():
                raw_line = raw_line.strip()
                if not raw_line.startswith("{"):
                    continue
                try:
                    ev = json.loads(raw_line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    _take_ag_usage(ev.get("result", {}).get("usage") if isinstance(ev.get("result"), dict) else None)
                    _take_ag_usage(ev.get("usage"))
            if not (ag_in or ag_out) and (stdout or "").strip().startswith("{"):
                try:
                    ev = json.loads(stdout)
                    if isinstance(ev, dict):
                        _take_ag_usage(ev.get("result", {}).get("usage") if isinstance(ev.get("result"), dict) else None)
                        _take_ag_usage(ev.get("usage"))
                except ValueError:
                    pass
            if ag_in or ag_out:
                return {"in": ag_in, "out": ag_out}
    except (ValueError, TypeError, AttributeError):
        return None
    return None


# ------------------------------------------------------------------ storage

def _conn() -> sqlite3.Connection:
    from core.db_path import get_db_path
    from core.db_path import connect
    conn = connect(get_db_path(), timeout=10)        # closed at the end of its `with` block (core/db_path.py)
    from core.role_names import migrate_db
    migrate_db(conn)                                 # role names written before the rename
    conn.execute("""CREATE TABLE IF NOT EXISTS ai_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, ended_at TEXT, status TEXT NOT NULL,
        provider TEXT NOT NULL, role TEXT, stage TEXT, run_id TEXT, mission_id TEXT, pid INTEGER,
        duration_sec REAL, prompt_chars INTEGER, output_chars INTEGER,
        tokens_in INTEGER, tokens_out INTEGER, tokens_total INTEGER, tokens_exact INTEGER DEFAULT 0,
        exit_code INTEGER, source TEXT DEFAULT 'live')""")
    have = {r[1] for r in conn.execute("PRAGMA table_info(ai_usage)")}
    for column in ("cwd", "trace_id", "model", "effort"):   # model/effort: "" = the CLI's own default, NULL = not recorded               # added for core.call_activity; older databases gain them here
        if column not in have:
            try:
                conn.execute(f"ALTER TABLE ai_usage ADD COLUMN {column} TEXT")
            except sqlite3.OperationalError:         # another process added it between the check and here
                pass
    conn.execute("CREATE INDEX IF NOT EXISTS ai_usage_started ON ai_usage(started_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS ai_usage_mission ON ai_usage(mission_id)")
    return conn


def call_started(argv: List[str], prompt: Optional[str], cwd: Optional[str] = None,
                 trace_id: Optional[str] = None) -> Optional[int]:
    provider = provider_of(argv[0] if argv else "")
    # Real work always sends a prompt on stdin; prompt-less calls are health/version probes, not AI work.
    if not provider or not (prompt or "").strip():
        return None
    ctx = context()
    from core.work_log import model_of
    model, effort = model_of(argv)                   # what the command line asked for, for the console's record
    with _conn() as conn:
        cur = conn.execute(
            "INSERT INTO ai_usage (started_at, status, provider, role, stage, run_id, mission_id, pid, prompt_chars, "
            "cwd, trace_id, model, effort) VALUES (?, 'RUNNING', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (datetime.utcnow().isoformat(), provider, ctx.get("role"), ctx.get("stage"), ctx.get("run_id"),
             ctx.get("mission_id"), os.getpid(), len(prompt or ""), str(cwd) if cwd else None, trace_id, model, effort))
        return cur.lastrowid


def _last_event(stdout: str, wanted) -> Optional[dict]:
    """The last JSON line of an event stream that `wanted` accepts."""
    found = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and wanted(event):
            found = event
    return found


def _answer_text(provider: str, stdout: str) -> str:
    """The model's actual answer: Antigravity's stream-json wraps it (and every intermediate event) in NDJSON, so
    counting the raw stream would overstate output tokens several times over. The agent-mode Maker's streams
    (Claude stream-json, Codex --json) are read the same way."""
    if provider == "ANTHROPIC" and "\n{" in (stdout or "").strip():
        event = _last_event(stdout, lambda e: e.get("type") == "result")
        return str((event or {}).get("result") or "")
    if provider == "OPENAI" and (stdout or "").lstrip().startswith("{"):
        event = _last_event(stdout, lambda e: e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "agent_message")
        return str(((event or {}).get("item") or {}).get("text") or "")
    if provider != "GOOGLE":
        return stdout
    answer = None
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(event, dict) and event.get("event") == "result" and isinstance(event.get("result"), dict):
            answer = str(event["result"].get("response") or "")
    return stdout if answer is None else answer


def call_finished(row_id: Optional[int], argv: List[str], prompt: Optional[str], result: Any) -> None:
    if row_id is None:
        return
    provider = provider_of(argv[0] if argv else "")
    stdout, stderr = getattr(result, "stdout", "") or "", getattr(result, "stderr", "") or ""
    exact = reported_tokens(provider, stdout, stderr)
    est_in, est_out = estimate_tokens(prompt), estimate_tokens(_answer_text(provider, stdout))
    if exact and exact.get("in") is not None:
        tin, tout, total, is_exact = exact["in"], exact["out"], exact["in"] + exact["out"], 1
    elif exact and exact.get("total"):
        tin, tout, total, is_exact = None, None, exact["total"], 1
    else:
        tin, tout, total, is_exact = est_in, est_out, est_in + est_out, 0
    exit_code = getattr(result, "exit_code", None)
    status = "TIMEOUT" if getattr(result, "timed_out", False) else ("OK" if exit_code == 0 else "ERROR")
    with _conn() as conn:
        conn.execute(
            "UPDATE ai_usage SET ended_at=?, status=?, duration_sec=?, output_chars=?, tokens_in=?, tokens_out=?, "
            "tokens_total=?, tokens_exact=?, exit_code=? WHERE id=?",
            (datetime.utcnow().isoformat(), status, getattr(result, "duration_sec", None), len(stdout),
             tin, tout, total, is_exact, exit_code, row_id))


def call_failed(row_id: Optional[int], error: BaseException) -> None:
    if row_id is None:
        return
    with _conn() as conn:
        conn.execute("UPDATE ai_usage SET ended_at=?, status='ERROR' WHERE id=?", (datetime.utcnow().isoformat(), row_id))


# ------------------------------------------------------------------ backfill of calls made before the ledger existed

def backfill_from_runs(runs_dir: Path, missions: List[Dict[str, Any]]) -> int:
    """Past runs only have provenance (who ran, how long); tokens stay unknown. Idempotent per run."""
    mission_of = {s.get("run_id"): m["mission_id"] for m in missions for s in m.get("steps", []) if s.get("run_id")}
    added = 0
    with _conn() as conn:
        done = {r[0] for r in conn.execute("SELECT DISTINCT run_id FROM ai_usage WHERE source='backfill'")}
        live = {r[0] for r in conn.execute("SELECT DISTINCT run_id FROM ai_usage WHERE source='live' AND run_id IS NOT NULL")}
        for run_id, mission_id in mission_of.items():
            if run_id in done or run_id in live:
                continue
            path = Path(runs_dir) / run_id / "provenance.json"
            try:
                from core.role_names import canon_role
                records = json.loads(path.read_text(encoding="utf-8")).get("records", [])
            except (OSError, ValueError, AttributeError):
                continue
            for rec in records:
                provider = {"anthropic": "ANTHROPIC", "claude": "ANTHROPIC", "openai": "OPENAI", "codex": "OPENAI",
                            "google": "GOOGLE", "antigravity": "GOOGLE"}.get(str(rec.get("provider", "")).lower())
                if not provider:
                    continue
                conn.execute(
                    "INSERT INTO ai_usage (started_at, ended_at, status, provider, role, stage, run_id, mission_id, "
                    "duration_sec, exit_code, source) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 'backfill')",
                    (rec.get("timestamp") or "", rec.get("timestamp") or "",
                     "OK" if rec.get("exit_code") == 0 else "ERROR", provider, canon_role(rec.get("agent")), run_id, mission_id,
                     rec.get("duration_sec"), rec.get("exit_code")))
                added += 1
    return added


# ------------------------------------------------------------------ dashboard views

def _rows(where: str = "1=1", params: tuple = ()) -> List[sqlite3.Row]:
    with _conn() as conn:
        return conn.execute(f"SELECT * FROM ai_usage WHERE {where} ORDER BY id", params).fetchall()


def aggregate(rows) -> Dict[str, Any]:
    """Per role and per provider: calls, failures, minutes of CLI time, tokens (and how much of it is exact)."""
    def empty():
        return {"calls": 0, "failed": 0, "seconds": 0.0, "tokens": 0, "exact_tokens": 0, "unknown_calls": 0,
                "providers": {}}
    by_role, by_provider, total = {}, {}, empty()
    for r in rows:
        if r["status"] == "RUNNING":
            continue
        role_bucket = by_role.setdefault(r["role"] or "OTHER", empty())
        role_bucket["providers"][r["provider"]] = role_bucket["providers"].get(r["provider"], 0) + 1
        for bucket in (by_role.setdefault(r["role"] or "OTHER", empty()),
                       by_provider.setdefault(r["provider"], empty()), total):
            bucket["calls"] += 1
            bucket["failed"] += r["status"] != "OK"
            bucket["seconds"] += float(r["duration_sec"] or 0)
            if r["tokens_total"] is None:
                bucket["unknown_calls"] += 1
            else:
                bucket["tokens"] += int(r["tokens_total"])
                bucket["exact_tokens"] += int(r["tokens_total"]) if r["tokens_exact"] else 0
    for bucket in list(by_role.values()) + list(by_provider.values()) + [total]:
        bucket["seconds"] = round(bucket["seconds"], 1)
    return {"by_role": by_role, "by_provider": by_provider, "total": total}


# ---- how long a call like this one usually takes (an estimate, and labelled as one wherever it is shown)
ESTIMATE_MIN_SAMPLES = 3          # fewer finished calls than this: no estimate at all
ESTIMATE_WINDOW = 20              # only the most recent calls count, so a changed setup stops mattering quickly


def expected_duration(provider: Optional[str], role: Optional[str], stage: Optional[str]) -> Optional[Dict[str, Any]]:
    """Median duration of recent successful calls with the same role and stage — by the same AI when there are
    enough of those, otherwise by any AI. None when there are too few to say anything."""
    import statistics
    if not role or not stage:
        return None
    with _conn() as conn:
        for basis, extra, params in (("same_ai", " AND provider=?", (role, stage, provider, ESTIMATE_WINDOW)),
                                     ("any_ai", "", (role, stage, ESTIMATE_WINDOW))):
            rows = conn.execute("SELECT duration_sec FROM ai_usage WHERE status='OK' AND duration_sec IS NOT NULL "
                                "AND role=? AND stage=?" + extra + " ORDER BY id DESC LIMIT ?", params).fetchall()
            if len(rows) >= ESTIMATE_MIN_SAMPLES:
                return {"seconds": round(statistics.median(r[0] for r in rows), 1), "samples": len(rows), "basis": basis}
    return None


def is_overdue(elapsed_sec: float, expected_sec: float) -> bool:
    """Clearly past the usual time: twice the median, and at least half a minute over it."""
    return elapsed_sec > max(expected_sec * 2, expected_sec + 30)


def _pid_alive(pid) -> bool:
    try:
        import psutil
        return psutil.pid_exists(int(pid))
    except Exception:
        return True                                        # unknown -> keep showing it (STALE_AFTER still applies)


def running_now() -> List[Dict[str, Any]]:
    cutoff = (datetime.utcnow() - STALE_AFTER).isoformat()
    out = []
    for r in _rows("status='RUNNING' AND started_at >= ?", (cutoff,)):
        started = datetime.fromisoformat(r["started_at"])
        if r["pid"] and not _pid_alive(r["pid"]):
            # The Director process that made this call was stopped mid-call: close the row instead of showing a
            # phantom "working now" for up to STALE_AFTER.
            with _conn() as conn:
                conn.execute("UPDATE ai_usage SET ended_at=?, status='INTERRUPTED', duration_sec=? WHERE id=? AND status='RUNNING'",
                             (datetime.utcnow().isoformat(), (datetime.utcnow() - started).total_seconds(), r["id"]))
            continue
        elapsed = int((datetime.utcnow() - started).total_seconds())
        try:
            estimate = expected_duration(r["provider"], r["role"], r["stage"])
        except Exception:
            estimate = None
        out.append({"id": r["id"], "provider": r["provider"], "provider_name": PROVIDER_NAME.get(r["provider"], r["provider"]),
                    "role": r["role"], "stage": r["stage"], "run_id": r["run_id"], "mission_id": r["mission_id"],
                    "started_at": r["started_at"], "elapsed_sec": elapsed, "estimate": estimate,
                    "overdue": bool(estimate and is_overdue(elapsed, estimate["seconds"]))})
    return out


def recent_calls(limit: int = 20) -> List[Dict[str, Any]]:
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM ai_usage WHERE status!='RUNNING' ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [{"id": r["id"], "at": r["ended_at"] or r["started_at"], "provider": r["provider"],
             "provider_name": PROVIDER_NAME.get(r["provider"], r["provider"]), "role": r["role"], "stage": r["stage"],
             "status": r["status"], "seconds": r["duration_sec"], "tokens": r["tokens_total"],
             "exact": bool(r["tokens_exact"]), "run_id": r["run_id"], "mission_id": r["mission_id"],
             "source": r["source"]} for r in rows]


def call_row(row_id: int) -> Optional[sqlite3.Row]:
    """One ledger row by id (core.call_activity reads cwd / trace_id from it)."""
    with _conn() as conn:
        return conn.execute("SELECT * FROM ai_usage WHERE id=?", (int(row_id),)).fetchone()


def summary(mission_id: Optional[str] = None) -> Dict[str, Any]:
    # "today" starts at this machine's local midnight (the ledger stores naive UTC)
    from datetime import date, time as _time, timezone
    # naive local midnight -> aware: the offset is the one in force AT midnight (right on a clock-change day too)
    today = datetime.combine(date.today(), _time.min).astimezone(timezone.utc).replace(tzinfo=None)
    out = {"today": aggregate(_rows("started_at >= ?", (today.isoformat(),))), "all": aggregate(_rows())}
    if mission_id:
        out["mission"] = aggregate(_rows("mission_id = ?", (mission_id,)))
    return out

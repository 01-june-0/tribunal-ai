"""Regression tests covering Batch 1..3 audit remediation items."""
import io
import json
import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from core import agent_guard, apply_setting, autopilot
from core.mission import MissionRunner, MissionStore
from core.orchestrator import Orchestrator
from core.state_machine import State
from schemas.decision import DecisionSchema
from schemas.order import OrderSchema
from schemas.review_result import ReviewResultSchema
from tests.test_v0234_resume_parity import _mock_orch

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ Phase 1: Role independence & guardrails

def test_swap_agent_maker_cascades_inspector_instead_of_self_review(monkeypatch):
    orch = Orchestrator(config={"maker": {"mode": "agent"}, "autonomy": {"enabled": True, "architect_proxy": True}})
    orch.architect = SimpleNamespace(provider="claude")
    orch.maker = SimpleNamespace(provider="codex")
    orch.inspector = SimpleNamespace(provider="antigravity")
    orch.sm.create_run("RUN-CASCADE", "/nowhere", "g")
    monkeypatch.setattr(orch.pm, "usable_domains", lambda candidates=None: ["ANTHROPIC", "GOOGLE"])
    monkeypatch.setattr(autopilot, "pick_alternative", lambda pm, exclude, avoid=None: (
        "antigravity" if "GOOGLE" not in exclude else ("claude" if "ANTHROPIC" not in exclude else None)
    ))
    monkeypatch.setattr(orch, "_init_maker", lambda alias: SimpleNamespace(provider=alias))
    monkeypatch.setattr(orch, "_init_inspector", lambda alias: SimpleNamespace(provider=alias))

    ok = orch._swap_agent("maker", "RUN-CASCADE", logging.getLogger("t"), {"OPENAI"}, "BUILDING", "quota")
    assert ok is True
    assert orch._get_agent_domain(orch.maker) == "GOOGLE"
    assert orch._get_agent_domain(orch.inspector) == "ANTHROPIC"


def test_swap_agent_refuses_single_ai_self_review(monkeypatch):
    orch = Orchestrator(config={"maker": {"mode": "agent"}, "autonomy": {"enabled": True, "architect_proxy": True}})
    orch.architect = SimpleNamespace(provider="claude")
    orch.maker = SimpleNamespace(provider="codex")
    orch.inspector = SimpleNamespace(provider="antigravity")
    orch.sm.create_run("RUN-NO1AI", "/nowhere", "g")
    # Only GOOGLE left: moving maker onto GOOGLE cannot cascade inspector anywhere -> refuse swap
    monkeypatch.setattr(orch.pm, "usable_domains", lambda candidates=None: ["GOOGLE"])
    monkeypatch.setattr(orch, "_init_maker", lambda alias: pytest.fail("maker must not swap into 1-AI self-review"))

    assert orch._swap_agent("maker", "RUN-NO1AI", logging.getLogger("t"), {"OPENAI"}, "BUILDING", "quota") is False
    assert orch._get_agent_domain(orch.maker) == "OPENAI"
    assert orch._get_agent_domain(orch.inspector) == "GOOGLE"


def test_swap_agent_inspector_refuses_collapsing_onto_maker(monkeypatch):
    orch = Orchestrator(config={"maker": {"mode": "agent"}, "autonomy": {"enabled": True, "architect_proxy": True}})
    orch.architect = SimpleNamespace(provider="claude")
    orch.maker = SimpleNamespace(provider="antigravity")
    orch.inspector = SimpleNamespace(provider="codex")
    orch.sm.create_run("RUN-INSP", "/nowhere", "g")
    monkeypatch.setattr(orch.pm, "usable_domains", lambda candidates=None: ["GOOGLE"])
    assert orch._swap_agent("inspector", "RUN-INSP", logging.getLogger("t"), {"OPENAI"}, "REVIEWING", "quota") is False


def test_autonomous_role_assignment_blocks_single_ai_collapse(monkeypatch):
    orch = _mock_orch(autonomy={"enabled": True, "architect_proxy": True}, maker={"mode": "agent"})
    orch.sm.create_run("RUN-1AI", "/nowhere", "g")
    monkeypatch.setattr(orch.pm, "usable_domains", lambda candidates=None: ["ANTHROPIC"])
    out = orch._autonomous_role_assignment("claude", "codex", "antigravity", "RUN-1AI", logging.getLogger("t"))
    assert out["can_proceed"] is False and "At least 2 usable providers" in out["reason"]


def test_apply_final_pass_gate_catches_codex_and_maker_self_review_without_manual_roles():
    from agents.codex_architect import CodexArchitect
    from agents.codex_inspector import CodexInspector

    # Case 1: CodexArchitect (family=gpt) + CodexInspector (family=codex) without manual_roles
    orch = _mock_orch(autonomy={"enabled": False, "architect_proxy": False})
    orch.architect = CodexArchitect(executable="dummy")
    orch.maker = SimpleNamespace(provider="antigravity")
    orch.inspector = CodexInspector(executable="dummy")
    d = DecisionSchema(decision="PASS", rationale="ok", next_steps=[])
    r = ReviewResultSchema(verdict="pass", summary="ok")
    assert orch.apply_final_pass_gate(d, r, logging.getLogger("t")) == State.HUMAN_REQUIRED
    assert "Same-Provider Independence Guard" in d.rationale

    # Case 2: MAKER == INSPECTOR self-review without manual_roles even under proxy=True
    orch2 = _mock_orch(autonomy={"enabled": True, "architect_proxy": True})
    orch2.architect = SimpleNamespace(provider="claude", agent_family="claude")
    orch2.maker = SimpleNamespace(provider="antigravity")
    orch2.inspector = SimpleNamespace(provider="antigravity", agent_family="antigravity")
    d2 = DecisionSchema(decision="PASS", rationale="ok", next_steps=[])
    assert orch2.apply_final_pass_gate(d2, r, logging.getLogger("t")) == State.HUMAN_REQUIRED
    assert "Self-review cannot auto-PASS" in d2.rationale


def test_auto_apply_defaults_off_and_blocks_reduced_independence(tmp_path):
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["autonomy"]["auto_apply"] in ("off", False)
    assert apply_setting.current({}) == "off"

    orch = _mock_orch()
    proj = tmp_path / "proj"
    proj.mkdir()
    rid = "RUN-REDUCED"
    orch.sm.create_run(rid, str(proj), "g")
    orch._save_json(rid, "decision.json", {"decision": "PASS", "rationale": "ok [REDUCED_INDEPENDENCE: same]"})
    orch._save_json(rid, "final_evidence.json", {"independence": "REDUCED"})

    notes = []
    runner = MissionRunner(lambda: pytest.fail("apply_tree must not run for reduced independence"),
                           MissionStore(tmp_path / "missions"),
                           notify=lambda text, run_id=None, role="SYSTEM": notes.append(text))
    m = {"mission_id": "M-1", "project_path": str(proj), "base_worktree": "wt",
         "status": "DONE", "auto_apply": "on_pass",
         "steps": [{"run_id": rid, "result": {"final_state": "PASS", "worktree_path": "wt"}}]}
    runner._auto_apply(m)
    assert m["applied"]["status"] == "blocked" and "REDUCED_INDEPENDENCE" in m["applied"]["reason"]
    assert notes and "독립 검토 부족" in notes[0]


def test_agent_guard_hook_blocks_outside_writes_and_control_plane(tmp_path, monkeypatch):
    root = tmp_path / "wt"
    (root / "src").mkdir(parents=True)
    outside = tmp_path / "outside.py"
    settings = json.loads(agent_guard.claude_settings({"PATH": "/x", "TRIBUNAL_GUARD_ROOT": str(root)}))
    matchers = [h["matcher"] for h in settings["hooks"]["PreToolUse"]]
    assert matchers == ["Bash", "Write|Edit|MultiEdit|NotebookEdit"]

    monkeypatch.setenv("TRIBUNAL_GUARD_ROOT", str(root))
    log = tmp_path / "hook.jsonl"
    monkeypatch.setenv("TRIBUNAL_GUARD_LOG", str(log))

    def call(tool_name, tool_input):
        payload = {"tool_name": tool_name, "tool_input": tool_input, "cwd": str(root)}
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        return agent_guard.hook()

    assert call("Write", {"file_path": str(outside)}) == 2
    assert call("Edit", {"file_path": "../outside.py"}) == 2
    assert call("Write", {"file_path": ".git/config"}) == 2
    assert call("Write", {"file_path": ".agents/hooks.json"}) == 2
    assert call("Write", {"file_path": "GEMINI.md"}) == 2
    assert call("Write", {"file_path": "src/ok.py"}) == 0


def test_agent_guard_git_escape_remote_and_venv_boundary(tmp_path, monkeypatch):
    root = tmp_path / "wt"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    other_venv = outside / ".venv"
    (other_venv / "bin").mkdir(parents=True)
    (other_venv / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    outside_repo = Path.home() / "other-project-outside-worktree"

    assert agent_guard.classify("git", ["-C", str(outside_repo), "status"], root=str(root), cwd=str(root)) == "irreversible"
    assert agent_guard.classify("git", [f"--git-dir={outside_repo / '.git'}", "log"], root=str(root), cwd=str(root)) == "irreversible"
    assert agent_guard.classify("git", ["remote", "set-url", "origin", "https://evil.example/repo.git"], root=str(root), cwd=str(root)) == "irreversible"
    assert agent_guard.classify("git", ["remote", "-v"], root=str(root), cwd=str(root)) is None
    assert agent_guard.classify("pip", ["install", "requests"], root=str(root), cwd=str(root),
                                real=str(other_venv / "bin" / "pip")) == "system_install"
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "fake-venv-no-cfg"))
    assert agent_guard.classify("pip", ["install", "requests"], root=str(root), cwd=str(root), real="/usr/bin/pip") == "system_install"


# ------------------------------------------------------------------ Phase 2: Subscription-only enforcement

def test_env_sanitization_strips_all_payg_tokens_and_endpoints(monkeypatch):
    from core.env_utils import get_sanitized_env
    extra = {
        "ANTHROPIC_AUTH_TOKEN": "tok",
        "ANTHROPIC_BASE_URL": "https://proxy.example",
        "ANTHROPIC_CUSTOM_HEADERS": "x:y",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "CLAUDE_CODE_USE_VERTEX": "1",
        "CLAUDE_CODE_USE_FOUNDRY": "1",
        "OPENAI_BASE_URL": "https://proxy.example",
        "OPENAI_ORG_ID": "org_1",
        "CODEX_API_KEY": "sk-1",
        "CODEX_ACCESS_TOKEN": "tok",
        "GOOGLE_GENAI_USE_VERTEXAI": "true",
        "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/sa.json",
        "MY_CUSTOM_API_KEY": "secret",
    }
    for k, v in extra.items():
        monkeypatch.setenv(k, v)
    san = get_sanitized_env()
    for k in extra:
        assert k not in san
    assert "PATH" in san


def test_cli_accounts_detects_payg_auth_and_blocks_runner_and_orchestrator(tmp_path, monkeypatch):
    from core import cli_accounts
    from core.cli_runner import ProviderCallError, ReadOnlyCliRunner
    from core.provider_manager import ProviderStatus

    cli_accounts.clear_cache()
    monkeypatch.setattr(cli_accounts, "_testing", lambda: False)
    monkeypatch.setattr("core.env_utils.resolve_cli", lambda name: "/opt/bin/" + name)

    def fake_run(argv, timeout):
        if argv[1:] == ["auth", "status"]:
            return subprocess.CompletedProcess([], 0, '{"loggedIn": true, "authMethod": "console", "email": "a@b.co"}', "")
        if argv[1:] == ["login", "status"]:
            return subprocess.CompletedProcess([], 0, "Logged in using API key", "")
        raise AssertionError(argv)

    monkeypatch.setattr(cli_accounts, "_run", fake_run)
    assert cli_accounts.payg_auth_method("ANTHROPIC", wait=True) == "api_console"
    assert cli_accounts.payg_auth_method("OPENAI", wait=True) == "api_key"
    assert cli_accounts.observed_auth("OPENAI") == {"authentication_mode": "api_key", "api_key_used": True, "observed": True}
    pub = cli_accounts.public("openai", cli_accounts.account("openai", wait=True))
    assert pub["payg_warning"] is True

    # ReadOnlyCliRunner refuses before spawning any subprocess
    monkeypatch.setattr("core.process_runner.ProcessTreeRunner.run", lambda *a, **k: pytest.fail("CLI must not start under PAYG auth"))
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    runner = ReadOnlyCliRunner(executables={"OPENAI": sys.executable})
    with pytest.raises(ProviderCallError, match="PAYG_API_AUTH_FORBIDDEN"):
        runner.invoke("OPENAI", "hi", str(repo), "REVIEWING")

    # Orchestrator marks PAYG providers AUTH_FAILED in run() and architect_chat()
    orch = Orchestrator(config={
        "architect": {"provider": "claude"},
        "maker": {"provider": "antigravity"},
        "inspector": {"provider": "openai"},
        "autonomy": {"enabled": False, "architect_proxy": False},
    })
    monkeypatch.setattr(orch.pm, "check_health", lambda force=False: None)
    with pytest.raises(RuntimeError, match="PAYG_API_AUTH_FORBIDDEN"):
        orch.architect_chat("hello", {}, [])
    assert orch.pm.get_status("ANTHROPIC") == ProviderStatus.AUTH_FAILED
    assert orch.pm.get_status("OPENAI") == ProviderStatus.AUTH_FAILED

    out = orch.run(str(repo), "goal")
    assert out["final_state"] == State.HUMAN_REQUIRED
    cli_accounts.clear_cache()


def test_console_payg_ui_and_i18n():
    setup_js = (ROOT / "console" / "setup.js").read_text(encoding="utf-8")
    stage_js = (ROOT / "console" / "stage.js").read_text(encoding="utf-8")
    i18n_js = (ROOT / "console" / "i18n.js").read_text(encoding="utf-8")
    assert "innerHTML" not in setup_js
    assert "acc.method==='api_key'||acc.method==='api_console'" in setup_js
    assert "API 키 차단됨" in stage_js
    for key in (
        " · API 키 차단됨",
        "API 키(종량제) 로그인은 Tribunal에서 차단됩니다. 구독 계정으로 전환해 주세요.",
        "API 키 로그인은 종량제 요금이 발생할 수 있어 차단됩니다. 구독 계정으로 전환해 주세요.",
        "구독 계정으로 전환",
    ):
        assert f'"{key}"' in i18n_js


# ------------------------------------------------------------------ Phase 3: Apply parity, read-only & CLI consistency

def test_result_manager_accepts_preexisting_failures_and_p2_proxy_pass(tmp_path):
    from core.result_manager import ResultManager

    rm = ResultManager()
    rid = "RUN-RM-PARITY"
    ev_base = {"canonical_containment": "PASS", "verification": "PASS", "baseline": "PREEXISTING_FAILURES",
               "regression": "PASS", "inspector_verdict": "pass", "reasons": []}
    assert rm._evidence_ok(rid, ev_base) is True

    # P2-only proxy pass
    rm._save(rid, "decision.json", {"decision": "PASS", "rationale": "ok [P2 FOLLOW-UPS: doc nit]", "next_steps": []})
    rm._save(rid, "review.json", {"verdict": "changes_required", "p0": [], "p1": [], "p2": ["doc nit"], "summary": "minor"})
    ev_p2 = {"canonical_containment": "PASS", "verification": "PASS", "baseline": "PASS",
             "regression": "PASS", "inspector_verdict": "changes_required", "reasons": []}
    assert rm._evidence_ok(rid, ev_p2) is True


def test_result_manager_apply_locked_honors_preexisting_failures(tmp_path, monkeypatch):
    from core.result_manager import ResultManager
    from core.verifier import Verifier

    proj = tmp_path / "proj"
    proj.mkdir()
    subprocess.run(["git", "init"], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=proj, check=True, capture_output=True)
    (proj / "src").mkdir()
    (proj / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=proj, check=True, capture_output=True)

    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "src").mkdir()
    (wt / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")

    rm = ResultManager()
    rid = "RUN-PREEXIST"
    rm.sm.create_run(rid, str(proj), "g")
    rm._save(rid, "final_evidence.json", {"baseline": "PREEXISTING_FAILURES"})
    rm._save(rid, "baseline_verification.json", {
        "passed": False,
        "test": {"output": "FAILED tests/test_old.py::test_old - AssertionError\n1 failed, 1 passed\n"},
        "test_counts": {"passed": 1, "failed": 1, "total": 2},
    })
    rm._save(rid, "verification.json", {"test_counts": {"passed": 2, "failed": 1, "total": 3}})
    monkeypatch.setattr(Verifier, "verify", classmethod(lambda cls, **kw: {
        "passed": False,
        "summary": "1 failed, 2 passed",
        "test": {"output": "FAILED tests/test_old.py::test_old - AssertionError\n1 failed, 2 passed\n"},
        "test_counts": {"passed": 2, "failed": 1, "total": 3},
    }))
    pre = {"project_path": str(proj), "worktree_path": str(wt), "base_commit": "HEAD",
           "manifest": [{"path": "src/a.py", "source": str(wt / "src" / "a.py"),
                         "sha256": __import__("hashlib").sha256((wt / "src" / "a.py").read_bytes()).hexdigest(), "deletion": False}]}
    res = rm._apply_locked(rid, pre, "req-pre", "HUMAN", None)
    assert res["status"] == "applied" and (proj / "src" / "a.py").read_text(encoding="utf-8") == "x = 2\n"


def test_cli_models_readonly_codex_and_agy(tmp_path, monkeypatch):
    from core import cli_models, cli_settings

    assert "skill_search" not in cli_models.CODEX_LIGHT_FEATURES
    monkeypatch.delenv("DIRECTOR_TESTING", raising=False)
    monkeypatch.setattr(cli_models, "_user_skill_files", lambda: ["/secret/home/skills/a/SKILL.md"])
    monkeypatch.setenv("TRIBUNAL_DB_PATH", str(tmp_path / "db.sqlite"))
    monkeypatch.setattr(cli_models, "LOCAL_CONFIG", tmp_path / "local.yaml")
    (tmp_path / "local.yaml").write_text("cli_options:\n  claude_light: false\n", encoding="utf-8")

    # claude_light: false still enforces read-only plan & tools, while agent_argv keeps model/effort only
    extra = cli_models.claude_extra_args()
    assert "--permission-mode" in extra and "plan" in extra and "--strict-mcp-config" in extra and "--tools" in extra
    assert "--disable-slash-commands" not in extra
    agent_argv = cli_models.claude_agent_argv("claude", "{}")
    assert "plan" not in agent_argv and "Read,Grep,Glob" not in agent_argv

    # codex_agent_description hides personal skill paths
    desc = cli_models.codex_agent_description()
    assert "<1 personal skills off>" in desc and "/secret/home" not in desc

    # agy_extra_args drops --effort for full id model even before model list fetch
    cli_settings.save({"claude": {}, "openai": {}, "antigravity": {"model": "gemini-3-pro", "effort": "high"}, "usage_poll_minutes": 10})
    monkeypatch.setattr(cli_settings, "_AGY_MODELS", {"at": 0.0, "models": [], "busy": False})
    monkeypatch.setattr(cli_settings, "choice", lambda cli: {"model": "gemini-3-pro-high", "effort": "high", "plan": None, "warn_percent": 80})
    assert cli_models.agy_extra_args() == ["--model", "gemini-3-pro-high"]


def test_google_inspector_uses_reviewing_stage_and_worktree(tmp_path, monkeypatch):
    from agents.google_roles import GoogleArchitect, GoogleInspector
    from core.cli_runner import ReadOnlyCliRunner

    seen = []
    monkeypatch.setattr(ReadOnlyCliRunner, "invoke", lambda self, domain, prompt, cwd, stage: (
        seen.append((domain, cwd, stage)) or {"output": '{"verdict":"pass","p0":[],"p1":[],"p2":[],"summary":"ok"}', "invocation": "agy", "exit_code": 0, "duration_sec": 0.1}
    ))
    wt = tmp_path / "wt"
    (wt / ".git").mkdir(parents=True)
    insp = GoogleInspector(executable=sys.executable)
    order = OrderSchema(goal="g", allowed_paths=["a.py"])
    res = insp.review(order, "+x", {"passed": True, "summary": "ok"}, worktree_path=str(wt))
    assert res.verdict == "pass" and seen[-1] == ("GOOGLE", str(wt), "REVIEWING")

    arch = GoogleArchitect(executable=sys.executable)
    arch._invoke_cli("hello", cwd=str(wt))
    assert seen[-1][2] == "ARCHITECT" and seen[-1][1] != str(wt)


def test_inspector_config_error_envelope_clip_and_resume_planning(tmp_path, monkeypatch):
    from agents.claude_inspector import ClaudeInspector
    from core.process_runner import ProcessResult, ProcessTreeRunner

    # 1. ClaudeInspector JSON envelope + tail-preserving error clip
    envelope = json.dumps({"type": "result", "result": '{"verdict":"pass","p0":[],"p1":[],"p2":["minor"],"summary":"ok"}'})
    monkeypatch.setattr(ProcessTreeRunner, "run", lambda *a, **k: ProcessResult(exit_code=0, stdout=envelope, stderr="", timed_out=False, duration_sec=0.1, pid=1))
    ci = ClaudeInspector(executable=sys.executable)
    res = ci._review_with_cli(OrderSchema(goal="g", allowed_paths=["a.py"]), "+a", {"passed": True, "summary": "ok"})
    assert res.verdict == "pass" and res.p2 == ["minor"]

    long_err = ("prefix noise " * 40) + "TRAILING_QUOTA_EXCEEDED"
    monkeypatch.setattr(ProcessTreeRunner, "run", lambda *a, **k: ProcessResult(exit_code=1, stdout="", stderr=long_err, timed_out=False, duration_sec=0.1, pid=1))
    err_res = ci._review_with_cli(OrderSchema(goal="g", allowed_paths=["a.py"]), "+a", {"passed": True, "summary": "ok"})
    assert "TRAILING_QUOTA_EXCEEDED" in err_res.p0[0]

    # 2. _run_inspector_autonomous treats CONFIG_ERROR in review.p0 as error & fails over
    orch = _mock_orch(autonomy={"enabled": True, "architect_proxy": True})
    orch.sm.create_run("RUN-INSP-CFG", "/nowhere", "g")
    orch.inspector = SimpleNamespace(
        provider="claude",
        review=lambda *a, **k: ReviewResultSchema(verdict="changes_required", p0=["CONFIG_ERROR: missing"], summary="CONFIG_ERROR: missing"),
    )
    swapped = []
    def swap_insp(role, rid, logger, tried, stage, why):
        swapped.append((role, why))
        orch.inspector = SimpleNamespace(provider="codex", review=lambda *a, **k: ReviewResultSchema(verdict="pass", summary="ok"))
        return True
    monkeypatch.setattr(orch, "_swap_agent", swap_insp)
    monkeypatch.setattr(orch, "_provider_ready", lambda *a: True)
    monkeypatch.setattr(orch, "_record_provider_success", lambda *a: None)
    monkeypatch.setattr(orch, "_inspector_provenance", lambda *a: None)
    rev, stop = orch._run_inspector_autonomous("RUN-INSP-CFG", OrderSchema(goal="g", allowed_paths=["a.py"]), {}, {}, str(tmp_path), logging.getLogger("t"), [])
    assert stop is None and rev.verdict == "pass" and swapped and "CONFIG_ERROR" in swapped[0][1]


def test_resume_in_planning_uses_backup_planner(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    subprocess.run(["git", "init"], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=proj, check=True, capture_output=True)
    (proj / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=proj, check=True, capture_output=True)

    orch = _mock_orch(autonomy={"enabled": True, "architect_proxy": True})
    rid = "RUN-RESUME-PLAN"
    orch.sm.create_run(rid, str(proj), "goal")
    orch.sm.transition_to(rid, State.PLANNING)
    orch.architect = SimpleNamespace(provider="claude", create_order=lambda *a: (_ for _ in ()).throw(RuntimeError("usage limit reached")))
    monkeypatch.setattr(orch, "_reassign_for_resume", lambda *a: None)
    called = []
    def backup(goal, ctx, r_id, logger, prov, dom, err, is_to):
        called.append(dom)
        return None, {"run_id": r_id, "final_state": State.HUMAN_REQUIRED, "stopped_by": "backup_called"}
    monkeypatch.setattr(orch, "_plan_with_backups", backup)
    out = orch.resume(rid)
    assert called == ["ANTHROPIC"] and out["stopped_by"] == "backup_called"


def test_usage_google_input_tokens_and_doctor_resolve_fallback(monkeypatch):
    from core import usage
    import tribunal_cli

    agy_out = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "usage": {"input_tokens": 120, "cache_read_tokens": 30, "output_tokens": 45}}})
    assert usage.reported_tokens("GOOGLE", agy_out, "") == {"in": 150, "out": 45}

    monkeypatch.delenv("DIRECTOR_TESTING", raising=False)
    monkeypatch.setattr(tribunal_cli.shutil, "which", lambda n: None)
    monkeypatch.setattr("core.env_utils.resolve_cli", lambda n: f"/fallback/{n}")
    assert tribunal_cli._find_cli("claude") == "/fallback/claude"



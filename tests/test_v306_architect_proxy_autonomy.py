"""
v3.0.6 ARCHITECT PROXY AUTONOMY + GOAL MISSIONS (user decision 2026-09-29): ARCHITECT decides on the user's behalf; the run
only stops for money / credentials / irreversible external actions or genuine security violations. Everything else is
narrowed, retried, failed over or fed back into repair, and a request runs as a multi-milestone mission.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

from agents.mock_architect import MockArchitect
from core import autopilot
from core.mission import MissionRunner, MissionStore, missions_to_resume
from core.safety import SafetyPolicy
from core.state_machine import State
from schemas.maker_result import MakerResultSchema
from schemas.decision import DecisionSchema
from schemas.order import OrderSchema
from schemas.review_result import ReviewResultSchema
from tests.test_v0234_resume_parity import _mock_orch

pytestmark = pytest.mark.architect_proxy

PYTEST_CMD = "python -m pytest tests/"


# ------------------------------------------------------------------ helpers

def proxy_orch(max_repairs=2, **autonomy):
    auto = {"enabled": True, "max_repairs": max_repairs, "architect_proxy": True, "maker_attempts": 3}
    auto.update(autonomy)
    return _mock_orch(bootstrap={"enabled": True}, autonomy=auto, verification={"test_command": PYTEST_CMD})


def quiet(monkeypatch, orch):
    monkeypatch.setattr(orch, "_claim_trial_for", lambda *a: None)
    monkeypatch.setattr(orch, "_provider_ready", lambda *a: True)
    monkeypatch.setattr(orch, "_record_provider_success", lambda *a: None)


def write(root, rel, text):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def good_build(calls, files=None):
    files = files or {"feature.py": "def double(x):\n    return x * 2\n",
                      "tests/test_feature.py": "from feature import double\n\ndef test_double():\n    assert double(4) == 8\n"}

    def build(order, worktree_path, maker_fn=None):
        calls.append(order.context or "")
        for rel, text in files.items():
            write(worktree_path, rel, text)
        return MakerResultSchema(status="COMPLETED", files_modified=list(files), summary="built")
    return build


def review_green(monkeypatch, orch):
    def review(rid, o, v, *a):
        r = ReviewResultSchema(verdict="pass" if v["passed"] else "changes_required",
                               p1=[] if v["passed"] else ["tests fail"], summary="review")
        orch._save_json(rid, "review.json", r)          # like the real inspector stage (resume reads it)
        return r, None
    monkeypatch.setattr(orch, "run_inspector_with_failover", review)


def decide_by_tests(monkeypatch, orch):
    monkeypatch.setattr(orch, "run_decision_with_failover", lambda rid, o, b, v, r, *a: (DecisionSchema(
        decision="PASS" if v["passed"] and r.verdict == "pass" else "FAIL", rationale="evidence",
        next_steps=["fix: " + v.get("summary", "")]), None))


ORDER = dict(goal="double", allowed_paths=["feature.py", "tests/**"], context="original")


def git_project(path, files):
    path.mkdir(parents=True)
    env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@t")
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    for rel, text in files.items():
        write(path, rel, text)
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True, env=env)
    return str(path)


class ProxyArchitect:
    provider = "mock"

    def __init__(self, decision="APPROVE", raises=False):
        self.decision, self.raises, self.questions = decision, raises, []

    def proxy_decide(self, question, evidence, cwd=None):
        self.questions.append(question)
        if self.raises:
            raise RuntimeError("ARCHITECT CLI unreachable")
        return {"decision": self.decision, "reason": "proxy says " + self.decision}


# ------------------------------------------------------------------ ENTRY gate

def test_entry_gate_narrows_scope_and_approves_high_risk_via_architect(tmp_path):
    proj = tmp_path / "p"
    proj.mkdir()
    order = OrderSchema(goal="backtest a new strategy", risk_level="HIGH",
                        allowed_paths=[str(proj / "src"), ".git/hooks", "tests/**", "../outside"],
                        protected_paths=["../AITOS/**", ".env", "tests/**"])
    architect = ProxyArchitect("APPROVE")
    gate = autopilot.entry_gate(order, str(proj), architect)
    assert gate["escalate"] is None
    assert gate["order"].allowed_paths == ["src"]          # absolute->relative; .git, outside, self-protected dropped
    assert "../AITOS/**" not in gate["order"].protected_paths and ".env" in gate["order"].protected_paths
    assert architect.questions and "HIGH_RISK" in architect.questions[0]
    assert gate["notes"]


def test_entry_gate_escalates_money_decision_as_approvable_user_decision(tmp_path):
    order = OrderSchema(goal="subscribe to the paid data plan", risk_level="HIGH", allowed_paths=["src/**"])
    gate = autopilot.entry_gate(order, str(tmp_path), ProxyArchitect("ESCALATE"))
    assert gate["escalate"].startswith("APPROVAL_REQUIRED: USER_DECISION_REQUIRED")
    from dashboard_server import parse_approval_reason
    assert parse_approval_reason(gate["escalate"])["approvable"] is True


@pytest.mark.parametrize("goal,escalates", [("Build a backtest report generator", False),
                                            ("Set up Stripe payment for the ebook", True)])
def test_entry_gate_policy_fallback_when_architect_unreachable(tmp_path, goal, escalates):
    order = OrderSchema(goal=goal, risk_level="HIGH", allowed_paths=["src/**"], protected_paths=["credentials/**"])
    gate = autopilot.entry_gate(order, str(tmp_path), ProxyArchitect(raises=True))
    assert (gate["escalate"] is not None) is escalates      # protected 'credentials/**' alone never escalates
    assert any("policy fallback" in n for n in gate["notes"])


def test_whole_repo_scope_is_spelled_as_glob_and_control_plane_stays_denied(tmp_path):
    order, notes = autopilot.sanitize_order(OrderSchema(goal="g", allowed_paths=["."]), str(tmp_path))
    assert order.allowed_paths == ["**"] and notes
    assert SafetyPolicy.is_path_allowed("src/deep/x.py", order.allowed_paths)
    for rel in (".git/config", ".agents/hooks.json", "GEMINI.md"):
        ok, _ = SafetyPolicy.check_pre_tool_file_write(rel, str(tmp_path), order.allowed_paths, [])
        assert not ok


def test_empty_scope_is_derived_from_required_outputs(tmp_path):
    order = OrderSchema(goal="g", allowed_paths=[], required_outputs=["src/tool.py", "tests/test_tool.py"])
    gate = autopilot.entry_gate(order, str(tmp_path), ProxyArchitect())
    assert gate["escalate"] is None and gate["order"].allowed_paths == ["src/tool.py", "tests/test_tool.py"]


# ------------------------------------------------------------------ classification helpers

def test_post_build_triage_fails_closed_on_unknown():
    t = autopilot.split_post_build(["Max diff lines exceeded: 1029 > 800", "Unauthorized file deletion: a.py",
                                    "Control plane modified: GEMINI.md", "Something new: x"])
    assert t["waivable"] == ["Max diff lines exceeded: 1029 > 800"]
    assert t["repairable"] == ["Unauthorized file deletion: a.py"]
    assert t["serious"] == ["Control plane modified: GEMINI.md", "Something new: x"]


def test_money_code_scan_reads_added_lines_only():
    diff = ("+++ b/src/live.py\n+    mt5.order_send(req)\n"
            "+++ b/src/old.py\n-    mt5.order_send(req)\n"
            "+++ b/src/pay.py\n+import stripe\n")
    assert autopilot.money_code_findings(diff, {"src/new.py": "x = create_market_buy_order('BTC')\n"}) == [
        "Live money code: src/live.py", "Live money code: src/new.py", "Live money code: src/pay.py"]
    assert SafetyPolicy.classify_post_build_violations(["Live money code: src/live.py"])["approvable"]


def test_a_projects_own_function_is_not_an_order_because_of_its_name(tmp_path):
    """order_send for a work queue, in wholly new Python files: the definition and bare calls of it pass. Anything
    that could reach a real broker call - or that the scan cannot rule out - still stops for the user."""
    root = str(tmp_path)
    find = lambda diff, files=None, root=root: autopilot.money_code_findings(diff, files, root=root)
    own = "def order_send(queue, item):\n    queue.append(item)\n    return len(queue)\n"
    test = "from src.queue_util import order_send\n\ndef test_a():\n    assert order_send([], 1) == 1\n"
    broker = "import MetaTrader5 as mt5\ndef order_send(r): pass\n"
    passes = {
        "new module and its test": find("", {"src/queue_util.py": own, "tests/test_queue_util.py": test}),
        "the same as a diff of created files": find("--- /dev/null\n+++ b/src/q.py\n+def order_send(q, i):\n+    return 1\n"
                                                    "--- /dev/null\n+++ b/tests/t.py\n+from src.q import order_send\n+order_send([], 1)\n"),
        "relative import in the same package": find("", {"src/a/queue_util.py": own, "src/a/t.py": "from .queue_util import order_send\norder_send([], 1)\n"}),
        "== and a keyword are not rebinding": find("", {"a.py": "def order_send(q, i): return 1\nx = dict(a=order_send([], 1))\nassert order_send([], 1) == 1\n"}),
    }
    assert {k: v for k, v in passes.items() if v} == {}
    (tmp_path / "pk" / "queue_util").mkdir(parents=True)
    stops = {
        "defined outside this change": find("", {"tests/test_queue_util.py": test}),
        "import that cannot be checked against the work folder": find("", {"src/queue_util.py": own, "tests/test_queue_util.py": test}, root=None),
        "an existing file: its other lines are unseen": find("--- a/src/q.py\n+++ b/src/q.py\n+def order_send(r): pass\n+order_send(r)\n"),
        "imported from a changed existing file": find("--- a/src/q.py\n+++ b/src/q.py\n+def order_send(r): pass\n", {"tests/test_q.py": "from src.q import order_send\norder_send({})\n"}),
        "through a module": find("", {"a.py": broker.replace("pass", "return mt5.order_send(r)")}),
        "through a module, split over lines": find("", {"a.py": broker + "mt5.\\\n  order_send(1)\n"}),
        "method of the same name, broker import in brackets": find("", {"a.py": "from MetaTrader5 import (\n    order_send,\n)\nclass X:\n    def order_send(self): pass\norder_send(1)\n"}),
        "import after a semicolon": find("", {"a.py": "def order_send(r): pass\nimport os; from MetaTrader5 import order_send\norder_send(1)\n"}),
        "import on an if line": find("", {"a.py": "def order_send(r): pass\nif True: from MetaTrader5 import order_send\norder_send(1)\n"}),
        "import with a comment": find("", {"a.py": "def order_send(r): pass\nfrom MetaTrader5 import order_send  # x\norder_send(1)\n"}),
        "star import": find("", {"a.py": "from MetaTrader5 import *\ndef order_send(r): pass\norder_send(1)\n"}),
        "something else imported under the name": find("", {"a.py": "def order_send(r): pass\nfrom x import y as order_send\norder_send(1)\n"}),
        "plain assignment": find("", {"a.py": broker + "order_send = mt5.x\norder_send(1)\n"}),
        "walrus": find("", {"a.py": broker + "(order_send := mt5.x)\norder_send(1)\n"}),
        "tuple target": find("", {"a.py": broker + "order_send, _ = mt5.x, None\norder_send(1)\n"}),
        "list target": find("", {"a.py": broker + "[order_send] = [mt5.x]\norder_send(1)\n"}),
        "globals()": find("", {"a.py": broker + "globals()['order_send'] = mt5.x\norder_send(1)\n"}),
        "setattr on the module": find("", {"a.py": "import sys\n" + broker + "setattr(sys.modules[__name__], 'order_send', mt5.x)\norder_send(1)\n"}),
        "class of the same name": find("", {"a.py": broker + "class order_send(mt5.X): pass\norder_send(1)\n"}),
        "match capture": find("", {"a.py": broker + "match mt5.x:\n    case order_send:\n        order_send(1)\n"}),
        "decorator replaces the function": find("", {"a.py": "import MetaTrader5 as mt5\ndef real(f): return mt5.x\n@real\ndef order_send(r): pass\norder_send(1)\n"}),
        "with ... as": find("", {"a.py": "def order_send(r): pass\nwith ctx() as order_send:\n    order_send(1)\n"}),
        "a parameter of the same name": find("", {"a.py": "def order_send(r): pass\ndef go(order_send):\n    order_send(1)\n"}),
        "only a nested definition": find("", {"a.py": "def w():\n    def order_send(r): pass\norder_send(1)\n"}),
        "the home module imports it itself": find("", {"src/queue_util.py": "from MetaTrader5 import order_send\n", "tests/t.py": "from src.queue_util import order_send\norder_send(1)\n"}),
        "relative import into another package": find("", {"src/a/queue_util.py": own, "src/b/t.py": "from .queue_util import order_send\norder_send(1)\n"}),
        "a module that only ends the same way": find("", {"vendor/pkg/mod.py": own, "t.py": "from pkg.mod import order_send\norder_send(1)\n"}),
        "a package of the same path shadows the new module": find("", {"pk/queue_util.py": own, "t.py": "from pk.queue_util import order_send\norder_send(1)\n"}),
        "a file that does not parse": find("", {"a.py": "def order_send(r): pass\norder_send(1\n"}),
        "the same path seen twice": find("--- a/a.py\n+++ b/a.py\n+x = 1\n", {"a.py": "def order_send(r): pass\norder_send(1)\n"}),
        "not Python": find("", {"a.js": "function OrderSend(q){ return q.length }\nOrderSend([])\n"}),
        "unknown bare call": find("", {"src/new.py": "x = create_market_buy_order('BTC')\n"}),
    }
    assert [why for why, hits in stops.items() if not hits] == []


@pytest.mark.parametrize("diff,flagged", [
    ("-def foo(a):\n+def foo(a, b):\n", False),        # edited signature: still exists
    ("-class Old:\n+class New:\n", True),              # really removed
    ("-async def run():\n+def run():\n", False),
])
def test_symbol_deletion_detection_ignores_edits(diff, flagged):
    ok, v = SafetyPolicy.validate_scope_post_build(OrderSchema(goal="g", allowed_paths=["**"]), [(1, 1, "a.py")], [], diff)
    assert any("Unauthorized deletion" in x for x in v) is flagged


# ------------------------------------------------------------------ Maker resilience

def test_maker_retries_with_concrete_feedback(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls, good = [], None
    good = good_build(calls)

    def flaky(order, worktree_path, maker_fn=None):
        if "MAKER RETRY NOTICE" not in (order.context or ""):
            calls.append(order.context)
            raise ValueError("Unterminated string starting at: line 25 column 18 (char 31122)")
        return good(order, worktree_path)
    monkeypatch.setattr(orch.maker, "run", flaky)
    review_green(monkeypatch, orch)
    decide_by_tests(monkeypatch, orch)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS
    assert "not complete valid JSON" in calls[1]
    assert len(orch._load_json(out["run_id"], "maker_attempts.json")) == 1


def test_maker_moves_to_another_provider_on_the_last_attempt(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    seen, calls = [], []

    def broken(order, worktree_path, maker_fn=None):
        seen.append("primary")
        raise RuntimeError("GOOGLE_STREAM_EMPTY_RESPONSE")
    monkeypatch.setattr(orch.maker, "run", broken)

    class Backup:
        provider = "anthropic"
        run = staticmethod(good_build(calls))
    swaps = []

    def swap(role, run_id, logger, tried, stage, why):
        swaps.append((role, stage))
        orch.maker = Backup()
        return True
    monkeypatch.setattr(orch, "_swap_agent", swap)
    review_green(monkeypatch, orch)
    decide_by_tests(monkeypatch, orch)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS
    assert seen == ["primary", "primary"] and swaps == [("maker", "BUILDING")] and len(calls) == 1


# ------------------------------------------------------------------ ARCHITECT proxy decisions

def test_non_serious_architect_escalation_becomes_a_repair(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", good_build(calls))
    review_green(monkeypatch, orch)
    decisions = iter([DecisionSchema(decision="HUMAN_REQUIRED", rationale="Unclear whether to use JSON or CSV output",
                                     next_steps=["Use JSON output"]),
                      DecisionSchema(decision="PASS", rationale="done", next_steps=[])])
    monkeypatch.setattr(orch, "run_decision_with_failover", lambda *a: (next(decisions), None))
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS and len(calls) == 2
    assert "Use JSON output" in calls[1]
    assert "ARCHITECT_ESCALATION_RESOLVED_BY_PROXY" in [a["action"] for a in orch.sm.get_audit_logs(out["run_id"])]


def test_serious_architect_escalation_still_stops(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", good_build(calls))
    review_green(monkeypatch, orch)
    monkeypatch.setattr(orch, "run_decision_with_failover", lambda *a: (DecisionSchema(
        decision="HUMAN_REQUIRED", rationale="USER_DECISION: this requires buying a paid API key", next_steps=[]), None))
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.HUMAN_REQUIRED and len(calls) == 1


def test_unresolved_review_after_budget_is_fail_not_human(tmp_path, monkeypatch):
    orch = proxy_orch(max_repairs=2)
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", good_build(calls))
    monkeypatch.setattr(orch, "run_inspector_with_failover", lambda *a: (ReviewResultSchema(
        verdict="changes_required", p1=["still a real defect"], summary="still not happy"), None))
    monkeypatch.setattr(orch, "run_decision_with_failover", lambda *a: (DecisionSchema(
        decision="PASS", rationale="looks fine", next_steps=[]), None))
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.FAIL and len(calls) == 3


def test_same_family_architect_and_inspector_pass_with_recorded_note(monkeypatch):
    orch = proxy_orch()

    class A:
        provider = "claude"
    orch.architect, orch.inspector = A(), A()
    d = DecisionSchema(decision="PASS", rationale="green", next_steps=[])
    import logging
    state = orch.apply_final_pass_gate(d, ReviewResultSchema(verdict="pass", summary="ok"), logging.getLogger("t"))
    assert state == State.PASS and "REDUCED_INDEPENDENCE" in d.rationale


# ------------------------------------------------------------------ Scope Guard re-routing

def test_money_code_stops_before_tests_run(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls = []
    files = {"feature.py": "import MetaTrader5 as mt5\n\ndef buy(req):\n    return mt5.order_send(req)\n",
             "tests/test_feature.py": "def test_x():\n    assert True\n"}
    monkeypatch.setattr(orch.maker, "run", good_build(calls, files))
    review_green(monkeypatch, orch)
    decide_by_tests(monkeypatch, orch)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.HUMAN_REQUIRED
    assert orch._load_json(out["run_id"], "verification.json") is None       # code never executed
    st = orch.approval_state(out["run_id"])
    assert st["stage"] == "POST_BUILD" and st["approvable"] is True


def test_cap_overrun_is_waived_by_architect_proxy(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", good_build(calls))
    review_green(monkeypatch, orch)
    decide_by_tests(monkeypatch, orch)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER, max_files_changed=1))
    assert out["final_state"] == State.PASS
    assert "ARCHITECT_PROXY_WAIVER" in [a["action"] for a in orch.sm.get_audit_logs(out["run_id"])]


def test_deleted_function_goes_back_to_the_maker(tmp_path, monkeypatch):
    proj = git_project(tmp_path / "proj", {"keep.py": "def keep():\n    return 1\n",
                                           "tests/test_keep.py": "from keep import keep\n\ndef test_keep():\n    assert keep() == 1\n"})
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls = []

    def build(order, worktree_path, maker_fn=None):
        calls.append(order.context or "")
        if len(calls) == 1:
            write(worktree_path, "keep.py", "def other():\n    return 2\n")
        else:
            write(worktree_path, "keep.py", "def keep():\n    return 1\n\ndef other():\n    return 2\n")
        write(worktree_path, "tests/test_other.py", "from keep import other\n\ndef test_other():\n    assert other() == 2\n")
        return MakerResultSchema(status="COMPLETED", files_modified=["keep.py"], summary="b")
    monkeypatch.setattr(orch.maker, "run", build)
    review_green(monkeypatch, orch)
    decide_by_tests(monkeypatch, orch)
    out = orch.run(proj, "add other", order=OrderSchema(goal="add other", allowed_paths=["keep.py", "tests/**"]))
    assert out["final_state"] == State.PASS and len(calls) == 2
    assert "SCOPE_REPAIR_REQUIRED" in calls[1]


def test_preexisting_baseline_failure_does_not_block(tmp_path, monkeypatch):
    proj = git_project(tmp_path / "proj", {"tests/test_old.py": "def test_old():\n    assert False\n"})
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", good_build(calls))
    review_green(monkeypatch, orch)
    decide_by_tests(monkeypatch, orch)
    out = orch.run(proj, "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS
    ev = orch._load_json(out["run_id"], "final_evidence.json")
    assert ev["baseline"] == "PREEXISTING_FAILURES"
    assert orch._load_json(out["run_id"], "verification.json")["preexisting_failures"] == ["tests/test_old.py::test_old"]


# ------------------------------------------------------------------ inspector / ARCHITECT provider resilience

def test_inspector_is_retried_then_replaced(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", good_build(calls))
    attempts = []

    def crash(*a, **k):
        attempts.append(1)
        raise RuntimeError("inspector crashed")
    monkeypatch.setattr(orch.inspector, "review", crash)

    class Backup:
        provider = "anthropic"

        def review(self, *a, **k):
            return ReviewResultSchema(verdict="pass", summary="ok")

    def swap(role, run_id, logger, tried, stage, why):
        orch.inspector = Backup()
        return True
    monkeypatch.setattr(orch, "_swap_agent", swap)
    monkeypatch.setattr(orch, "_inspector_provenance", lambda *a: None)
    decide_by_tests(monkeypatch, orch)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS and len(attempts) == 2


def test_unreachable_architect_falls_back_to_evidence_decision(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    monkeypatch.setattr(orch.maker, "run", good_build([]))
    review_green(monkeypatch, orch)
    monkeypatch.setattr(orch.architect, "decide", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("usage limit reached")))
    monkeypatch.setattr(orch, "_swap_agent", lambda *a: False)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS
    assert "DECISION_FALLBACK" in [a["action"] for a in orch.sm.get_audit_logs(out["run_id"])]


def test_role_assignment_replaces_unusable_provider_visibly(monkeypatch):
    orch = proxy_orch()
    orch.sm.create_run("RUN-ROLES", "x", "g")
    monkeypatch.setattr(orch.pm, "usable_domains", lambda candidates=None: ["ANTHROPIC", "GOOGLE"])
    import logging
    a = orch._autonomous_role_assignment("claude", "antigravity", "openai", "RUN-ROLES", logging.getLogger("t"))
    assert a["can_proceed"] and a["inspector_provider"] in ("claude", "antigravity") and a["architect_provider"] == "claude"
    assert "FAILOVER" in [x["action"] for x in orch.sm.get_audit_logs("RUN-ROLES")]
    monkeypatch.setattr(orch.pm, "usable_domains", lambda candidates=None: [])
    assert orch._autonomous_role_assignment("claude", "antigravity", "openai", "RUN-ROLES", logging.getLogger("t"))["can_proceed"] is False


# ------------------------------------------------------------------ missions

STEP2 = {"goal": "quad", "allowed_paths": ["feature2.py", "tests/**"], "acceptance_criteria": ["quad"],
         "required_outputs": ["feature2.py"], "risk_level": "MEDIUM"}
STEP2_FILES = {"feature2.py": "from feature import double\n\ndef quad(x):\n    return double(double(x))\n",
               "tests/test_feature2.py": "from feature2 import quad\n\ndef test_quad():\n    assert quad(1) == 4\n"}


def mission_factory(monkeypatch, plans, builds):
    def factory():
        orch = proxy_orch()
        quiet(monkeypatch, orch)

        def build(order, worktree_path, maker_fn=None):
            files = STEP2_FILES if order.goal == "quad" else None
            return good_build(builds, files)(order, worktree_path)
        monkeypatch.setattr(orch.maker, "run", build)
        review_green(monkeypatch, orch)
        decide_by_tests(monkeypatch, orch)
        return orch
    monkeypatch.setattr(MockArchitect, "plan_next", lambda self, goal, history, ctx, cwd=None: plans.pop(0))
    return factory


def test_mission_builds_milestones_on_each_other_until_done(tmp_path, monkeypatch):
    builds, messages = [], []
    plans = [{"status": "CONTINUE", "summary": "double done", "reason": "next", "order": STEP2},
             {"status": "DONE", "summary": "double and quad work", "reason": "goal met", "order": None}]
    runner = MissionRunner(mission_factory(monkeypatch, plans, builds), MissionStore(tmp_path / "missions"),
                           notify=lambda text, run_id=None, role="SYSTEM": messages.append((role, text)))
    m = runner.create(str(tmp_path / "proj"), "double then quad", OrderSchema(**ORDER), config={"autonomy": {"max_steps": 4, "auto_apply": "on_pass"}})
    done = runner.run(m["mission_id"])
    assert done["status"] == "DONE" and len(done["steps"]) == 2
    assert [s["result"]["final_state"] for s in done["steps"]] == ["PASS", "PASS"]
    step2 = Path(done["steps"][1]["result"]["worktree_path"])
    assert not step2.exists()                      # applied below, so the working copies are cleared (was: left behind)
    assert done["base_worktree"] == str(step2) or Path(done["base_worktree"]) == step2
    assert any(role == "ARCHITECT" and "작업 완료" in text for role, text in messages)
    # safe default in config.yaml is "off"; when auto_apply="on_pass" is set explicitly, the deliverable is applied
    assert (tmp_path / "proj" / "feature.py").exists() and (tmp_path / "proj" / "feature2.py").exists()
    assert done["applied"]["status"] == "applied" and "적용했습니다" in messages[-1][1]


def test_mission_blocks_only_on_a_delegated_exception(tmp_path, monkeypatch):
    builds = []
    plans = [{"status": "CONTINUE", "summary": "", "reason": "",
              "order": dict(STEP2, goal="connect the live account", risk_level="HIGH")}]
    factory = mission_factory(monkeypatch, plans, builds)
    monkeypatch.setattr(MockArchitect, "proxy_decide", lambda self, q, e, cwd=None: {"decision": "ESCALATE", "reason": "live account"})
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={})
    done = runner.run(m["mission_id"])
    assert done["status"] == "BLOCKED" and "USER_DECISION_REQUIRED" in done["blocked_reason"]
    orch = factory()
    st = orch.approval_state(done["steps"][-1]["run_id"])
    assert st["approvable"] is True and st["stage"] == "ENTRY"


def test_interrupted_mission_resumes_after_restart(tmp_path, monkeypatch):
    builds = []
    plans = [{"status": "DONE", "summary": "ok", "reason": "", "order": None}]
    factory = mission_factory(monkeypatch, plans, builds)
    store = MissionStore(tmp_path / "missions")
    runner = MissionRunner(factory, store)
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={})
    # crash after the run id was reserved but before the pipeline started, owned by a process that is gone
    rid = factory().reserve_run_id(str(tmp_path / "proj"), "double")
    m["steps"][0]["run_id"], m["owner_pid"] = rid, 999999
    store.save(m)
    assert [x["mission_id"] for x in missions_to_resume(store)] == [m["mission_id"]]
    done = runner.run(m["mission_id"])
    assert done["status"] == "DONE" and done["steps"][0]["run_id"] == rid and len(builds) == 1
    assert missions_to_resume(store) == []


# ------------------------------------------------------------------ dashboard wiring

def test_chat_request_starts_a_mission_without_human_approval(monkeypatch):
    import dashboard_server
    from tests.test_v0231_chat_stabilization import chat_env, make_git_project, ArchitectStub, _install_architect, _order  # noqa: F401
    from core.chat_manager import ChatManager
    from core.provider_manager import ProviderManager
    monkeypatch.setattr(ProviderManager, "check_health", lambda self, force=False: self.status_map.copy())
    dashboard_server._ACTIVE_PROJECTS.clear()
    started = []
    monkeypatch.setattr(dashboard_server, "_run_mission_thread", lambda sid, mid, key, reopen=False: started.append(mid))
    with make_git_project() as proj:
        # HIGH risk + absolute path + whole-repo scope: all used to stop for a human
        _install_architect(monkeypatch, ArchitectStub(_order(risk_level="HIGH", allowed_paths=[str(Path(proj) / "src"), "."])))
        ChatManager().set_project(dashboard_server.active_session_id(), proj)
        dashboard_server.handle_chat_message("build the backtest report")
        missions = MissionStore().all()
    assert len(missions) == 1 and started == [missions[0]["mission_id"]]
    first = missions[0]["steps"][0]["order"]
    assert first["allowed_paths"] == ["src", "**"] and missions[0]["goal"] == "build the backtest report"
    texts = [m["content"] for m in ChatManager().get_messages(dashboard_server.active_session_id())]
    assert not any(t.startswith("HUMAN_REQUIRED") for t in texts) and any("작업 시작" in t for t in texts)
    dashboard_server._ACTIVE_PROJECTS.clear()


def test_server_start_resumes_orphaned_missions(tmp_path, monkeypatch):
    import dashboard_server
    dashboard_server._ACTIVE_PROJECTS.clear()
    store = MissionStore()
    runner = MissionRunner(lambda: None, store)
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={})
    m["owner_pid"] = 999999
    store.save(m)
    done = runner.create(str(tmp_path / "other"), "g", OrderSchema(**ORDER), config={})
    done["status"] = "DONE"
    store.save(done)
    started = []
    monkeypatch.setattr(dashboard_server, "_run_mission_thread", lambda sid, mid, key, reopen=False: started.append(mid))
    assert dashboard_server.resume_interrupted_missions() == [m["mission_id"]] == started
    dashboard_server._ACTIVE_PROJECTS.clear()


def test_approved_blocked_step_continues_the_mission_on_previous_work(tmp_path, monkeypatch):
    builds = []
    plans = [{"status": "CONTINUE", "summary": "", "reason": "", "order": dict(STEP2, risk_level="HIGH")},
             {"status": "DONE", "summary": "ok", "reason": "", "order": None}]
    factory = mission_factory(monkeypatch, plans, builds)
    monkeypatch.setattr(MockArchitect, "proxy_decide", lambda self, q, e, cwd=None: {"decision": "ESCALATE", "reason": "needs user"})
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={})
    blocked = runner.run(m["mission_id"])
    assert blocked["status"] == "BLOCKED"
    rid = blocked["steps"][-1]["run_id"]
    approver = factory()
    assert approver.approve_and_resume(rid)["final_state"] == State.PASS          # the user's dashboard click
    assert (Path(approver.sm.get_run(rid)["worktree_path"]) / "feature.py").exists()   # built on milestone 1
    runner.reopen(m["mission_id"])
    done = runner.run(m["mission_id"])
    assert done["status"] == "DONE"
    assert [s["result"]["final_state"] for s in done["steps"]] == ["PASS", "PASS"]


def _review_sequence(monkeypatch, orch, verdicts):
    seq = iter(verdicts)

    def review(rid, o, v, *a):
        verdict = next(seq, "pass")
        r = ReviewResultSchema(verdict=verdict, p2=["polish"] if verdict != "pass" else [], summary="r")
        orch._save_json(rid, "review.json", r)
        return r, None
    monkeypatch.setattr(orch, "run_inspector_with_failover", review)


def test_files_written_by_the_test_run_are_not_maker_changes(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls = []
    files = {"feature.py": "def double(x):\n    return x * 2\n",
             "tests/test_feature.py": "import json, pathlib\nfrom feature import double\n\n"
                                      "def test_double():\n    pathlib.Path('ledger.json').write_text(json.dumps({'v': double(2)}))\n"
                                      "    assert double(4) == 8\n"}
    monkeypatch.setattr(orch.maker, "run", good_build(calls, files))
    _review_sequence(monkeypatch, orch, ["changes_required", "pass"])     # forces a second scope check
    decide_by_tests(monkeypatch, orch)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS and len(calls) == 2
    run_dir = orch._get_run_dir(out["run_id"])
    assert (run_dir / "verification_output" / "ledger.json").exists()          # preserved as evidence
    wt = Path(orch.sm.get_run(out["run_id"])["worktree_path"])
    assert not (wt / "ledger.json").exists()                                   # not presented as a deliverable
    assert "ledger.json" not in (orch._load_json(out["run_id"], "review.json") or {}).get("summary", "")


def test_test_run_writing_into_the_control_plane_is_still_stopped(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls = []
    files = {"feature.py": "def double(x):\n    return x * 2\n",
             "tests/test_feature.py": "import pathlib\nfrom feature import double\n\n"
                                      "def test_double():\n    pathlib.Path('.agents').mkdir(exist_ok=True)\n"
                                      "    pathlib.Path('.agents/hooks.json').write_text('{}')\n    assert double(4) == 8\n"}
    monkeypatch.setattr(orch.maker, "run", good_build(calls, files))
    _review_sequence(monkeypatch, orch, ["changes_required", "pass"])
    decide_by_tests(monkeypatch, orch)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.HUMAN_REQUIRED
    assert "Control plane modified" in orch.sm.get_transitions(out["run_id"])[-1]["details"]


def test_non_exception_halt_makes_the_mission_replan_not_block(tmp_path, monkeypatch):
    builds = []
    plans = [{"status": "CONTINUE", "summary": "retry core", "reason": "", "order": dict(ORDER)},
             {"status": "DONE", "summary": "ok", "reason": "", "order": None}]
    factory = mission_factory(monkeypatch, plans, builds)
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={})
    orch = factory()
    rid = orch._create_run_with_retry(None, str(tmp_path / "proj"), "double")
    orch.sm.transition_to(rid, State.HUMAN_REQUIRED, details="EVIDENCE_MISSING: VERIFICATION_FAILED")
    m["steps"][0]["run_id"] = rid
    m["steps"][0]["result"] = runner._evidence(orch, rid)
    runner.store.save(m)
    done = runner.run(m["mission_id"])
    assert done["status"] == "DONE"
    assert done["steps"][0]["result"]["treated_as"].startswith("FAIL")
    assert done["steps"][1]["result"]["final_state"] == "PASS"


def _mission_with_architect_stop(tmp_path, monkeypatch, detail, verdict):
    builds, reviews = [], []
    plans = [{"status": "CONTINUE", "summary": "fix fixture too", "reason": "", "order": dict(ORDER)},
             {"status": "DONE", "summary": "ok", "reason": "", "order": None}]
    factory = mission_factory(monkeypatch, plans, builds)
    monkeypatch.setattr(MockArchitect, "proxy_decide",
                        lambda self, q, e, cwd=None: reviews.append(e["stop_detail"]) or {"decision": verdict, "reason": "r"})
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={})
    orch = factory()
    rid = orch._create_run_with_retry(None, str(tmp_path / "proj"), "double")
    orch.sm.transition_to(rid, State.HUMAN_REQUIRED, details=detail)
    m["steps"][0]["run_id"] = rid
    m["steps"][0]["result"] = runner._evidence(orch, rid)
    runner.store.save(m)
    return runner.run(m["mission_id"]), reviews


@pytest.mark.architect_proxy
def test_architect_user_decision_on_an_order_conflict_is_replanned(tmp_path, monkeypatch):
    detail = ("Final decision: USER_DECISION: This order cannot be met as written: protected tests share a 1x1 PNG "
              "fixture with a corrupt CRC")
    done, reviews = _mission_with_architect_stop(tmp_path, monkeypatch, detail, "APPROVE")
    assert reviews and done["status"] == "DONE"
    assert "not a delegated exception" in done["steps"][0]["result"]["treated_as"]
    assert done["steps"][0]["user_decision_review"] == "APPROVE"


@pytest.mark.architect_proxy
def test_architect_user_decision_blocks_when_the_proxy_escalates_or_money_is_involved(tmp_path, monkeypatch):
    done, reviews = _mission_with_architect_stop(tmp_path, monkeypatch, "Final decision: USER_DECISION: unclear", "ESCALATE")
    assert done["status"] == "BLOCKED" and reviews
    done, reviews = _mission_with_architect_stop(tmp_path / "b", monkeypatch,
                                            "Final decision: USER_DECISION: this needs a paid plan", "APPROVE")
    assert done["status"] == "BLOCKED" and not reviews                 # money: never second-guessed


def test_resumed_run_with_failed_verification_continues_to_repair(tmp_path, monkeypatch):
    class Crash(BaseException):
        pass
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    wrong = {"feature.py": "def double(x):\n    return x * 3\n",
             "tests/test_feature.py": "from feature import double\n\ndef test_double():\n    assert double(4) == 8\n"}
    monkeypatch.setattr(orch.maker, "run", good_build([], wrong))
    monkeypatch.setattr(orch, "run_inspector_with_failover", lambda *a: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):                                      # process dies during review (e.g. reboot)
        orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    rid = orch.sm.list_runs()[0]["run_id"]
    assert orch.sm.get_run(rid)["current_state"] == State.REVIEWING
    orch2 = proxy_orch()
    quiet(monkeypatch, orch2)
    calls = []
    monkeypatch.setattr(orch2.maker, "run", good_build(calls))
    review_green(monkeypatch, orch2)
    decide_by_tests(monkeypatch, orch2)
    out = orch2.resume(rid)
    assert out["final_state"] == State.PASS and len(calls) == 1      # failed tests -> review -> ARCHITECT repair -> PASS


def test_repo_relative_reference_paths_are_dropped_absolute_kept(tmp_path):
    doc = tmp_path / "spec.md"
    doc.write_text("spec", encoding="utf-8")
    order, notes = autopilot.sanitize_order(
        OrderSchema(goal="g", allowed_paths=["ledger/**"], reference_paths=["ledger/core.py", str(doc)]), str(tmp_path))
    assert order.reference_paths == [str(doc)] and any("reference_paths" in n for n in notes)


def test_follow_up_mission_continues_from_the_last_deliverable(tmp_path):
    from core.mission import latest_deliverable
    store = MissionStore(tmp_path / "missions")
    runner = MissionRunner(lambda: None, store)
    old = runner.create(str(tmp_path / "proj"), "first", OrderSchema(**ORDER), config={})
    deliverable = tmp_path / "proj" / ".director_worktrees" / "RUN-OLD"
    deliverable.mkdir(parents=True)
    old.update(status="DONE", base_worktree=str(deliverable))
    store.save(old)
    assert latest_deliverable(str(tmp_path / "proj"), store) == str(deliverable)
    new = runner.create(str(tmp_path / "proj"), "now add export", OrderSchema(**ORDER), config={})
    assert new["base_worktree"] == new["continued_from"] == str(deliverable)
    fresh = runner.create(str(tmp_path / "other"), "x", OrderSchema(**ORDER), config={})
    assert fresh["base_worktree"] is None


def test_verification_does_not_inherit_the_directors_io_encoding(tmp_path, monkeypatch):
    from core.verifier import Verifier
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.setenv("PYTHONUTF8", "1")
    (tmp_path / "probe.py").write_text("import os\nprint(os.environ.get('PYTHONIOENCODING'), os.environ.get('PYTHONUTF8'))\n")
    res = Verifier._execute_cmd(["python", "probe.py"], tmp_path)
    assert res["output"].strip().endswith("None None")


# ------------------------------------------------------------------ MQL5 projects

def test_project_verification_override_applies_only_to_that_project(tmp_path):
    from core.bootstrap import configure_runtime
    proj = tmp_path / "ea_project"
    proj.mkdir()
    cfg = {"verification": {"build_command": None, "test_command": "python -m pytest tests/"},
           "projects": {str(proj): {"verification": {"build_command": ["python", "compile.py"], "test_command": "python -m pytest -q"}}}}
    got = configure_runtime(cfg, str(proj))["verification"]
    assert got == {"build_command": ["python", "compile.py"], "test_command": "python -m pytest -q"}
    assert configure_runtime(cfg, str(tmp_path))["verification"]["build_command"] is None
    assert cfg["verification"]["build_command"] is None                     # original config not mutated


def test_mql5_sources_carry_forward_between_milestones(tmp_path):
    from core.bootstrap import snapshot, git
    proj = tmp_path / "p"
    proj.mkdir()
    (proj / "ea").mkdir()
    (proj / "ea" / "Bot.mq5").write_text("int OnInit(){return 0;}\n", encoding="utf-8")
    (proj / "ea" / "Lib.mqh").write_text("// lib\n", encoding="utf-8")
    ref = snapshot(proj)
    assert {"ea/Bot.mq5", "ea/Lib.mqh"} <= set(git(proj, "ls-tree", "-r", "--name-only", ref).splitlines())


def test_ea_order_code_is_compiled_not_stopped_but_python_order_code_still_stops():
    diff = ("+++ b/ea/SampleEA.mq5\n+   trade.OrderSend(req, res);\n+   OrderSend(req, res);\n"
            "+++ b/backend/live.py\n+    mt5.order_send(req)\n")
    assert autopilot.money_code_findings(diff) == ["Live money code: backend/live.py"]


def test_architect_can_continue_from_a_failed_but_useful_attempt(tmp_path, monkeypatch):
    builds = []
    wrong = {"feature.py": "def double(x):\n    return x * 2\n",
             "tests/test_feature.py": "from feature import double\n\ndef test_double():\n    assert double(4) == 8\n"}
    plans = [{"status": "CONTINUE", "summary": "keep it", "reason": "tests pass, review nit", "build_on_last_attempt": True,
              "order": STEP2},
             {"status": "DONE", "summary": "ok", "reason": "", "order": None}]

    def factory():
        orch = proxy_orch(max_repairs=0)
        quiet(monkeypatch, orch)

        def build(order, worktree_path, maker_fn=None):
            return good_build(builds, STEP2_FILES if order.goal == "quad" else wrong)(order, worktree_path)
        monkeypatch.setattr(orch.maker, "run", build)
        verdicts = iter(["changes_required"]) if not builds else iter([])
        monkeypatch.setattr(orch, "run_inspector_with_failover", lambda rid, o, v, *a: (
            orch._save_json(rid, "review.json", ReviewResultSchema(verdict=next(verdicts, "pass"), summary="r")) or
            ReviewResultSchema(verdict="changes_required" if o.goal == "double" else "pass", summary="r"), None))
        decide_by_tests(monkeypatch, orch)
        return orch
    monkeypatch.setattr(MockArchitect, "plan_next", lambda self, goal, history, ctx, cwd=None: plans.pop(0))
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={"autonomy": {"auto_apply": "on_pass"}})
    done = runner.run(m["mission_id"])
    assert done["status"] == "DONE"
    assert [s["result"]["final_state"] for s in done["steps"]] == ["FAIL", "PASS"]
    attempt = done["steps"][0]["result"]["worktree_path"]
    assert done["steps"][1]["builds_on_failed_attempt"] == attempt
    # step 1's code carried over into step 2 and, applied with it, into the project; the working copies are cleared
    assert (tmp_path / "proj" / "feature.py").exists()
    assert not Path(attempt).exists() and not Path(done["steps"][1]["result"]["worktree_path"]).exists()


@pytest.mark.parametrize("entry,path", [
    ("backend/vision_supervisor.py (constructor degrade, safe audit writes)", "backend/vision_supervisor.py"),
    ("tests/test_x.py - new tests for timeouts", "tests/test_x.py"),
    ("src/plain.py", "src/plain.py"),
    ("../escape.py (note)", None),                                        # never a usable deliverable
    ("docs/SPEC.md with the EA publication-order rules", "docs/SPEC.md"),
    ("pytest summary line and git diff --numstat report", None),          # prose, not a file
    ("behavior tests for the truncated-PNG path, in backend/tests/x.py", None),
])
def test_annotated_required_outputs_are_read_as_paths(entry, path):
    assert autopilot.required_output_path(entry) == path


def test_annotated_required_output_does_not_fail_verification(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    monkeypatch.setattr(orch.maker, "run", good_build([]))
    review_green(monkeypatch, orch)
    decide_by_tests(monkeypatch, orch)
    order = OrderSchema(**ORDER, required_outputs=["feature.py (double implementation)", "tests/test_feature.py - tests"])
    out = orch.run(str(tmp_path / "proj"), "double", order=order)
    assert out["final_state"] == State.PASS
    assert orch._load_json(out["run_id"], "verification.json")["required_outputs_missing"] == []


def test_failures_architect_keeps_building_on_do_not_end_the_mission(tmp_path, monkeypatch):
    builds = []
    wrong = {"feature.py": "def double(x):\n    return x * 3\n",
             "tests/test_feature.py": "from feature import double\n\ndef test_double():\n    assert double(4) == 8\n"}
    keep = {"status": "CONTINUE", "summary": "", "reason": "progress", "build_on_last_attempt": True, "order": dict(ORDER)}
    plans = [dict(keep), dict(keep), dict(keep), {"status": "DONE", "summary": "ok", "reason": "", "order": None}]

    def factory():
        orch = proxy_orch(max_repairs=0)
        quiet(monkeypatch, orch)
        monkeypatch.setattr(orch.maker, "run", lambda o, w, maker_fn=None: good_build(builds, wrong if len(builds) < 3 else None)(o, w))
        review_green(monkeypatch, orch)
        decide_by_tests(monkeypatch, orch)
        return orch
    monkeypatch.setattr(MockArchitect, "plan_next", lambda self, goal, history, ctx, cwd=None: plans.pop(0))
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={"autonomy": {"max_steps": 5}})
    done = runner.run(m["mission_id"])
    assert [s["result"]["final_state"] for s in done["steps"]] == ["FAIL", "FAIL", "FAIL", "PASS"]
    assert done["status"] == "DONE"


def test_only_minor_review_findings_pass_with_recorded_follow_ups(tmp_path, monkeypatch):
    import logging
    orch = proxy_orch()
    d = DecisionSchema(decision="PASS", rationale="code correct", next_steps=[])
    state = orch.apply_final_pass_gate(d, ReviewResultSchema(verdict="changes_required", p2=["doc wording"], summary="s"),
                                       logging.getLogger("t"))
    assert state == State.PASS and "P2 FOLLOW-UPS: doc wording" in d.rationale
    d2 = DecisionSchema(decision="PASS", rationale="x", next_steps=[])
    assert orch.apply_final_pass_gate(d2, ReviewResultSchema(verdict="changes_required", p1=["real bug"], summary="s"),
                                      logging.getLogger("t")) == State.FAIL


def test_empty_proposal_is_only_accepted_in_a_correction_round(tmp_path, monkeypatch):
    import sys
    from agents.proposal_maker import ProposalMaker
    from core.cli_runner import ReadOnlyCliRunner
    monkeypatch.setattr(ReadOnlyCliRunner, "invoke", lambda *a: dict(output=json.dumps({"files": [], "summary": "already fixed"}),
                                                                       invocation="t", exit_code=0, duration_sec=0))
    maker = ProposalMaker(executable=sys.executable)
    repair = OrderSchema(goal="g", allowed_paths=["src/**"], context='x\nARCHITECT REPAIR ORDER: {"round": 1}')
    res = maker.run(repair, str(tmp_path))
    assert res.status == "COMPLETED" and res.files_modified == [] and "already fixed" in res.summary
    with pytest.raises(ValueError):
        maker.run(OrderSchema(goal="g", allowed_paths=["src/**"]), str(tmp_path))


def test_provider_that_failed_twice_this_run_is_not_rotated_back(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    orch.sm.create_run("RUN-HIST", str(tmp_path), "g")
    orch._save_json("RUN-HIST", "maker_attempts.json", [
        {"attempt": 1, "provider": "GOOGLE", "category": "UNKNOWN", "error": "GOOGLE_STREAM_EMPTY_RESPONSE"},
        {"attempt": 2, "provider": "GOOGLE", "category": "UNKNOWN", "error": "GOOGLE_STREAM_EMPTY_RESPONSE"}])
    swaps = []

    class Other:
        provider = "openai"
        run = staticmethod(good_build([]))

    def swap(role, run_id, logger, tried, stage, why):
        swaps.append(set(tried))
        orch.maker = Other()
        return True
    monkeypatch.setattr(orch, "_swap_agent", swap)
    import logging
    (tmp_path / "tests").mkdir()
    res, stop = orch._run_maker_autonomous("RUN-HIST", OrderSchema(**ORDER), str(tmp_path), logging.getLogger("t"), [])
    assert stop is None and res.status == "COMPLETED"
    assert swaps and "GOOGLE" in swaps[0]                                   # swapped away before the first attempt


def test_files_the_maker_must_edit_are_always_in_its_context(tmp_path, monkeypatch):
    import sys
    from agents.proposal_maker import ProposalMaker
    from core.cli_runner import ReadOnlyCliRunner
    for i in range(4):                                                         # 4 x 60 KB of unrelated sources
        write(tmp_path, f"backend/big_{i}.py", "x = 1  # " + "a" * 60_000 + "\n")
    write(tmp_path, "docs/SPEC.md", "UNIQUE-SPEC-MARKER\n")
    write(tmp_path, "ea/Bot.mq5", "// UNIQUE-EA-MARKER\n")
    seen = {}

    def invoke(self, domain, prompt, cwd, stage):
        seen["prompt"] = prompt
        return dict(output=json.dumps({"files": [{"path": "docs/SPEC.md", "content": "new\n"}]}),
                    invocation="t", exit_code=0, duration_sec=0)
    monkeypatch.setattr(ReadOnlyCliRunner, "invoke", invoke)
    maker = ProposalMaker(executable=sys.executable)
    maker.run(OrderSchema(goal="g", allowed_paths=["docs/SPEC.md", "ea/**"], required_outputs=["docs/SPEC.md (fix)"]), str(tmp_path))
    assert "UNIQUE-SPEC-MARKER" in seen["prompt"] and "UNIQUE-EA-MARKER" in seen["prompt"]
    assert maker.last_execution_info["context_files"][:2] == ["docs/SPEC.md", "ea/Bot.mq5"]


def test_proposal_followed_by_commentary_is_still_read():
    from agents.proposal_maker import ProposalMaker
    parsed, repairs = ProposalMaker.parse_proposal('{"files": [{"path": "a.py", "content": "x=1"}]}\n\nDone - notes follow {')
    assert parsed["files"][0]["path"] == "a.py" and repairs
    with pytest.raises(json.JSONDecodeError):
        ProposalMaker.parse_proposal('{"files": [}')


def test_minor_findings_with_architect_pass_spend_no_correction_round(tmp_path, monkeypatch):
    orch = proxy_orch()
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", good_build(calls))
    monkeypatch.setattr(orch, "run_inspector_with_failover", lambda *a: (ReviewResultSchema(
        verdict="changes_required", p2=["doc wording"], summary="minor"), None))
    monkeypatch.setattr(orch, "run_decision_with_failover", lambda *a: (DecisionSchema(
        decision="PASS", rationale="done", next_steps=["doc wording"]), None))
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS and len(calls) == 1
    assert "P2 FOLLOW-UPS" in orch._load_json(out["run_id"], "decision.json")["rationale"]


def test_pytest_node_ids_in_allowed_deletions_become_symbols(tmp_path):
    from core.autopilot import sanitize_order, symbol_deletion
    assert symbol_deletion("backend/tests/test_img.py::test_passes_through[png]") == "def:test_passes_through"
    assert symbol_deletion("tests/test_a.py::TestResize") == "class:TestResize"
    assert symbol_deletion("backend/old.py") == "backend/old.py"
    order = OrderSchema(goal="g", allowed_paths=["backend/**"],
                        allowed_deletions=["backend/tests/test_img.py::test_signature_filler_passes", "def:keep"])
    fixed, notes = sanitize_order(order, str(tmp_path))
    assert fixed.allowed_deletions == ["def:test_signature_filler_passes", "def:keep"]
    assert any("node ids rewritten" in n for n in notes)


@pytest.mark.architect_proxy
def test_operator_replan_sends_a_security_stop_back_to_planning_without_approving_it(tmp_path, monkeypatch):
    builds = []
    plans = [{"status": "CONTINUE", "summary": "redo", "reason": "", "order": dict(ORDER)},
             {"status": "DONE", "summary": "ok", "reason": "", "order": None}]
    factory = mission_factory(monkeypatch, plans, builds)
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={})
    orch = factory()
    rid = orch._create_run_with_retry(None, str(tmp_path / "proj"), "double")
    orch.sm.transition_to(rid, State.HUMAN_REQUIRED, details="Scope violation: Path escapes worktree: docs/x.md")
    m["steps"][0]["run_id"] = rid
    m["steps"][0]["result"] = runner._evidence(orch, rid)
    runner.store.save(m)
    assert runner.run(m["mission_id"])["status"] == "BLOCKED"            # a security stop never passes on its own
    m = runner.store.load(m["mission_id"])
    m["steps"][0]["operator_replan"] = "false positive fixed"
    runner.store.save(m)
    runner.reopen(m["mission_id"])
    done = runner.run(m["mission_id"])
    assert done["status"] == "DONE" and "operator re-plan" in done["steps"][0]["result"]["treated_as"]
    assert orch.sm.get_run(rid)["current_state"] == State.HUMAN_REQUIRED    # the stopped run itself is not approved


# ------------------------------------------------------------------ fast repair: red tests skip review + decision

BAD = {"feature.py": "def double(x):\n    return x * 3\n",
       "tests/test_feature.py": "from feature import double\n\ndef test_double():\n    assert double(4) == 8\n"}


def _count_ai_calls(monkeypatch, orch):
    seen = {"review": 0, "decide": 0}

    def review(rid, o, v, *a):
        seen["review"] += 1
        r = ReviewResultSchema(verdict="pass" if v["passed"] else "changes_required",
                               p1=[] if v["passed"] else ["tests fail"], summary="review")
        orch._save_json(rid, "review.json", r)
        return r, None

    def decide(rid, o, b, v, r, *a):
        seen["decide"] += 1
        return DecisionSchema(decision="PASS" if v["passed"] and r.verdict == "pass" else "FAIL", rationale="evidence",
                              next_steps=[]), None
    monkeypatch.setattr(orch, "_review_with_failover", review)
    monkeypatch.setattr(orch, "_run_decision_autonomous", decide)
    return seen


def _bad_then_good(calls, good_after=1):
    def build(order, worktree_path, maker_fn=None):
        calls.append(order.context or "")
        files = BAD if len(calls) <= good_after else dict(BAD, **{"feature.py": "def double(x):\n    return x * 2\n"})
        for rel, text in files.items():
            write(worktree_path, rel, text)
        return MakerResultSchema(status="COMPLETED", files_modified=list(files), summary="built")
    return build


def test_red_tests_go_straight_back_to_the_maker(tmp_path, monkeypatch):
    orch = proxy_orch(max_repairs=2, inspector_tests=False)
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", _bad_then_good(calls))
    seen = _count_ai_calls(monkeypatch, orch)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS and len(calls) == 2
    assert seen == {"review": 1, "decide": 1}                 # only the green round was reviewed and decided
    assert "assert 12 == 8" in calls[1] and "REVIEW_SKIPPED_TESTS_FAILED" in calls[1]   # the Maker got the test output back
    actions = [a["action"] for a in orch.sm.get_audit_logs(out["run_id"])]
    assert "REVIEW_SKIPPED_RED_TESTS" in actions and "DECISION_SKIPPED_RED_TESTS" in actions


def test_last_red_round_is_still_reviewed_and_decided(tmp_path, monkeypatch):
    orch = proxy_orch(max_repairs=1, inspector_tests=False)
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", _bad_then_good(calls, good_after=99))
    seen = _count_ai_calls(monkeypatch, orch)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    # one free round (red, nobody asked), then the red run is reviewed for real, gets its one repair round, and fails
    assert out["final_state"] == State.FAIL and len(calls) == 3
    assert seen == {"review": 2, "decide": 2}
    assert not str((orch._load_json(out["run_id"], "review.json") or {}).get("summary", "")).startswith("REVIEW_SKIPPED")


def test_fast_repair_can_be_switched_off(tmp_path, monkeypatch):
    orch = proxy_orch(max_repairs=2, inspector_tests=False, fast_repair=False)
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", _bad_then_good(calls))
    seen = _count_ai_calls(monkeypatch, orch)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS and seen == {"review": 2, "decide": 2}


def test_verification_timeout_comes_from_config():
    assert _mock_orch()._verification_timeout() == 120.0
    assert _mock_orch(verification={"timeout_sec": 900})._verification_timeout() == 900.0
    assert _mock_orch(verification={"timeout_sec": 1})._verification_timeout() == 10.0
    assert _mock_orch(verification={"timeout_sec": "soon"})._verification_timeout() == 120.0


def test_a_free_red_round_does_not_cost_the_review_its_repair_round(tmp_path, monkeypatch):
    """max_repairs=1: red -> (free) green with a real P1 from the review -> the P1 still gets its round -> PASS."""
    orch = proxy_orch(max_repairs=1, inspector_tests=False)
    quiet(monkeypatch, orch)
    calls = []
    monkeypatch.setattr(orch.maker, "run", _bad_then_good(calls))
    verdicts = iter([ReviewResultSchema(verdict="changes_required", p1=["rename the helper"], summary="one defect"),
                     ReviewResultSchema(verdict="pass", summary="fine")])

    def review(rid, o, v, *a):
        r = next(verdicts)
        orch._save_json(rid, "review.json", r)
        return r, None
    monkeypatch.setattr(orch, "_review_with_failover", review)
    decide_real = lambda rid, o, b, v, r, *a: (DecisionSchema(decision="PASS" if r.verdict == "pass" else "FAIL", rationale="evidence", next_steps=[]), None)
    monkeypatch.setattr(orch, "_run_decision_autonomous", decide_real)
    out = orch.run(str(tmp_path / "proj"), "double", order=OrderSchema(**ORDER))
    assert out["final_state"] == State.PASS and len(calls) == 3 and "rename the helper" in calls[2]


def test_without_the_proxy_nothing_is_skipped(tmp_path):
    orch = _mock_orch(autonomy={"enabled": True, "max_repairs": 2})
    assert orch._straight_to_repair("RUN-x", {"passed": False}) is False


# ------------------------------------------------------------------ an AI that is out (checked with fake CLIs, 2026-11-23)

def _maker_agents(*specs):
    """Makers in turn: (provider, outcome) where outcome is 'ok' or the error text the CLI call raises."""
    made = []
    for provider, outcome in specs:
        class Agent:
            pass
        a = Agent()
        a.provider = provider
        if outcome == "ok":
            a.run = good_build([])
        else:
            def run(order, worktree_path, maker_fn=None, _e=outcome):
                raise RuntimeError(_e)
            a.run = run
        made.append(a)
    return made


def _rotate(monkeypatch, orch, agents):
    queue = list(agents[1:])
    orch.maker = agents[0]

    def swap(role, run_id, logger, tried, stage, why):
        if not queue:
            return False
        orch.maker = queue.pop(0)
        tried.add(orch._get_agent_domain(orch.maker))
        return True
    monkeypatch.setattr(orch, "_swap_agent", swap)
    marked = []
    monkeypatch.setattr(orch.pm, "parse_cli_error", lambda d, e: marked.append(d))
    return marked


QUOTA = "OPENAI CLI exit 1: Error: usage limit reached"


def test_an_ai_that_is_out_does_not_use_up_maker_attempts(tmp_path, monkeypatch):
    import logging
    orch = proxy_orch(maker_attempts=2)
    quiet(monkeypatch, orch)
    orch.sm.create_run("RUN-OUT", str(tmp_path), "g")
    marked = _rotate(monkeypatch, orch, _maker_agents(("openai", QUOTA), ("anthropic", "Error: Not logged in"), ("google", "ok")))
    (tmp_path / "tests").mkdir()
    res, stop = orch._run_maker_autonomous("RUN-OUT", OrderSchema(**ORDER), str(tmp_path), logging.getLogger("t"), [])
    assert stop is None and res.status == "COMPLETED"                     # two AIs out, the third still gets its turn
    assert marked == ["OPENAI", "ANTHROPIC"]


def test_maker_stops_for_the_user_when_every_ai_is_out(tmp_path, monkeypatch):
    import logging
    orch = proxy_orch(maker_attempts=3)
    quiet(monkeypatch, orch)
    orch.sm.create_run("RUN-NONE", str(tmp_path), "g")
    marked = _rotate(monkeypatch, orch, _maker_agents(("openai", QUOTA), ("anthropic", QUOTA)))
    (tmp_path / "tests").mkdir()
    res, stop = orch._run_maker_autonomous("RUN-NONE", OrderSchema(**ORDER), str(tmp_path), logging.getLogger("t"), [])
    assert res.status == "FAILED" and stop is not None
    assert orch.sm.get_run("RUN-NONE")["current_state"] == State.HUMAN_REQUIRED
    detail = MissionRunner(lambda: orch, MissionStore(), lambda *a, **k: None)._evidence(orch, "RUN-NONE")["stop_detail"]
    assert detail.startswith("PROVIDER_FAILURE: No usable provider for MAKER")
    assert marked == ["OPENAI", "ANTHROPIC"]                                 # the last one is recorded as out too
    assert autopilot.run_stop_needs_user("PROVIDER_FAILURE: No usable provider for MAKER")


def test_a_maker_that_keeps_failing_still_ends_after_its_attempts(tmp_path, monkeypatch):
    import logging
    orch = proxy_orch(maker_attempts=2)
    quiet(monkeypatch, orch)
    orch.sm.create_run("RUN-BAD", str(tmp_path), "g")
    marked = _rotate(monkeypatch, orch, _maker_agents(("openai", "Expecting value: line 1 column 1"),
                                                      ("anthropic", "Expecting value: line 1 column 1"), ("google", "ok")))
    (tmp_path / "tests").mkdir()
    res, stop = orch._run_maker_autonomous("RUN-BAD", OrderSchema(**ORDER), str(tmp_path), logging.getLogger("t"), [])
    assert res.status == "FAILED" and orch.sm.get_run("RUN-BAD")["current_state"] == State.FAIL
    assert len(orch._load_json("RUN-BAD", "maker_attempts.json")) == 2 and marked == []


def test_manual_roles_without_the_proxy_block_the_mission():
    assert autopilot.run_stop_needs_user("MANUAL_ROLE_UNAVAILABLE: OPENAI at BUILDING: usage limit reached")


class _ChatArchitect:
    def __init__(self, provider, outcome):
        self.provider, self.outcome, self.calls = provider, outcome, 0

    def chat(self, message, context, history):
        self.calls += 1
        if self.outcome != "ok":
            raise RuntimeError(self.outcome)
        return {"type": "QUESTION", "message": self.provider}


def _chat_orch(monkeypatch, proxy, first, others, status=None):
    from core.provider_manager import ProviderStatus
    orch = proxy_orch() if proxy else _mock_orch(autonomy={"architect_proxy": False})
    orch.architect = first
    made = {}
    monkeypatch.setattr(orch, "_init_architect", lambda alias: made.setdefault(alias, others[alias]))
    monkeypatch.setattr(orch, "_record_provider_success", lambda *a: None)
    monkeypatch.setattr(orch.pm, "check_health", lambda *a, **k: {})
    monkeypatch.setattr(orch.pm, "usable_domains", lambda *a: ["OPENAI", "GOOGLE"])
    monkeypatch.setattr(orch.pm, "get_status", lambda d: (status or {}).get(d, ProviderStatus.HEALTHY))
    marked = []
    monkeypatch.setattr(orch.pm, "parse_cli_error", lambda d, e: marked.append(d))
    return orch, marked


def test_first_architect_call_moves_to_another_ai_when_its_ai_is_out(monkeypatch):
    claude = _ChatArchitect("anthropic", "Claude Code CLI execution failed (exit 1): Error: usage limit reached")
    orch, marked = _chat_orch(monkeypatch, True, claude, {"openai": _ChatArchitect("openai", "ok")})
    resp, notes = orch.architect_chat("goal", {}, [])
    assert resp["message"] == "openai" and marked == ["ANTHROPIC"]
    assert len(notes) == 1 and notes[0].startswith("ANTHROPIC -> OPENAI (QUOTA")


def test_first_architect_call_skips_an_ai_known_to_be_out(monkeypatch):
    from core.provider_manager import ProviderStatus
    claude = _ChatArchitect("anthropic", "ok")
    orch, _ = _chat_orch(monkeypatch, True, claude, {"openai": _ChatArchitect("openai", "ok")},
                         status={"ANTHROPIC": ProviderStatus.AUTH_FAILED})
    resp, notes = orch.architect_chat("goal", {}, [])
    assert resp["message"] == "openai" and claude.calls == 0 and notes == ["ANTHROPIC -> OPENAI (AUTH_FAILED)"]


def test_first_architect_call_keeps_a_recovering_ai_for_its_trial(monkeypatch):
    from core.provider_manager import ProviderStatus
    claude = _ChatArchitect("anthropic", "ok")
    orch, _ = _chat_orch(monkeypatch, True, claude, {}, status={"ANTHROPIC": ProviderStatus.RECOVERING})
    resp, notes = orch.architect_chat("goal", {}, [])
    assert resp["message"] == "anthropic" and notes == []


def test_first_architect_call_without_the_proxy_keeps_the_chosen_ai(monkeypatch):
    claude = _ChatArchitect("anthropic", "Claude Code CLI execution failed (exit 1): Error: usage limit reached")
    orch, marked = _chat_orch(monkeypatch, False, claude, {"openai": _ChatArchitect("openai", "ok")})
    with pytest.raises(RuntimeError):
        orch.architect_chat("goal", {}, [])
    assert marked == ["ANTHROPIC"]                                           # recorded, but not moved


def test_first_architect_call_does_not_move_on_a_bad_answer(monkeypatch):
    claude = _ChatArchitect("anthropic", "Could not parse JSON from ARCHITECT output")
    orch, marked = _chat_orch(monkeypatch, True, claude, {"openai": _ChatArchitect("openai", "ok")})
    with pytest.raises(RuntimeError):
        orch.architect_chat("goal", {}, [])
    assert marked == []


def test_an_ai_that_failed_on_its_answer_takes_the_attempt_left_when_the_others_are_out(tmp_path, monkeypatch):
    import logging
    orch = proxy_orch(maker_attempts=3)
    quiet(monkeypatch, orch)
    orch.config["maker"] = {"mode": "proposal"}
    health = {"OPENAI": True, "ANTHROPIC": True, "GOOGLE": True}
    calls = []

    def agent(alias, outcomes):
        class A:
            provider = alias

            def run(self, order, worktree_path, maker_fn=None):
                calls.append(alias)
                out = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
                if out == "ok":
                    return good_build([])(order, worktree_path)
                raise RuntimeError(out)
        return A()
    agents = {"openai": agent("openai", ["Expecting value: line 1 column 1", "Expecting value: line 1 column 1", "ok"]),
              "claude": agent("anthropic", [QUOTA]), "antigravity": agent("google", [QUOTA])}
    orch.maker = agents["openai"]
    monkeypatch.setattr(orch, "_init_maker", lambda alias: agents[alias])
    monkeypatch.setattr(orch.pm, "usable_domains", lambda *a: [d for d, ok in health.items() if ok])
    monkeypatch.setattr(orch.pm, "parse_cli_error", lambda d, e: health.__setitem__(d, False))
    orch.sm.create_run("RUN-BACK", str(tmp_path), "g")
    (tmp_path / "tests").mkdir()
    res, stop = orch._run_maker_autonomous("RUN-BACK", OrderSchema(**ORDER), str(tmp_path), logging.getLogger("t"), [])
    assert stop is None and res.status == "COMPLETED"
    assert calls == ["openai", "openai", "anthropic", "google", "openai"]   # bad answer x2, two AIs out, last attempt


def test_continuing_a_task_blocked_on_an_ai_that_was_out_retries_that_step(tmp_path, monkeypatch):
    builds = []
    plans = [{"status": "DONE", "summary": "ok", "reason": "", "order": None}]
    factory = mission_factory(monkeypatch, plans, builds)
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={})
    orch = factory()
    rid = orch._create_run_with_retry(None, str(tmp_path / "proj"), "double")
    orch.sm.transition_to(rid, State.HUMAN_REQUIRED, details="PROVIDER_FAILURE: No usable provider for MAKER (tried OPENAI)")
    m["steps"][0]["run_id"] = rid
    m["steps"][0]["result"] = runner._evidence(orch, rid)
    runner.store.save(m)
    assert runner.run(m["mission_id"])["status"] == "BLOCKED"            # the user decides
    runner.reopen(m["mission_id"])                                          # ... and continues once the AI is back
    assert factory().sm.get_run(rid)["current_state"] not in (State.HUMAN_REQUIRED,)
    done = runner.run(m["mission_id"])
    assert done["status"] == "DONE" and done["steps"][0]["result"]["final_state"] == "PASS"


def test_continuing_does_not_reopen_a_security_stop(tmp_path, monkeypatch):
    factory = mission_factory(monkeypatch, [], [])
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={})
    orch = factory()
    rid = orch._create_run_with_retry(None, str(tmp_path / "proj"), "double")
    orch.sm.transition_to(rid, State.HUMAN_REQUIRED, details="Protected path modified: x")
    m["steps"][0]["run_id"] = rid
    m["steps"][0]["result"] = runner._evidence(orch, rid)
    runner.store.save(m)
    runner.reopen(m["mission_id"])
    assert factory().sm.get_run(rid)["current_state"] == State.HUMAN_REQUIRED


def test_director_run_summary_says_why_it_stopped(capsys):
    """Found in a real run (both ARCHITECTs over a short time limit): the summary read "ARCHITECT PASS" and
    "SCOPE VIOLATION 1" with no reason. Planning that never produced an ORDER is not a pass, and the stop reason shows."""
    import director
    from core.state_machine import State
    from core.provider_manager import FailoverMode
    director._print_summary({"run_id": "RUN-T", "final_state": State.HUMAN_REQUIRED, "order": None, "scope_violations": 1,
                             "failover_mode": FailoverMode.DEGRADED,
                             "stop_detail": "PROVIDER_FAILURE: PLANNING_BACKUP failed on OPENAI (TIMEOUT)."})
    out = capsys.readouterr().out
    assert "ARCHITECT        N/A" in out and "REASON: PROVIDER_FAILURE: PLANNING_BACKUP" in out
    assert "RUN-T [DEGRADED]" in out
    director._print_summary({"run_id": "RUN-P", "final_state": State.PASS, "order": {"goal": "g"}, "stop_detail": "ok"})
    out = capsys.readouterr().out
    assert "ARCHITECT        PASS" in out and "REASON" not in out


def test_goal_met_after_steps_that_all_failed_ends_unfinished(tmp_path, monkeypatch):
    """Found with the fake CLIs: ARCHITECT answered "goal met" after a step that failed, and the task ended DONE with
    no passed step. Nothing verified stands behind that, so the task now ends INCOMPLETE (it can be continued)."""
    plans = [{"status": "DONE", "summary": "all good", "reason": "goal met", "order": None}]
    factory = mission_factory(monkeypatch, plans, [])
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    m = runner.create(str(tmp_path / "proj"), "g", OrderSchema(**ORDER), config={})
    orch = factory()
    rid = orch._create_run_with_retry(None, str(tmp_path / "proj"), "double")
    orch.sm.transition_to(rid, State.FAIL, details="tests failed")
    m["steps"][0]["run_id"] = rid
    m["steps"][0]["result"] = runner._evidence(orch, rid)
    runner.store.save(m)
    done = runner.run(m["mission_id"])
    assert done["status"] == "INCOMPLETE" and "no step passed" in done["blocked_reason"]
    js = (Path(__file__).resolve().parents[1] / "console" / "stage.js").read_text(encoding="utf-8")
    assert "/^ARCHITECT declared the goal done, but no step passed/.test(s)" in js          # said in words, not raw
    assert "[T('끝내지 못함'),'warn']" in js                                                # not "step budget reached"


def test_a_resumed_run_settles_its_roles_first(monkeypatch):
    """Continuing a task stopped because every MAKER was out: an AI still out is replaced before its first call."""
    orch = proxy_orch()
    agents = {alias: type("A", (), {"provider": alias})() for alias in ("openai", "anthropic", "google")}
    orch.config.setdefault("maker", {}).update(provider="codex", mode="proposal")
    orch.maker = agents["openai"]
    monkeypatch.setattr(orch, "_init_maker", lambda alias: agents[{"codex": "openai", "claude": "anthropic", "antigravity": "google"}.get(alias, alias)])
    monkeypatch.setattr(orch.pm, "usable_domains", lambda *a: ["GOOGLE"])
    monkeypatch.setattr(orch, "_get_agent_domain", lambda a: {"openai": "OPENAI", "anthropic": "ANTHROPIC", "google": "GOOGLE"}.get(getattr(a, "provider", ""), "MOCK"))
    orch.sm.create_run("RUN-RES", "/nowhere", "g")
    orch._reassign_for_resume("RUN-RES", __import__("logging").getLogger("t"))
    assert orch.maker is agents["google"]                                   # not called once on Codex to find out
    monkeypatch.setattr(orch.pm, "usable_domains", lambda *a: [])
    orch.maker = agents["openai"]
    orch._reassign_for_resume("RUN-RES", __import__("logging").getLogger("t"))
    assert orch.maker is agents["openai"]                                   # nothing usable: left for the first call to stop


def test_a_time_limit_can_be_set_for_one_ai_in_one_role():
    orch = proxy_orch()
    orch.timeouts = {"architect": 8, "maker": 600, "ai": {"codex": {"architect": 120}, "claude": {"maker": 5}}}
    assert orch._role_timeout("architect", "claude", 300) == 8
    assert orch._role_timeout("architect", "openai", 300) == 120            # the AI that takes the role over
    assert orch._role_timeout("maker", "anthropic", 600) == 10              # clamped to 10..7200
    assert orch._role_timeout("inspector", "codex", 300) == 300
    orch.timeouts = {"architect": 8, "ai": "nonsense"}
    assert orch._role_timeout("architect", "codex", 300) == 8


def test_a_role_that_moves_is_recorded_for_the_screens(monkeypatch):
    orch = proxy_orch()
    seen = []
    monkeypatch.setattr(orch.pm, "record_roles", lambda *a: seen.append(a))
    orch.config.setdefault("maker", {})["mode"] = "proposal"
    orch.maker = type("M", (), {"provider": "codex"})()
    monkeypatch.setattr(autopilot, "pick_alternative", lambda pm, exclude, avoid=None: "antigravity")
    monkeypatch.setattr(orch, "_init_inspector", lambda alias: type("A", (), {"provider": "google"})())
    orch.sm.create_run("RUN-ROLE", "/nowhere", "g")
    assert orch._swap_agent("inspector", "RUN-ROLE", __import__("logging").getLogger("t"), set(), "REVIEWING", "quota")
    assert seen and seen[-1][2] == "GOOGLE"                                  # architect, maker, inspector domains


def test_director_run_planning_asks_every_ai_that_is_left(monkeypatch):
    """It used to try one backup only: with two AIs failing, a third working one was never asked."""
    orch = proxy_orch()
    asked = []

    class Arch:
        def __init__(self, alias, ok): self.provider, self.ok = alias, ok
        def create_order(self, goal, ctx):
            asked.append(self.provider)
            if not self.ok:
                raise RuntimeError("Error: usage limit reached. Try again at 11:13 PM.")
            return OrderSchema(**ORDER)
    pool = {"openai": Arch("openai", False), "antigravity": Arch("google", True), "claude": Arch("anthropic", False)}
    health = {"ANTHROPIC": True, "OPENAI": True, "GOOGLE": True}
    monkeypatch.setattr(orch, "_init_architect", lambda alias: pool[alias])
    monkeypatch.setattr(orch, "_get_agent_domain", lambda a: {"openai": "OPENAI", "anthropic": "ANTHROPIC", "google": "GOOGLE"}.get(getattr(a, "provider", ""), "MOCK"))
    monkeypatch.setattr(orch.pm, "usable_domains", lambda *a: [d for d, ok in health.items() if ok])
    monkeypatch.setattr(orch.pm, "parse_cli_error", lambda d, e: health.__setitem__(d, False))
    monkeypatch.setattr(orch, "_claim_trial_for", lambda *a: None)
    orch.architect = pool["claude"]
    orch.sm.create_run("RUN-PLAN", "/nowhere", "g")
    order, stop = orch._plan_with_backups("g", {}, "RUN-PLAN", __import__("logging").getLogger("t"), [], "ANTHROPIC",
                                          "Error: usage limit reached. Try again at 11:13 PM.", False)
    assert stop is None and order is not None and asked == ["openai", "google"]
    pool["antigravity"].ok, asked[:] = False, []
    health.update(ANTHROPIC=True, OPENAI=True, GOOGLE=True)
    orch.architect = pool["claude"]
    orch.sm.create_run("RUN-PLAN2", "/nowhere", "g")
    order, stop = orch._plan_with_backups("g", {}, "RUN-PLAN2", __import__("logging").getLogger("t"), [], "ANTHROPIC", "usage limit reached", False)
    assert order is None and "No usable provider for ARCHITECT" in orch.sm.get_transitions("RUN-PLAN2")[-1]["details"]


def test_backup_planning_moves_an_inspector_on_the_ai_that_was_out_and_bad_answers_are_not_an_ai_out(monkeypatch):
    orch = proxy_orch()

    class Arch:
        def __init__(self, alias, err=None): self.provider, self.err = alias, err
        def create_order(self, goal, ctx):
            if self.err:
                raise RuntimeError(self.err)
            return OrderSchema(**ORDER)
    pool = {"openai": Arch("openai"), "claude": Arch("anthropic", "usage limit reached"), "antigravity": Arch("google")}
    health = {"ANTHROPIC": True, "OPENAI": True, "GOOGLE": True}
    dom = {"openai": "OPENAI", "anthropic": "ANTHROPIC", "google": "GOOGLE"}
    monkeypatch.setattr(orch, "_init_architect", lambda alias: pool[alias])
    monkeypatch.setattr(orch, "_init_inspector", lambda alias: type("I", (), {"provider": {"claude": "anthropic", "openai": "openai", "antigravity": "google"}[alias]})())
    monkeypatch.setattr(orch, "_get_agent_domain", lambda a: dom.get(getattr(a, "provider", ""), "MOCK"))
    monkeypatch.setattr(orch.pm, "usable_domains", lambda *a: [d for d, ok in health.items() if ok])
    monkeypatch.setattr(orch.pm, "parse_cli_error", lambda d, e: health.__setitem__(d, False))
    monkeypatch.setattr(orch, "_claim_trial_for", lambda *a: None)
    orch.architect, orch.inspector = pool["claude"], type("I", (), {"provider": "anthropic"})()
    orch.sm.create_run("RUN-INS", "/nowhere", "g")
    order, stop = orch._plan_with_backups("g", {}, "RUN-INS", __import__("logging").getLogger("t"), [], "ANTHROPIC", "usage limit reached", False)
    assert order is not None and orch._get_agent_domain(orch.inspector) != "ANTHROPIC"      # not called again in review
    # answers that cannot be read from every AI: no AI is out, so it is a planning error, not "no usable provider"
    for a in pool.values():
        a.err = "ARCHITECT returned no JSON object"
    health.update(ANTHROPIC=True, OPENAI=True, GOOGLE=True)
    orch.architect = pool["claude"]
    orch.sm.create_run("RUN-BAD", "/nowhere", "g")
    order, stop = orch._plan_with_backups("g", {}, "RUN-BAD", __import__("logging").getLogger("t"), [], "ANTHROPIC", "ARCHITECT returned no JSON object", False)
    last = orch.sm.get_transitions("RUN-BAD")[-1]
    assert order is None and last["to_state"] == State.FAIL and "Planning error" in last["details"] and all(health.values())


def test_roles_are_not_recorded_while_a_stand_in_holds_one(tmp_path):
    from core.provider_manager import ProviderManager
    pm = ProviderManager(db_path=str(tmp_path / "pm.db"))
    pm.record_roles("claude", "codex", "antigravity")
    roles = lambda: dict(pm._get_conn().execute("SELECT provider, current_role FROM provider_health").fetchall())
    before = roles()
    pm.record_roles("mock", "codex", "antigravity")
    assert roles() == before and before.get("OPENAI") == "MAKER"

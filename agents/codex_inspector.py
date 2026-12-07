import os
import sys
import json
import re
import time
import shutil
import subprocess
import logging
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Optional

from core.env_utils import resolve_cli, get_sanitized_env
from core.process_runner import ProcessTreeRunner
from schemas.order import OrderSchema
from schemas.review_result import ReviewResultSchema
from schemas.provenance import AgentProvenanceRecord
from core.evidence_rules import INSPECTOR_RULE

class CodexInspector:
    """
    OpenAI Codex CLI Inspector using ProcessTreeRunner.
    Direct API calls and PAYG API keys are strictly forbidden.
    """
    provider: str = "openai"
    agent_family: str = "codex"

    def __init__(
        self,
        provider: str = "openai",
        model: str = "codex-cli",
        executable: Optional[str] = None,
        timeout: int = 300,
        no_progress_timeout: int = 180,
        heartbeat_interval: int = 30,
        **kwargs
    ):
        self.provider = provider or "openai"
        self.model = model
        self.timeout = timeout
        self.no_progress_timeout = no_progress_timeout
        self.heartbeat_interval = heartbeat_interval
        
        # Discover executable strictly from config -> env -> resolve_cli("codex")
        self.executable = executable or os.environ.get("CODEX_BIN") or resolve_cli("codex")
        if self.executable:
            self.executable = str(Path(self.executable).resolve())

        self.logger = logging.getLogger("director.codex_inspector")
        self.last_execution_info = {}

    def get_version(self) -> str:
        if not self.executable or not Path(self.executable).exists():
            return "unknown"
        from core.env_utils import probe_version
        v = probe_version(self.executable, timeout=10)
        return v if v != "UNKNOWN" else "unknown"

    def _extract_json(self, raw_text: str) -> dict:
        text = raw_text.strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1))
            except json.JSONDecodeError:
                pass

        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            cand = text[start:end+1]
            try:
                return json.loads(cand)
            except json.JSONDecodeError:
                pass

        raise ValueError(f"UNPARSEABLE_REVIEW: Could not extract valid JSON from inspector output: {text[:200]}")

    def review(
        self,
        order: OrderSchema,
        git_diff: str,
        verification: Dict[str, Any],
        project_context: Optional[Dict[str, Any]] = None,
        worktree_path: Optional[str] = None
    ) -> ReviewResultSchema:
        """
        Conducts read-only review of the git diff and test evidence against the ORDER.
        Executes Codex CLI executable in the worktree directory.
        """
        # If mock provider explicitly requested for offline unit tests
        if self.provider == "mock":
            self.logger.info("[Codex Inspector] Using deterministic review fallback for mock provider")
            return self._deterministic_review(order, git_diff, verification)

        # Execute Codex CLI
        if self.executable and Path(self.executable).exists():
            self.logger.info(f"[Codex Inspector] Executing Codex CLI at: {self.executable}")
            return self._review_with_cli(order, git_diff, verification, worktree_path)

        # If no CLI binary found, return CONFIG_ERROR
        err_msg = "CONFIG_ERROR: Official Codex CLI ('codex') not found in OS PATH. Cannot proceed."
        self.logger.error(err_msg)
        return ReviewResultSchema(
            verdict="changes_required",
            p0=[err_msg],
            p1=[],
            p2=[],
            summary=err_msg
        )

    def _review_with_cli(
        self,
        order: OrderSchema,
        git_diff: str,
        verification: Dict[str, Any],
        worktree_path: Optional[str] = None
    ) -> ReviewResultSchema:
        """Executes Codex CLI subprocess in read-only sandbox mode."""
        wt = Path(worktree_path).resolve() if worktree_path else Path.cwd()
        start_time = time.time()

        from core import usage
        usage.set_context(role="INSPECTOR")
        from core import inspector_tests
        review_prompt = (
            "You are an expert read-only code inspector evaluating code modifications in a repository.\n"
            "Review the git diff and test evidence against the work ORDER.\n\n"
            "CRITICAL REVIEW MANDATES:\n"
            "1. Read-only review: Do NOT execute any destructive commands or modify any files.\n"
            "2. Baseline & Behavior Preservation: Check whether existing functions, classes, or tests were removed or replaced.\n"
            "3. If any existing function or test was deleted without permission in allowed_deletions, you MUST classify it as P0 or P1.\n"
            "4. Check for code correctness, edge cases, and test assertions.\n"
            "5. File-count and diff-size limits are enforced by Tribunal, not by you: never report them as findings.\n"
            f"6. {INSPECTOR_RULE}\n\n"
            f"GOAL: {order.goal}\n"
            f"ACCEPTANCE CRITERIA: {json.dumps(order.acceptance_criteria)}\n"
            f"ALLOWED DELETIONS: {json.dumps(order.allowed_deletions)}\n"
            f"VERIFICATION PASSED: {verification.get('passed')}\n"
            f"VERIFICATION SUMMARY: {verification.get('summary')}\n"
            f"TEST COUNTS (Tribunal's own run): {json.dumps(verification.get('test_counts'))}\n"
            f"TEST OUTPUT TAIL: {((verification.get('test') or {}).get('output') or '')[-1500:]}\n\n"
            f"GIT DIFF:\n```diff\n{git_diff}\n```\n\n"
            f"{inspector_tests.prompt_section(verification)}"
            "FORMATTING MANDATE:\n"
            "Your output MUST contain a JSON code block formatted as:\n"
            "```json\n"
            "{\n"
            '  "verdict": "pass" | "changes_required",\n'
            '  "p0": string[],\n'
            '  "p1": string[],\n'
            '  "p2": string[],\n'
            '  "summary": string,\n'
            '  "tests": [{"path": string, "content": string}]   (optional, see INDEPENDENT TESTS; default [])\n'
            "}\n"
            "```"
        )

        from core.cli_models import codex_exec_argv, codex_exec_description
        invocation_cmd = codex_exec_description()
        self.logger.info(f"[Codex Inspector] Subprocess execution: {self.executable} in {wt}")

        # Ensure cwd is a valid git repository before running Codex
        try:
            from core.env_utils import run_capture
            r1 = run_capture(["git", "rev-parse", "--show-toplevel"], cwd=str(wt), timeout=15)
            r2 = run_capture(["git", "-c", "core.quotepath=false", "status", "--porcelain"], cwd=str(wt), timeout=15)
            if r1.returncode != 0 or r2.returncode != 0:
                self.logger.warning(f"[Codex Inspector] git check before codex execution returned non-zero in {wt}")
        except Exception as e:
            self.logger.warning(f"[Codex Inspector] git check exception: {e}")

        cmd = codex_exec_argv(self.executable)
        res = ProcessTreeRunner.run(
            argv=cmd,
            cwd=str(wt),
            env=get_sanitized_env(),
            timeout=self.timeout,
            no_output_timeout=self.no_progress_timeout,
            heartbeat_interval=self.heartbeat_interval,
            stdin_data=review_prompt,
        )

        self.last_execution_info = {
            "executable": self.executable,
            "version": self.get_version(),
            "invocation_command": invocation_cmd,
            "stdout": res.stdout,
            "stderr": res.stderr,
            "exit_code": res.exit_code,
            "execution_duration_sec": res.duration_sec
        }

        self.logger.info(f"[Codex Inspector] codex finished with code {res.exit_code} in {res.duration_sec:.2f}s")

        if res.timed_out:
            self.logger.error(f"[Codex Inspector] Process timed out: {res.timeout_reason}")
            return ReviewResultSchema(
                verdict="changes_required",
                p0=[f"TIMEOUT: Codex CLI review process timed out: {res.timeout_reason}"],
                p1=[],
                p2=[],
                summary=f"Codex review timed out: {res.timeout_reason}"
            )

        if res.exit_code != 0:
            err_text = res.stderr or res.stdout
            clipped = err_text if len(err_text) <= 800 else err_text[:300] + "\n...\n" + err_text[-495:]
            self.logger.error(f"Codex CLI failed: {err_text}")
            return ReviewResultSchema(
                verdict="changes_required",
                p0=[f"Codex CLI exited with error code {res.exit_code}: {clipped}"],
                p1=[],
                p2=[],
                summary=f"Codex CLI execution failed: {clipped}"
            )

        if not res.stdout or not res.stdout.strip():
            self.logger.error("[Codex Inspector] Empty stdout received from Codex CLI")
            return ReviewResultSchema(
                verdict="changes_required",
                p0=["UNPARSEABLE_REVIEW: Inspector stdout is empty"],
                p1=[],
                p2=[],
                summary="UNPARSEABLE_REVIEW: Empty stdout"
            )

        try:
            data = self._extract_json(res.stdout)
            if not isinstance(data, dict):
                raise ValueError("Parsed review content is not a valid JSON object")
            return ReviewResultSchema.model_validate(data)
        except Exception as e:
            self.logger.error(f"[Codex Inspector] Review output parse error: {e}")
            return ReviewResultSchema(
                verdict="changes_required",
                p0=[f"UNPARSEABLE_REVIEW: {str(e)}"],
                p1=[],
                p2=[],
                summary=f"UNPARSEABLE_REVIEW: {str(e)}"
            )

    def get_provenance(self, exit_code: int = 0) -> AgentProvenanceRecord:
        exec_path = str(Path(self.executable).resolve()) if self.executable else "codex"
        invocation = self.last_execution_info.get("invocation_command", 'codex exec --sandbox read-only "<review_prompt>"')
        version = self.get_version()
        duration = self.last_execution_info.get("execution_duration_sec")
        actual_exit_code = self.last_execution_info.get("exit_code")   # None when no process ran (never a default)

        from core import cli_accounts
        auth = cli_accounts.observed_auth("OPENAI")
        return AgentProvenanceRecord(
            agent="INSPECTOR",
            provider="openai",
            runtime="codex-cli",
            model=self.model,
            executable=exec_path,
            invocation_command=invocation,
            version=version,
            exit_code=actual_exit_code,
            duration_sec=duration,
            authentication_mode=auth["authentication_mode"],
            api_key_used=auth["api_key_used"],
            timestamp=datetime.utcnow().isoformat()
        )

    def _deterministic_review(
        self,
        order: OrderSchema,
        git_diff: str,
        verification: Dict[str, Any]
    ) -> ReviewResultSchema:
        p0 = []
        p1 = []
        p2 = []

        if not verification.get("passed", False):
            p0.append(f"Verification failed: {verification.get('summary')}")

        if not git_diff.strip():
            p1.append("No diff detected: Maker made zero modifications.")

        verdict = "changes_required" if (p0 or p1) else "pass"
        summary = (
            f"Review verdict: {verdict}. P0 issues: {len(p0)}, P1 issues: {len(p1)}, P2 issues: {len(p2)}."
        )

        return ReviewResultSchema(
            verdict=verdict,
            p0=p0,
            p1=p1,
            p2=p2,
            summary=summary
        )

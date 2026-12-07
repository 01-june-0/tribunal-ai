"""Read-only runner for the official subscription CLIs: one prompt in, one answer out, in a git worktree the call
must leave untouched. Used by the proposal MAKER and by the Google ARCHITECT/INSPECTOR roles."""
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.env_utils import get_sanitized_env, probe_version, resolve_cli, run_capture
from core.process_runner import ProcessTreeRunner
from core.provider_manager import ErrorCategory

DOMAINS = ("OPENAI", "ANTHROPIC", "GOOGLE")


def _agy_args():
    from core.cli_models import agy_extra_args
    return agy_extra_args()


class ProviderCallError(RuntimeError):
    """retryable=True marks a failure this module itself classified as a bounded-retry candidate (transport/
    runtime level only - see ReadOnlyCliRunner._is_retryable). meta carries whatever call metadata (executable,
    version, exit_code, duration, ...) was known at the moment of failure, in the same shape as a successful
    call result, so a caller can log a truthful provenance row for the failed attempt even though it never
    produced usable output."""

    def __init__(self, message: str, retryable: bool = False, meta: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.retryable = retryable
        self.meta = dict(meta or {})


class ReadOnlyCliRunner:
    """Invoke each official CLI without API keys. Callers provide an isolated git worktree as cwd.

    Bounded transient retry: a single transient transport/runtime hiccup should not fail a whole step.
    `invoke()` retries ONCE (initial
    attempt + MAX_ATTEMPTS-1 retries, MAX_ATTEMPTS=2) and ONLY for failures classified as transient at the
    transport/runtime level: a genuinely transient process/CLI timeout, or Antigravity's stream-json mode
    reporting terminal SUCCESS with no parseable result / an empty response. Quota exhaustion, authentication
    failure, provider-unavailable, config errors, and any content/schema-level failure are never retried -
    they fail closed on the first attempt exactly as before. A retry always resends the identical original
    prompt (never the prior attempt's bad output, never another provider's output) into a fresh call; no
    provider is ever substituted for another. Every attempt, successful or not, is preserved for provenance
    (see `attempts` on the return value / `ProviderCallError`)."""

    MAX_ATTEMPTS = 2   # initial attempt + 1 bounded retry; never more
    READ_ONLY = True   # the call must leave its workspace exactly as it found it

    def _env(self) -> Dict[str, str]:
        return get_sanitized_env()

    def __init__(self, executables: Optional[Dict[str, str]] = None, timeout: float = 300.0,
                 no_output_timeout: float = 180.0, heartbeat_interval: float = 30.0):
        configured = dict(executables or {})
        self.executables = {
            "OPENAI": configured.get("OPENAI") or resolve_cli("codex"),
            "ANTHROPIC": configured.get("ANTHROPIC") or resolve_cli("claude"),
            "GOOGLE": configured.get("GOOGLE") or resolve_cli("agy"),
        }
        self.timeout = timeout
        self.no_output_timeout = no_output_timeout
        self.heartbeat_interval = heartbeat_interval
        self._versions: Dict[str, str] = {}

    def _command(self, domain: str, executable: str, prompt: str):
        if domain == "OPENAI":
            # Codex official help: omitting PROMPT (or using '-') reads it from stdin.  This is required on
            # Windows where a long prompt can exceed CreateProcess' command-line limit.
            from core.cli_models import codex_exec_argv, codex_exec_description
            return codex_exec_argv(executable), prompt, codex_exec_description()
        if domain == "ANTHROPIC":
            from core.cli_models import claude_print_argv, claude_print_description
            return claude_print_argv(executable), prompt, claude_print_description()
        if domain == "GOOGLE":
            # Official AGY stream-json mode reads NDJSON from stdin. This avoids Windows command-line limits
            # without file-read tools or permission bypasses, and exposes an explicit final result event.
            message = {"event": "user", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}}
            return (
                [executable, "--input-format", "stream-json", "--output-format", "stream-json", "--mode", "plan", "--sandbox", *_agy_args()],
                json.dumps(message, ensure_ascii=False) + "\n",
                " ".join(["agy --input-format stream-json --output-format stream-json --mode plan --sandbox", *_agy_args(), "<stdin>"]),
            )
        raise ValueError(f"unsupported provider: {domain}")

    @staticmethod
    def _is_retryable(message: str) -> bool:
        """Bounded-retry allowlist . Deliberately narrow: only failures with positive
        evidence of being a transient transport/runtime hiccup are retried. Everything else - quota, auth,
        provider-unavailable, config error, safety/scope violations, semantic schema violations, and a real
        experiment/content failure - is excluded by construction and falls through to `ErrorCategory.classify`,
        which only returns TIMEOUT for phrases naming a timeout; every other category (including UNKNOWN, for
        an error this code does not positively recognize) is NOT retried."""
        if message.startswith("GOOGLE_STREAM_EMPTY_RESPONSE") or message.startswith("GOOGLE_STREAM_RESULT_MISSING"):
            return True
        if message.startswith("TIMEOUT:"):
            return True
        return ErrorCategory.classify(message) == ErrorCategory.TIMEOUT

    def _invoke_once(self, domain: str, prompt: str, cwd: str, stage: str) -> Dict[str, Any]:
        normalized = str(domain).upper()
        executable = self.executables.get(normalized)
        meta: Dict[str, Any] = {"executable": executable}
        if not executable or not Path(executable).exists():
            raise ProviderCallError(
                f"CONFIG_ERROR: official {normalized} CLI is unavailable", retryable=False, meta=meta
            )
        from core import cli_accounts
        payg_method = cli_accounts.payg_auth_method(normalized, wait=False)
        if payg_method:
            raise ProviderCallError(
                f"AUTH_FAILED: PAYG_API_AUTH_FORBIDDEN: {normalized} CLI is authenticated with {payg_method}; switch to a subscription account",
                retryable=False, meta=meta,
            )
        workspace = Path(cwd).resolve()
        before = run_capture(["git", "status", "--porcelain=v1", "-uall"], cwd=workspace, timeout=20)
        if before.returncode != 0 and self.READ_ONLY:
            raise ProviderCallError(
                f"CONFIG_ERROR: workspace is not a git worktree: {workspace}", retryable=False, meta=meta
            )

        argv, stdin_data, invocation = self._command(normalized, str(Path(executable).resolve()), prompt)
        meta["invocation"] = invocation
        meta["executable"] = str(Path(executable).resolve())
        started_at = datetime.utcnow().isoformat()
        meta["started_at"] = started_at
        result = ProcessTreeRunner.run(
            argv=argv,
            cwd=str(workspace),
            env=self._env(),
            timeout=self.timeout,
            # Claude's official --print/JSON mode is intentionally silent until
            # the final document is ready.  A no-output watchdog would kill a
            # healthy long critique; the hard timeout still bounds and tree-kills
            # the process. Codex and AGY retain the progress watchdog.
            no_output_timeout=None if normalized == "ANTHROPIC" else self.no_output_timeout,
            heartbeat_interval=self.heartbeat_interval,
            stdin_data=stdin_data,
        )
        ended_at = datetime.utcnow().isoformat()
        meta.update({"ended_at": ended_at, "duration_sec": result.duration_sec, "exit_code": result.exit_code})
        after = run_capture(["git", "status", "--porcelain=v1", "-uall"], cwd=workspace, timeout=20)
        if self.READ_ONLY and (after.returncode != 0 or after.stdout != before.stdout):
            raise ProviderCallError(
                f"READ_ONLY_VIOLATION: {normalized} changed its isolated workspace",
                retryable=False, meta=meta,
            )
        if result.timed_out:
            raise ProviderCallError(
                f"TIMEOUT: {normalized}: {result.timeout_reason}", retryable=True, meta=meta
            )
        if result.exit_code != 0:
            error = (result.stderr or result.stdout or "provider call failed").strip()
            if not self.READ_ONLY:                       # event streams: the error is at the end, the start is setup noise
                error = ((result.stderr or "").strip() + " " + (result.stdout or "")[-1500:]).strip() or "provider call failed"
            message = f"{normalized} CLI exit {result.exit_code}: {error[:500]}"
            raise ProviderCallError(message, retryable=self._is_retryable(message), meta=meta)
        output = result.stdout
        if normalized == "GOOGLE":
            final_event = None
            for line in (result.stdout or "").splitlines():
                try:
                    event = json.loads(line)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if event.get("event") == "result" and isinstance(event.get("result"), dict):
                    final_event = event["result"]
            if not final_event:
                raise ProviderCallError("GOOGLE_STREAM_RESULT_MISSING", retryable=True, meta=meta)
            if final_event.get("status") != "SUCCESS":
                message = "GOOGLE_STREAM_FAILED: " + str(
                    final_event.get("error") or final_event.get("status") or "UNKNOWN"
                )[:500]
                raise ProviderCallError(message, retryable=self._is_retryable(message), meta=meta)
            output = str(final_event.get("response") or "")
            if not output.strip():
                raise ProviderCallError("GOOGLE_STREAM_EMPTY_RESPONSE", retryable=True, meta=meta)
        if normalized not in self._versions:
            self._versions[normalized] = probe_version(executable)
        auth = cli_accounts.observed_auth(normalized)
        observed = ["executable", "version", "invocation", "started_at", "ended_at", "duration_sec", "exit_code"]
        declared = []
        if auth["observed"]:
            observed.extend(["authentication_mode", "api_key_used"])
        else:
            declared.extend(["authentication_mode", "api_key_used"])
        return {
            "output": output,
            "stderr": (result.stderr or "")[-200_000:],
            "raw_stdout": (result.stdout or "")[-50_000_000:],    # agent mode reads the CLI's own record of what it ran
            "executable": meta["executable"],
            "version": self._versions[normalized],
            "invocation": invocation,
            "started_at": started_at,
            "ended_at": ended_at,
            "duration_sec": result.duration_sec,
            "exit_code": result.exit_code,
            "token_usage": "UNKNOWN",
            "failover": False,
            "authentication_mode": auth["authentication_mode"],
            "api_key_used": auth["api_key_used"],
            "observed_fields": observed,
            "declared_fields": declared,
            "stage": stage,
        }

    def invoke(self, domain: str, prompt: str, cwd: str, stage: str) -> Dict[str, Any]:
        normalized = str(domain).upper()
        if normalized not in DOMAINS:
            raise ValueError(f"unsupported provider: {domain}")
        attempts: List[Dict[str, Any]] = []
        last_error: Optional[ProviderCallError] = None
        for attempt_number in range(1, self.MAX_ATTEMPTS + 1):
            retry_reason = attempts[-1]["error"] if attempts else None
            try:
                # Retries always resend the identical original `prompt` - never the previous attempt's
                # output, never another provider's output, never a different provider.
                attempt_prompt = prompt
                if attempts and 'output token limit' in attempts[-1]['error'].lower() and stage == 'BUILDING':
                    attempt_prompt += '\nOUTPUT BUDGET: Return a complete, compact JSON object containing only necessary changed files. Minimize commentary and redundant code. Do not continue a truncated JSON fragment.'
                result = self._invoke_once(normalized, attempt_prompt, cwd, stage)
                result["attempts"] = attempts
                result["attempt_number"] = attempt_number
                return result
            except ProviderCallError as exc:
                if stage == 'BUILDING' and str(exc).startswith('GOOGLE_STREAM_FAILED:') and 'output token limit' in str(exc).lower():
                    exc.retryable = True
                record = dict(exc.meta)
                record.update({
                    "attempt_number": attempt_number, "outcome": "FAILED",
                    "error": str(exc), "retryable": exc.retryable, "retry_reason": retry_reason,
                })
                attempts.append(record)
                last_error = exc
                if not exc.retryable or attempt_number >= self.MAX_ATTEMPTS:
                    break
        prior = attempts[:-1]
        final_meta = dict(attempts[-1]) if attempts else {}
        final_meta["attempts"] = prior
        final = ProviderCallError(str(last_error), retryable=False, meta=final_meta)
        final.attempts = attempts
        final.failure_result = final_meta
        raise final


class AgentCliRunner(ReadOnlyCliRunner):
    """Agent mode: the CLI works in the run's worktree itself (edits, commands, installs), without permission prompts.
    Its shell gets Tribunal's stand-ins first on PATH (core/agent_guard.py). One attempt: a step that timed out has
    already changed the worktree, and the orchestrator decides what happens next."""

    MAX_ATTEMPTS = 1
    READ_ONLY = False

    def __init__(self, env: Dict[str, str], **kwargs):
        super().__init__(**kwargs)
        self.step_env = dict(env)

    def _env(self) -> Dict[str, str]:
        return dict(self.step_env)

    def _command(self, domain: str, executable: str, prompt: str):
        from core import cli_models
        if domain == "OPENAI":
            argv = cli_models.codex_agent_argv(executable)
            return argv, prompt, cli_models.codex_agent_description()
        if domain == "ANTHROPIC":
            from core.agent_guard import claude_settings
            argv = cli_models.claude_agent_argv(executable, claude_settings(self.step_env))
            shown = [a if not a.startswith("{") else "<guard settings>" for a in argv[1:]]
            return argv, prompt, " ".join(["claude", *shown, "<stdin>"])
        if domain == "GOOGLE":
            message = {"event": "user", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}}
            argv = cli_models.agy_agent_argv(executable)
            return argv, json.dumps(message, ensure_ascii=False) + "\n", " ".join(["agy", *argv[1:], "<stdin>"])
        raise ValueError(f"unsupported provider: {domain}")


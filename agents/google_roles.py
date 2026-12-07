"""Antigravity planning/review using the shared isolated official CLI runner."""
import json
import tempfile
from pathlib import Path
from agents.claude_architect import ClaudeArchitect
from core.bootstrap import prepare_project
from core.env_utils import resolve_cli
from core.cli_runner import ReadOnlyCliRunner
from schemas.review_result import ReviewResultSchema
from core.evidence_rules import INSPECTOR_RULE

class GoogleArchitect(ClaudeArchitect):
    agent_family = 'antigravity'
    def __init__(self, **kwargs):
        kwargs['executable'] = kwargs.get('executable') or resolve_cli('agy')
        super().__init__(**kwargs)
        self.provider = 'google'

    def _invoke_cli(self, prompt, cwd=None):
        from core import usage
        stage = 'REVIEWING' if isinstance(self, GoogleInspector) else 'ARCHITECT'
        usage.set_context(role=getattr(self, "usage_role", "ARCHITECT"))
        runner = ReadOnlyCliRunner(executables={'GOOGLE': self.executable}, timeout=self.timeout,
                                    no_output_timeout=self.no_progress_timeout)
        if isinstance(self, GoogleInspector) and cwd and (Path(cwd) / '.git').exists():
            result = runner.invoke('GOOGLE', 'Read-only review: do not modify any files or run destructive commands.\n' + prompt, str(cwd), stage)
        else:
            with tempfile.TemporaryDirectory(prefix='director-google-role-') as tmp:
                prepare_project(tmp)
                result = runner.invoke('GOOGLE', 'Do not use tools. Use supplied evidence only.\n' + prompt, tmp, stage)
        self.last_execution_info = {'invocation_command': result['invocation'], 'exit_code': result['exit_code'],
                                    'execution_duration_sec': result['duration_sec']}
        return result['output']

    def get_provenance(self, exit_code=0):
        return super().get_provenance(exit_code).model_copy(update={
            'provider': 'google', 'runtime': 'antigravity-cli',
            'agent': 'INSPECTOR' if isinstance(self, GoogleInspector) else 'ARCHITECT'})

class GoogleInspector(GoogleArchitect):
    usage_role = 'INSPECTOR'

    def review(self, order, git_diff, verification, project_context=None, worktree_path=None):
        from core import inspector_tests
        prompt = ('Independently review the ORDER against the code diff and test evidence. '
                  'Never claim tests were run by you. Identify concrete defects and requirement violations. '
                  'File-count and diff-size limits are enforced by Tribunal: never report them. '
                  + INSPECTOR_RULE + ' '
                  'Return only JSON: {"verdict":"pass or changes_required","p0":[],"p1":[],"p2":[],"summary":"...","tests":[{"path":"...","content":"..."}]} ("tests" may be [] — see INDEPENDENT TESTS when that section follows).\n'
                  + inspector_tests.prompt_section(verification)
                  + json.dumps({'order':order.model_dump(), 'diff':git_diff,
                                'verification':{k:v for k,v in verification.items() if k not in ('git_diff', 'inspector_tests')}}, ensure_ascii=False))
        return ReviewResultSchema(**self._extract_json(self._invoke_cli(prompt, cwd=worktree_path)))

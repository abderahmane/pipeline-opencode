import subprocess
import sys

import pytest

from opencode_pipeline.native_v2 import PARENT, SessionEvidence
from opencode_pipeline.v2_budget import Budget, Limits
from opencode_pipeline.validation_v2 import Execution, Snapshot, validate_candidate


def fixture(tmp_path):
    # Real git index and independent Python subprocess, in a synthetic repo.
    repo = tmp_path / 'repo'
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()
    git('init', '-q')
    git('config', 'user.name', 'Fixture')
    git('config', 'user.email', 'fixture@example.invalid')
    f = repo / 'calc.py'
    f.write_text('def add(a,b): return a-b\n')
    git('add', 'calc.py')
    git('commit', '-qm', 'base')
    f.write_text('def add(a,b): return a+b+1\n')
    def snapshot():
        git('add', 'calc.py')
        return Snapshot(git('write-tree'), git('diff', '--cached', 'HEAD'))
    def tests():
        # Test contract is outside the writable repository; no agent verdict.
        p = subprocess.run([sys.executable, '-c', 'from calc import add; assert add(2,3)==5'],
                           cwd=repo, capture_output=True, timeout=5)
        return p.returncode
    budget = Budget(tmp_path / 'ledger', 'r', Limits(20, 60, 2))
    return f, snapshot, tests, budget


def scenario(tmp_path, mode):
    f, snapshot, real_tests, budget = fixture(tmp_path)
    phases = []
    if mode != 'test-fix':
        f.write_text('def add(a,b): return a+b\n')
    def tests():
        code = real_tests()
        if mode == 'test-mutation':
            f.write_text('def add(a,b): return 5\n')
        return 2 if mode == 'infra' else code
    def execute(req):
        phases.append(req.phase)
        rid = str(len(phases))
        if mode != 'no-parent-budget':
            budget.admit('parent'+rid, 'orchestrator', 'fixture/model')
            budget.finish('parent'+rid, 'ok')
        budget.admit(rid, 'developer' if req.phase.endswith('fix') else 'auditor', 'fixture/model')
        budget.finish(rid, 'uncertain' if mode == 'uncertain' else 'failed' if mode == 'no-success' else 'ok')
        text = 'VERDICT: PASS'
        if req.phase.endswith('fix'):
            f.write_text('def add(a,b): return a+b\n# repaired\n')
            text = 'fixed'
        elif mode == 'review-fix' and len(phases) == 1:
            text = 'VERDICT: FAIL\nVERDICT: PASS'
        elif mode == 'loop':
            text = 'VERDICT: FAIL'
            # every correction still changes tree
        elif mode == 'unknown':
            text = 'no verdict'
        if mode == 'loop' and req.phase.endswith('fix'):
            with f.open('a') as out:
                out.write('# '+rid+'\n')
        if mode == 'review-mutation':
            f.write_text('def add(a,b): return 5\n')
        root = SessionEvidence('r'+rid, None, PARENT, 'succeeded', 'VERDICT: PASS')
        child = SessionEvidence('c'+rid, root.session_id, req.child,
                                'running' if mode == 'running' else 'succeeded', text)
        return Execution(root.session_id, (root, child), 0, True, mode != 'not-idle')
    result = validate_candidate(snapshot=snapshot, tests=tests, execute=execute,
                                budget=budget, env={'OPENCODE_RUNTIME':'v2'},
                                max_corrections=2)
    assert budget.is_cancelled()
    return result, phases


@pytest.mark.parametrize('mode,phases', [
    ('ok',['code-review','security']),
    ('test-fix',['build-fix','code-review','security']),
    ('review-fix',['code-review','review-fix','code-review','security']),
])
def test_candidate_retested_after_fix(tmp_path,mode,phases):
    result, actual = scenario(tmp_path,mode)
    assert result.accepted and result.tree and actual == phases
    assert result.tests == (1 if mode == 'ok' else 2)


@pytest.mark.parametrize('mode', ['test-mutation','review-mutation','infra','running','not-idle','unknown','uncertain','loop','no-parent-budget','no-success'])
def test_fail_closed(tmp_path,mode):
    result,_ = scenario(tmp_path,mode)
    assert not result.accepted and result.tree is None
    if mode == 'loop':
        assert result.corrections == 2 and result.tests == 3

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from opencode_pipeline import v2_ecc_hooks as hooks
from opencode_pipeline.v2_image_lock import sha
from opencode_pipeline.v2_output_guard import inspect_export
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts import v2_ecc_pipeline_check as joint


def write(path, value):
    path.write_text(json.dumps(value))


def fixture(tmp_path):
    out = tmp_path / 'out'
    out.mkdir()
    lock = {'content_key': 'a'*64, 'images': {'agent': {'image_id': 'sha256:'+'b'*64}}}
    report = {'schema': 'r10-e2e/1', 'status': 'PASS', 'scope': 'SYNTHETIC',
              'native_ecc_hooks_requested': True, 'production_ready': False, 'promotion': False,
              'red': 1, 'intermediate_test': 1, 'green': 0, 'agent_exit': 0, 'fix_exit': 0,
              'autocorrection_attempts': 1, 'test_codes': [1, 0],
              'calls': [{'phase': 'dev', 'exit': 0}, {'phase': 'fix', 'exit': 0}],
              'commit_before': 'a'*40, 'commit_after': 'b'*40}
    write(out/'report.json', report)
    src = tmp_path / 'work'
    src.mkdir()
    for rid, before, after in (('c'*24, 'red', 'amber'), ('d'*24, 'amber', 'green')):
        run = out/rid
        run.mkdir()
        (src/'canary.txt').write_text(before)
        original, baseline = pack_tree(src)
        (src/'canary.txt').write_text(after)
        raw, _ = pack_tree(src)
        archive = run/'verified-export.tar'
        archive.write_bytes(raw)
        tool = {'id': 'call-'+rid, 'name': 'edit', 'arguments_sha256': 'd'*64}
        ledger = {'fixture': {'issued': True, 'replayed': True, 'call_id': tool['id'], 'arguments_sha256': tool['arguments_sha256']},
                  'ledger': [{'event': 'request', 'id': 'req'}, {'event': 'result', 'id': 'req', 'status': 'ok', 'tools': [tool]}]}
        events = [{'event': 'setup'}, *[{'event': e, 'tool': 'edit', 'id': 'a'*64} for e in ('before', 'memory', 'after')]]
        proof = hooks.reconcile(hooks.observe(('\n'.join(json.dumps(e) for e in events)+'\n').encode()), ledger)
        evidence = run/'evidence.json'
        write(evidence, {'schema': 'r10-run/1', 'lock_sha256': lock['content_key'], 'image': lock['images']['agent']['image_id'],
                         'scope': 'SYNTHETIC', 'session': {'status': 'PASS', 'independent_reader': True, 'sessions': 1, 'tools': 1}, 'ledger': ledger,
                         'guard': inspect_export(raw, baseline['manifest'], baseline_modes=baseline['modes']),
                         'ecc_native_hooks': proof, 'staging_sha256': hashlib.sha256(original).hexdigest(),
                         'export_sha256': sha(archive)})
        checkpoint = run/'checkpoint.json'
        write(checkpoint, {'schema': 'r10-recovery/1', 'run_id': rid, 'lock_key': lock['content_key'],
                           'baseline': baseline, 'export_sha256': sha(archive), 'evidence_sha256': sha(evidence)})
        write(run/'run-state.json', {'schema': 'v2-run-state/1', 'run_id': rid, 'state': 'REMOVED',
                                     'checkpoint_sha256': sha(checkpoint), 'evidence_sha256': sha(evidence)})
    for char in '123':
        rid = char*24
        run = out/rid
        run.mkdir()
        write(run/'run-state.json', {'schema': 'v2-run-state/1', 'run_id': rid, 'state': 'REMOVED',
                                     'evidence_sha256': 'a'*64})
    return out, lock, report


def test_both_stages_are_required_and_reusable(tmp_path):
    out, lock, report = fixture(tmp_path)
    stages = joint.validate_joint(out, lock, report)
    assert [s['run'] for s in stages] == ['c'*24, 'd'*24]
    hooks.verify_probe(out/'probe-fix.json', lock)


@pytest.mark.parametrize('fault', ['test-failed', 'missing-run', 'altered-export', 'missing-hook', 'nonterminal', 'wrong-lock', 'duplicate-transition', 'missing-evidence', 'missing-test'])
def test_joint_refuses_partial_or_tampered_proof(tmp_path, fault):
    out, lock, report = fixture(tmp_path)
    run = out/('d'*24)
    if fault == 'test-failed':
        report['green'] = 1
    elif fault == 'missing-run':
        run.rename(out/'not-a-run')
    elif fault == 'altered-export':
        (run/'verified-export.tar').write_bytes(b'changed')
    elif fault == 'missing-hook':
        evidence = run/'evidence.json'
        row = json.loads(evidence.read_text())
        del row['ecc_native_hooks']
        write(evidence, row)
        checkpoint = run/'checkpoint.json'
        cp = json.loads(checkpoint.read_text())
        cp['evidence_sha256'] = sha(evidence)
        write(checkpoint, cp)
        journal = run/'run-state.json'
        state = json.loads(journal.read_text())
        state.update(checkpoint_sha256=sha(checkpoint), evidence_sha256=sha(evidence))
        write(journal, state)
    elif fault == 'nonterminal':
        journal = run/'run-state.json'
        state = json.loads(journal.read_text())
        state['state'] = 'FAILED_RETAINED'
        write(journal, state)
    elif fault == 'wrong-lock':
        lock['content_key'] = 'e'*64
    elif fault == 'duplicate-transition':
        import shutil
        duplicate = out/('e'*24)
        shutil.copytree(run, duplicate)
        checkpoint = duplicate/'checkpoint.json'
        cp = json.loads(checkpoint.read_text())
        cp['run_id'] = duplicate.name
        write(checkpoint, cp)
        journal = duplicate/'run-state.json'
        state = json.loads(journal.read_text())
        state.update(run_id=duplicate.name, checkpoint_sha256=sha(checkpoint))
        write(journal, state)
    elif fault == 'missing-test':
        (out/('1'*24)).rename(out/'not-a-test')
    else:
        (run/'evidence.json').unlink()
    with pytest.raises((ValueError, KeyError)):
        joint.validate_joint(out, lock, report)
    assert not (out/'probe.json').exists()


def test_joint_cli_runs_only_once_and_publishes_proof(tmp_path, monkeypatch):
    import main_v2
    out, lock, report = fixture(tmp_path)
    moved = tmp_path/'fixture'
    out.rename(moved)
    calls = []
    def pilot(path, *args, **kwargs):
        calls.append(kwargs)
        moved.rename(path)
        return report
    monkeypatch.setattr(main_v2, 'pilot', pilot)
    monkeypatch.setattr(joint, 'load_lock', lambda *a: lock)
    result = joint.check_pipeline(out, Path('lock'), Path('seccomp'), Path('scanner'), 'a'*64)
    assert calls == [{'authorize_synthetic': True, 'native_ecc_hooks': True}]
    assert result['status'] == 'PASS'
    hooks.verify_probe(out/'probe.json', lock)
    assert joint.read_json(out/'pipeline-check.json') == result


def test_failed_joint_never_issues_admission_proof(tmp_path, monkeypatch):
    import main_v2
    out, lock, report = fixture(tmp_path)
    report['status'] = 'FAIL'
    write(out/'report.json', report)
    moved = tmp_path/'fixture'
    out.rename(moved)
    def pilot(path, *args, **kwargs):
        moved.rename(path)
        return report
    monkeypatch.setattr(main_v2, 'pilot', pilot)
    monkeypatch.setattr(joint, 'load_lock', lambda *a: lock)
    result = joint.check_pipeline(out, Path('lock'), Path('seccomp'), Path('scanner'), 'a'*64)
    assert result['status'] == 'FAIL' and not (out/'probe.json').exists()


def test_native_hooks_are_enabled_for_both_attempts(tmp_path, monkeypatch):
    import main_v2
    from opencode_pipeline import v2_docker, v2_image_lock, v2_runner, v2_test_sandbox
    from opencode_pipeline.git_ops import CmdResult
    monkeypatch.setattr(v2_image_lock, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(v2_docker, 'Docker', lambda: object())
    monkeypatch.setattr(v2_test_sandbox, 'run_tests_v2', lambda repo, *a, **k: CmdResult(int((repo/'canary.txt').read_text() != 'green'), '', ''))
    seen = []
    def fake_runner(repo, prompt, *args, **kwargs):
        seen.append(v2_runner.CONTEXT.get().native_ecc_hooks)
        before, after = v2_runner.TRANSITIONS[prompt]
        assert (repo/'canary.txt').read_text() == before
        (repo/'canary.txt').write_text(after)
        return 0, 'test double'
    monkeypatch.setattr(v2_runner, 'run_task_v2', fake_runner)
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    report = main_v2.pilot(tmp_path/'out', tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64,
                           authorize_synthetic=True, native_ecc_hooks=True)
    assert seen == [True, True] and report['status'] == 'PASS'
    assert report['native_ecc_hooks_requested'] is True

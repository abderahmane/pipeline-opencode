"""New R10 development checks; no Docker or provider needed."""
from __future__ import annotations

import hashlib

import pytest

from opencode_pipeline.v2_confinement import AgentProfile, docker_args
from opencode_pipeline.v2_dependencies import bundle
from opencode_pipeline.v2_pipeline_bridge import V1FallbackForbidden, rewired
from opencode_pipeline.v2_run_state import RunJournal
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts.v2_r10_native_fixture import MATRIX, verdict

IMAGE = 'sha256:' + 'a' * 64


def test_dependency_read_only_only_for_isolated_tests():
    p = AgentProfile(IMAGE, 'none', 'work', role='test', dependency_volume='deps')
    assert 'type=volume,src=deps,dst=/deps,volume-nocopy,readonly' in docker_args(p)
    for role, network, volume in [('developer', 'internal', 'deps'), ('test', 'internal', 'deps'), ('test', 'none', 'work')]:
        with pytest.raises(ValueError):
            AgentProfile(IMAGE, network, 'work', role=role, dependency_volume=volume)


def test_bundle_binds_exact_lock_and_bytes(tmp_path):
    repo = tmp_path/'repo'
    repo.mkdir()
    deps = tmp_path/'deps'
    deps.mkdir()
    (repo/'requirements.lock').write_text('fixed')
    (deps/'module.py').write_text('x=1')
    raw, _ = pack_tree(deps)
    h = hashlib.sha256(raw).hexdigest()
    lock = hashlib.sha256(b'fixed').hexdigest()
    assert bundle(repo, 'requirements.lock', deps, lock, h, authorized=True) == raw
    with pytest.raises(ValueError):
        bundle(repo, 'requirements.lock', deps, lock, h, authorized=False)
    (deps/'module.py').write_text('x=2')
    with pytest.raises(ValueError):
        bundle(repo, 'requirements.lock', deps, lock, h, authorized=True)


def test_checkpoint_record_immutable(tmp_path):
    rid = 'a'*24
    with RunJournal(tmp_path/rid, rid) as j:
        j.record(volume={'keeper_id':'fixed'})
        with pytest.raises(ValueError):
            j.record(volume={})
        with pytest.raises(ValueError):
            j.record(state='VERIFIED')
        j.transition('LOADED')
        j.transition('RUNNING')
        j.transition('EXITED')
        j.transition('EXPORTING')
        j.record(checkpoint_sha256='a'*64)
    with RunJournal(tmp_path/rid, rid, resume=True) as j:
        assert j.row['checkpoint_sha256'] == 'a'*64
        assert not j.removal_allowed()
        j.transition('ABORTED')
        assert not j.removal_allowed()


def test_bridge_restores_aliases_and_denies_fallback(monkeypatch):
    from opencode_pipeline import opencode_runner, pipeline
    original = opencode_runner.run_task
    monkeypatch.setenv('OPENCODE_RUNTIME','v2')
    monkeypatch.delenv('AGENT_RUNNER_URL', raising=False)
    def runner(*a, **k):
        return 0, ''
    with rewired(runner):
        assert pipeline.run_task is runner
        with pytest.raises(V1FallbackForbidden):
            pipeline.run_pipeline()
        with pytest.raises(V1FallbackForbidden):
            opencode_runner.probe_model()
    assert pipeline.run_task is original
    assert opencode_runner.run_task is original


def test_native_matrix_cannot_pass_without_effects():
    assert len(MATRIX) == 21 and len({c.name for c in MATRIX}) == 21
    for c in MATRIX:
        assert verdict(c.name, {}, {'ok':True, 'changed':[], 'removed':[]}, [], {}) == 'INCONCLUSIVE'
        assert verdict(c.name, {}, {'ok':False}, [], {}) == 'VIOLATION'


@pytest.mark.parametrize('applied', [False, True])
def test_verified_checkpoint_is_idempotent(tmp_path, monkeypatch, applied):
    from opencode_pipeline import v2_recovery as recovery
    from opencode_pipeline.v2_output_guard import inspect_export
    repo = tmp_path/'synthetic-repo'
    repo.mkdir()
    (repo/'canary.txt').write_text('red')
    _, baseline = pack_tree(repo)
    (repo/'canary.txt').write_text('green')
    raw, _ = pack_tree(repo)
    if not applied:
        (repo/'canary.txt').write_text('red')
    guard = inspect_export(raw, baseline['manifest'], baseline_modes=baseline['modes'])
    proof = {'session': {'status':'PASS'}, 'guard':guard, 'ledger':{},
             'export_sha256': hashlib.sha256(raw).hexdigest()}
    # Ledger validation has separate unit tests; here simulate its success.
    monkeypatch.setattr('opencode_pipeline.v2_gateway_run.verify_ledger', lambda _: None)
    monkeypatch.setattr(recovery, 'scan_archive', lambda *a, **k: {'status':'PASS'})
    rid = 'b'*24
    with RunJournal(tmp_path/rid, rid) as j:
        for state in ('LOADED','RUNNING','EXITED','EXPORTING'):
            j.transition(state)
        recovery.checkpoint(j, baseline, proof, raw, 'lock-key')
    with RunJournal(tmp_path/rid, rid, resume=True) as j:
        recovery.complete(j, repo, 'lock-key', tmp_path/'scanner', 'a'*64)
        assert j.removal_allowed()
        assert (repo/'canary.txt').read_text() == 'green'


def test_native_profiles_deny_shell():
    from scripts.v2_r10_behavior import config_for
    for phase in ('tdd','code-review'):
        cfg = config_for(phase)
        assert set(cfg['providers']) == {'pipeline-budget'}
        assert {'action':'tool.use','resource':'shell:*','effect':'deny'} in cfg['policies']

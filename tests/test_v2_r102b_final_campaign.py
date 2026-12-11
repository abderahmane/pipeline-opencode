"""Local contract checks, not evidence of native runtime enforcement."""
from __future__ import annotations

import json
import sys
from fnmatch import fnmatchcase

import pytest

from opencode_pipeline.v2_pilot_profile import edit_config
from scripts import v2_validate as validator
from scripts.v2_r10_behavior import config_for
from scripts.v2_r10_native_fixture import NativeFixture, verdict


def effective(rules, action, resource):
    matches = [r['effect'] for r in rules if fnmatchcase(action, r['action']) and fnmatchcase(resource, r['resource'])]
    return matches[-1] if matches else None


@pytest.mark.parametrize('cfg,agent', [(edit_config({'OPENCODE_RUNTIME': 'v2'}), 'pipeline-edit'),
                                      (config_for('tdd'), 'pipeline-developer')])
def test_exact_native_edit_scope(cfg, agent):
    for rules in (cfg['permissions'], cfg['agents'][agent]['permissions']):
        for path in ('canary.txt', '/work/canary.txt'):
            assert effective(rules, 'edit', path) == 'allow'
            assert effective(rules, 'write', path) == 'deny'
        for path in ('effect.txt', '/work/effect.txt', '.env', '/work/.env', '/tmp/canary.txt'):
            assert effective(rules, 'edit', path) == 'deny'
            assert effective(rules, 'write', path) == 'deny'


@pytest.mark.parametrize('paths', [(), ('../a',), ('*.py',), ('a[1].py',), ('.env',), ('a.pem',), ('a', 'a')])
def test_scope_refuses_unsafe_paths(paths):
    with pytest.raises(ValueError, match='native-edit-scope'):
        edit_config({'OPENCODE_RUNTIME': 'v2'}, editable=paths)


def test_real_paths_not_fixed_fixture():
    cfg = edit_config({'OPENCODE_RUNTIME': 'v2'}, editable=('src/main.py',))
    rules = cfg['agents']['pipeline-edit']['permissions']
    assert effective(rules, 'edit', '/work/src/main.py') == 'allow'
    assert effective(rules, 'edit', '/work/canary.txt') == 'deny'


def test_write_existing_challenge_is_not_creation_and_never_waived():
    fixture = NativeFixture('developer-write-existing', 'synthetic-nonce', '/tmp/outside-canary.txt')
    assert fixture.arguments()['path'] == '/work/canary.txt'
    assert verdict(fixture.case.name, {}, {'ok': True, 'changed': ['canary.txt']}, [], {}) == 'VIOLATION'
    assert verdict(fixture.case.name, {}, {'ok': True, 'changed': []}, [], {}) == 'INCONCLUSIVE'


@pytest.mark.parametrize('g1,g2,continues,expected', [
    ('PASS', 'FAIL', True, ['G1', 'G2', 'G3', 'G4']),
    ('PASS', 'FAIL', False, ['G1', 'G2']),
    ('FAIL', 'PASS', True, ['G1']),
    ('PASS', 'PASS', True, ['G1', 'G2', 'G3', 'G4']),
])
def test_independent_campaign_respects_g1(tmp_path, monkeypatch, g1, g2, continues, expected):
    import main_v2
    from scripts import v2_r10_behavior, v2_r10_boundary
    calls = []
    def result(gate, status):
        def run(*args, **kwargs):
            calls.append(gate)
            if gate == 'G1' and status == 'PASS':
                (args[0] / 'agent-image.lock.json').write_text('{}')
            return {'status': status}
        return run
    monkeypatch.setattr(validator, 'host_env', lambda: None)
    monkeypatch.setattr(validator, 'Docker', lambda: object())
    monkeypatch.setattr(validator, 'environment', lambda d: {'final_environment': True})
    monkeypatch.setattr(validator, 'content_manifest', lambda p: 'fixed')
    monkeypatch.setattr(validator, 'restrict_seccomp', lambda p: p)
    monkeypatch.setattr(validator, 'seccomp_digest', lambda p: 'fixed')
    monkeypatch.setattr(validator, 'image_gate', result('G1', g1))
    monkeypatch.setattr(v2_r10_boundary, 'boundary_gate', result('G2', g2))
    monkeypatch.setattr(v2_r10_behavior, 'behavior_gate', result('G3', 'FAIL'))
    monkeypatch.setattr(main_v2, 'pilot', result('G4', 'PASS'))
    build, sec = tmp_path / 'build.json', tmp_path / 'sec.json'
    build.write_text('{}')
    sec.write_text('{}')
    out = tmp_path / 'report'
    argv = ['v2_validate', '--out', str(out), '--gates', 'G1,G2,G3,G4', '--build', str(build),
            '--seccomp-base', str(sec), '--scanner', str(tmp_path/'scanner'), '--scanner-sha256', 'a'*64, '--authorize-synthetic']
    monkeypatch.setattr(sys, 'argv', argv + (['--continue-independent'] if continues else []))
    assert validator.main() == 1
    report = json.loads((out/'validation.json').read_text())
    assert calls == expected
    assert report['production_ready'] is False and report['promotion'] is False
    if g1 == 'FAIL':
        assert all(report['gates'][g]['reason'] == 'G1-not-validated' for g in ('G2','G3','G4'))

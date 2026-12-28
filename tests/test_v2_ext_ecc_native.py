"""Offline V2 fixture contracts. A native binary is not used by these tests."""
import json

import pytest
from test_v2_ext_ecc_catalog import export as export_fixture

from scripts import v2_ext_ecc_native as native
from scripts.ecc_v2_extensions_port import worker

export = export_fixture


def test_every_case_has_a_fixed_native_launch(export):
    plans = native.plans(export())
    assert len(plans) == 52
    assert len({p['case'] for p in plans}) == 52
    assert sum(len(p['covers']) for p in plans) == 59
    for p in plans:
        cfg = p['config']
        assert 'providers' not in cfg
        assert 'plugins' not in cfg
        if p['kind'] != 'tools':
            assert set(cfg['commands']) == {p['command']}
            assert p['argument'] in p['expected']
            assert all(r['action'] not in ('shell', 'write', 'edit') for r in cfg['permissions'] if r['effect'] == 'allow')
            if p['child']:
                specialist = cfg['agents'][p['agent']]
                assert specialist['mode'] == 'subagent'
                assert {r['action'] for r in specialist['permissions'] if r['effect'] == 'allow'} == {'read', 'glob', 'grep'}


def test_docker_isolation_and_no_pull(tmp_path):
    image = 'sha256:' + 'a' * 64
    args = native.docker_args(image, tmp_path, 'v2-fixture')
    assert args[:2] == ['docker', 'run']
    for option, value in (('--network', 'none'), ('--pull', 'never'), ('--user', '1000:1000'), ('--cap-drop', 'ALL')):
        assert args[args.index(option) + 1] == value
    assert '--read-only' in args
    assert args.count('--mount') == 1
    assert args[args.index('--mount') + 1].endswith(',target=/v2-input,readonly')
    assert image in args
    with pytest.raises(ValueError):
        native.docker_args('latest', tmp_path, 'v2-fixture')


def test_summary_never_claims_unrun_cases(export):
    plans = native.plans(export())
    summary = native.summary(plans, {})
    assert summary['status'] == 'INCOMPLETE'
    assert summary['passed'] == 0
    assert summary['production_ready'] is False
    assert len(summary['cases']) == 59
    with pytest.raises(ValueError):
        native.summary(plans, {'not-a-case': {}})


def test_command_witness_must_match_target_and_link(export):
    p = next(p for p in native.plans(export()) if p['case'] == 'command:plan')
    f = worker.CommandFixture(p)
    f.parent_id = 'parent'
    msg = [{'role': 'user', 'content': p['expected']}, {'role': 'system', 'content': p['system']}]
    request = {'model': 'probe', 'messages': msg}
    meta = {'sessionID': 'child', 'kind': 'primary'}
    reply = json.loads(f.reply(request, meta))
    assert reply['choices'][0]['message']['content'] == p['marker']
    witness = {'event': 'v2-command', 'root': 'root', 'target': 'child', 'agent': p['agent'], 'command': p['command']}
    assert f.linked(witness)
    assert not f.linked({**witness, 'target': 'other'})
    assert not f.linked({**witness, 'root': 'child'})
    f.reply(request, {'sessionID': 'other', 'kind': 'primary'})
    assert not f.linked(witness)


def test_primary_command_uses_root_not_child(export):
    p = next(p for p in native.plans(export()) if p['case'] == 'command:learn')
    f = worker.CommandFixture(p)
    f.parent_id = 'parent'
    f.reply({'model': 'probe', 'messages': [{'role': 'user', 'content': p['expected']}, {'role': 'system', 'content': p['system']}]},
            {'sessionID': 'root', 'kind': 'primary'})
    witness = {'event': 'v2-command', 'root': 'root', 'target': 'root', 'agent': p['agent'], 'command': p['command']}
    assert f.linked(witness)
    assert not f.linked({**witness, 'root': 'different'})


def test_summary_checks_structured_native_witness(export):
    import hashlib

    plans = native.plans(export())
    p = next(p for p in plans if p['case'] == 'command:plan')
    proof = {'native_log_sha256': 'b' * 64, 'parent': 'parent',
             'verified': [{'name': 'v2-ecc-probe', 'id': 'call', 'result_sha256': 'c' * 64}],
             'command': {'event': 'v2-command', 'command': 'plan', 'agent': 'planner', 'root': 'root', 'target': 'child'},
             'target_provider_session': 'child', 'expanded_sha256': hashlib.sha256(p['expected'].encode()).hexdigest(),
             'system_sha256': hashlib.sha256(p['system'].encode()).hexdigest()}

    def row():
        return {'schema': 'v3-ecc-native-case/1', 'case': p['case'], 'covers': p['covers'],
                'source_manifest_sha256': p['source_manifest_sha256'], 'status': 'PASS', 'synthetic': True,
                'production_ready': False, 'real_inference_calls': 0, 'proof': proof,
                'witness_sha256': hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()}

    assert native.valid_result(p, row())
    result = native.summary(plans, {p['case']: row()})
    assert result['passed'] == 1 and result['status'] == 'INCOMPLETE'
    assert not native.valid_result(p, {**row(), 'real_inference_calls': False})
    assert not native.valid_result(p, {**row(), 'witness_sha256': 'a' * 64})
    proof['target_provider_session'] = 'unrelated'
    assert not native.valid_result(p, row())


def test_bundle_contains_only_fixed_inputs(export, tmp_path):
    plan = native.plans(export())[0]
    folder = tmp_path / 'input'
    native.prepare_bundle(folder, plan)
    files = {p.relative_to(folder).as_posix() for p in folder.rglob('*') if p.is_file()}
    assert len(files) == 17
    assert 'plan.json' in files
    assert 'worker.py' in files
    assert 'legacy/native_smoke.py' in files
    assert not any('test_' in p or '.env' in p for p in files)


def test_snapshot_refuses_symlinks_and_notices_edits(tmp_path):
    path = tmp_path / 'fixture.txt'
    path.write_text('before')
    before = worker.snapshot(tmp_path)
    path.write_text('after')
    assert worker.snapshot(tmp_path) != before
    (tmp_path / 'link').symlink_to(path)
    with pytest.raises(ValueError):
        worker.snapshot(tmp_path)

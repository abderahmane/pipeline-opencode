"""Redaction, ordering, host verdict and no-Docker failure of R11.0."""
import hashlib
import json

import pytest

from scripts import v2_ecc_joint_mac as joint


def event(kind, **fields):
    return joint.PREFIX + json.dumps({'event':kind, **fields}).encode() + b'\n'


def child(name):
    return event('CHILD_REQUEST', command=name) + event('CHILD_WAITED', command=name)


def events():
    return (event('BASELINE_RED') + child('plan') + event('DEVELOPMENT_RED') + child('tdd') + child('build-fix')
            + event('CORRECTION_GREEN') + child('code-review') + child('security') + event('COMMIT') + event('PASS'))


def native_report():
    names = ['ecc-command-probe','edit','changed-files','run-tests','check-coverage','dependency-analyzer',
             'format-code','lint-check','git-summary','security-audit','shell','ecc-command-probe','ecc-command-probe',
             'edit','shell','skill','ecc-memory-save','ecc-command-probe','ecc-command-probe','changed-files','ecc-memory-search']
    rows = [{'name':name,'id':f'call_ecc_{i:016x}','result_sha256':'f'*64} for i,name in enumerate(names)]
    calls = [{**row,'replayed':True,'result_matches':True} for row in rows]
    children = {name:'child-'+name for name in joint.COMMANDS}
    sources = (b'const answer = 1;\n', b'const answer = 2; console.log(answer);\n', b'const answer = 3; console.log(answer);\n')
    witnesses = [{'phase':phase,'exit':code,'source_sha256':hashlib.sha256(source).hexdigest(),
                  'test_sha256':'c'*64,'stdout':'ECC_R104_NPM_TEST_OK\n' if code == 0 else 'ECC_R110_TEST_RED\n','stderr':''}
                 for phase,code,source in zip(joint.PHASES[:3],(1,1,0),sources,strict=True)]
    return {'status':'PASS_R110_JOINT_OFFLINE','exit':0,'production_ready':False,'full_ecc_qualified':False,
            'setup':True,'effect_verified':True,'errors':[],'tool_callbacks':sorted(joint.TOOLS),'calls':calls[:19],
            'joint':{'test_codes':[1,1,0],'test_witnesses':witnesses,'production_ready':False,'scope':'synthetic-same-project-not-admitted-gateway',
                     'children_observed':sorted(joint.COMMANDS),'children_waited':sorted(joint.COMMANDS),'before':'a'*40,'after':'b'*40},
            'workflows':{'commands_ok':True,'memory_restored':True,'vault_persisted':True,
                         'native_initial':{'ok':True,'errors':[],'verified':rows[:19]},
                         'native_resumed':{'ok':True,'errors':[],'verified':rows[19:]},'restart_calls':calls[19:],
                         'linked_children':children,'completed_sessions':list(children.values()),
                         'provider_observations':{name:{'sessionID':sid,'template_seen':True,'agent_prompt_seen':True} for name,sid in children.items()}}}


def raw(report):
    return events() + json.dumps(report, indent=2).encode() + b'\n'


def test_progress_redacted_and_ordered():
    row = joint.progress(b'private source text\n' + event('BASELINE_RED') + event('CHILD_REQUEST', command='plan') + b'R110_EVENT {')
    assert row['children']['plan'] == 'REQUEST_OBSERVED'
    assert row['phase'] == 'BASELINE_RED'
    assert 'private source text' not in json.dumps(row)
    assert joint.progress(events())['phase'] == 'PASS'


@pytest.mark.parametrize('data', [event('COMMIT'), event('BASELINE_RED') + event('DEVELOPMENT_RED'),
    event('BASELINE_RED') + event('CHILD_WAITED', command='plan'), event('BASELINE_RED') + event('CHILD_REQUEST', command='secret'),
    event('BASELINE_RED') + event('CHILD_REQUEST', command='security'), events() + event('FAIL'),
    event('BASELINE_RED') + event('CHILD_REQUEST', command='plan', payload='secret')])
def test_progress_invalid_sequences(data):
    with pytest.raises(ValueError):
        joint.progress(data)


def test_host_final_requires_all_evidence():
    report = native_report()
    assert joint.final_report(raw(report), 0)['native_calls'] == 21
    with pytest.raises(ValueError):
        joint.final_report(raw(report), 1)
    report['workflows']['native_initial']['verified'][0]['id'] = 'call_ecc_ffffffffffffffff'
    with pytest.raises(ValueError):
        joint.final_report(raw(report), 0)


def test_host_final_rejects_wrong_child():
    report = native_report()
    report['workflows']['provider_observations']['plan']['sessionID'] = 'wrong'
    with pytest.raises(ValueError):
        joint.final_report(raw(report), 0)


def test_snapshot_requires_host_result_and_log_digest(tmp_path):
    root = tmp_path.resolve()
    root.chmod(0o700)
    data = raw(native_report())
    log = root/'native.log'
    log.write_bytes(data)
    log.chmod(0o600)
    assert joint.snapshot(root)['verdict'] == 'NOT_FINAL'
    result = root/'result.json'
    result.write_text(json.dumps({'status':'PASS_R110_JOINT_OFFLINE','exit':0,'native_log_sha256':hashlib.sha256(data).hexdigest()}))
    result.chmod(0o600)
    assert joint.snapshot(root)['verdict'] == 'PASS_R110_JOINT_OFFLINE'
    log.write_bytes(data + b'changed')
    with pytest.raises(ValueError):
        joint.snapshot(root)


def test_snapshot_refuses_public_or_linked_log(tmp_path):
    root = tmp_path.resolve()
    root.chmod(0o700)
    (root/'other').write_bytes(b'')
    (root/'native.log').symlink_to(root/'other')
    with pytest.raises(OSError):
        joint.snapshot(root)
    (root/'native.log').unlink()
    (root/'native.log').write_bytes(b'')
    (root/'native.log').chmod(0o644)
    with pytest.raises(ValueError):
        joint.snapshot(root)


def test_run_missing_image_fails_without_docker_run(tmp_path, monkeypatch):
    def missing(_):
        raise ValueError('missing')
    monkeypatch.setattr(joint, 'image_id', missing)
    assert joint.run_check(tmp_path) == 1
    archive = next(tmp_path.glob('*.zip'))
    import zipfile
    with zipfile.ZipFile(archive) as z:
        assert json.loads(z.read('result.json'))['status'] == 'FAIL_OR_INCONCLUSIVE'


def test_host_final_requires_immutable_test_witnesses():
    report = native_report()
    report['joint']['test_witnesses'][2]['test_sha256'] = 'd'*64
    with pytest.raises(ValueError):
        joint.final_report(raw(report), 0)

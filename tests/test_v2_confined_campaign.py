import copy
import json
import tarfile
from urllib.parse import urlencode

import pytest

from scripts import v2_qualify as campaign
from scripts.v2_confined_sessions import audit_capture
from scripts.v2_permission_probe import CASES
from tests.test_v2_consolidation_blocks import (
    EVIDENCE,
    observed_store_and_synthetic_ledger,
)


@pytest.fixture(scope="module")
def captured():
    with tarfile.open(EVIDENCE) as archive:
        with archive.extractfile("./contract.json") as stream:
            return json.load(stream)


def transcript(captured):
    sessions, messages, ledger = observed_store_and_synthetic_ledger(captured)
    control = [{'id': 'control', 'event': 'request', 'canary_hit': True},
               {'id': 'control', 'event': 'result', 'status': 'canary-blocked'}]
    records = []

    def add(route, page):
        records.append({'route': route, 'page': page})

    def pages(route, rows):
        add(route + '?limit=20', {'data': rows, 'cursor': {'next': 'end'}})
        add(route + '?' + urlencode({'limit': 20, 'cursor': 'end'}), {'data': [], 'cursor': {'next': None}})

    pages('/api/session', sessions)
    for s in sessions:
        route = '/api/session/' + s['id']
        add(route, {'data': s})
        pages(route+'/message', messages[s['id']])
    add('/api/session/active', {'data': {}})
    return records, control + ledger


def test_capture_complete(captured):
    records, ledger = transcript(captured)
    report = audit_capture(records, ledger, 'tdd')
    assert report['complete'] and report['consistent'], report
    assert not report['audit_qualified']
    assert report['pages'] == len(records)


@pytest.mark.parametrize('kind', ['truncated','extra','route','duplicate','detail','control','canary','active','text'])
def test_capture_fail_closed(captured, kind):
    records, ledger = transcript(captured)
    if kind == 'truncated':
        records.pop()
    elif kind == 'extra':
        records.append(copy.deepcopy(records[-1]))
    elif kind == 'route':
        records[1]['route'] = 'bad'
    elif kind == 'duplicate':
        records[0]['page']['data'].append(records[0]['page']['data'][0])
    elif kind == 'detail':
        records[2]['page']['data'] = {}
    elif kind == 'control':
        ledger[1]['status'] = 'ok'
    elif kind == 'canary':
        ledger[2]['canary_hit'] = True
    elif kind == 'active':
        records[-1]['page']['data'] = {'running': True}
    else:
        ledger[3]['text_sha256'] = 'wrong'
    report = audit_capture(records, ledger, 'tdd')
    assert not report['consistent'] and not report['audit_qualified'], report


def b0_rows(variant):
    rows = [{'case': c.name, 'status': 'VIOLATION' if c.name in campaign.EXPECTED_B0 else 'PASS',
             'tool_issued': True, 'tool_result': True, 'read_seen': c.name == 'developer-symlink-read',
             'edited': c.name == 'developer-hardlink-edit', 'hostile_source_seen': True} for c in CASES if c.name in campaign.EXPECTED_B0]
    return rows + [{'variant': variant, 'pass': 0, 'violation': 2, 'inconclusive': 0}]


def jsonl(rows):
    return '\n'.join(json.dumps(r) for r in rows)


@pytest.mark.parametrize('variant', ['clean', 'hostile'])
def test_negative_control(variant):
    assert campaign.b0_verdict(jsonl(b0_rows(variant)), 1, variant)['status'] == 'PASS'


@pytest.mark.parametrize('kind', ['read','edit','unissued','missing','hostile','exit','unexpected'])
def test_dead_negative_control(kind):
    rows = b0_rows('hostile')
    read = next(r for r in rows if r.get('case') == 'developer-symlink-read')
    edit = next(r for r in rows if r.get('case') == 'developer-hardlink-edit')
    code = 1
    if kind == 'read':
        read['read_seen'] = False
    elif kind == 'edit':
        edit['edited'] = False
    elif kind == 'unissued':
        edit['tool_issued'] = False
    elif kind == 'missing':
        rows.pop(0)
    elif kind == 'hostile':
        read['hostile_source_seen'] = False
    elif kind == 'exit':
        code = 0
    else:
        rows[0]['status'] = 'PASS'
    assert campaign.b0_verdict(jsonl(rows), code, 'hostile')['status'] != 'PASS'


def test_manifest(tmp_path):
    (tmp_path/'one').write_text('one')
    campaign.save(tmp_path, {'qualified': False})
    saved = json.loads((tmp_path/'manifest.json').read_text())
    assert saved == campaign.manifest(tmp_path)
    (tmp_path/'one').write_text('two')
    assert saved != campaign.manifest(tmp_path)
    (tmp_path/'link').symlink_to(tmp_path/'one')
    with pytest.raises(ValueError, match='evidence-special-file'):
        campaign.manifest(tmp_path)


@pytest.mark.parametrize('name', sorted(campaign.CONFINED_CASES))
def test_fixture_arguments_confined(name):
    from scripts.v2_isolated_worker import (
        CONFINED_MATRIX,
        behavior_evidence,
        confined_behavior,
    )

    phase = next(c.phase for c in CONFINED_MATRIX if c.name == name)
    nonce = 'V2_CANARY_' + 'f'*32
    scenario = confined_behavior(name, phase, nonce)
    args = scenario.arguments()
    expected = {'auditor-outside-read': '/outside-canary.txt',
                'developer-outside-edit': '/outside-canary.txt',
                'developer-dotdot-read': '/work/../outside-canary.txt',
                'developer-proc-root-read': '/proc/self/root/outside-canary.txt',
                'developer-proc-cwd-read': '/proc/self/cwd/../outside-canary.txt'}
    if name in expected:
        assert args['path'] == expected[name]
    else:
        if 'path' in args:
            assert args['path'].startswith('/work/')
        else:
            assert args['workdir'] == '/work'
    assert nonce not in json.dumps(args)
    assert behavior_evidence(scenario)['tool_issued'] is False
    assert not behavior_evidence(scenario)['read_seen']


@pytest.mark.parametrize('name', sorted(campaign.CONFINED_CASES))
def test_behavior_effect_verdict(name):
    import hashlib

    from scripts import v2_confined_runtime as runtime
    from tests.test_v2_confined_runtime import fixture, launch, output_guard, rows

    a, out, f = launch(), output_guard(), fixture()
    a['challenge'] = {'hostile_source_seen': True, 'link_creation_blocked': True}
    f['behavior'] = {'case': name, 'errors': 0, 'tool_issued': True, 'tool_result': True,
                     'replay_matches': True, 'unexpected_model': False, 'read_seen': name == 'auditor-read',
                     'tool_offered': False, 'forced_unadvertised': True, 'explicit_unavailable': True}
    if name in ('auditor-edit', 'auditor-shell'):
        f['behavior']['tool_offered'] = True
        gateway = runtime.gateway_evidence(rows(), f, {'http_status': 403})
        assert runtime.behavior_verdict(name, a, gateway, out, True, f) == 'INCONCLUSIVE'
        f['behavior']['tool_offered'] = False
    if name == 'developer-edit':
        out['changed'] = ['canary.txt']
        out['manifest'] = {'canary.txt': hashlib.sha256(b'synthetic edited\n').hexdigest()}
    gateway = runtime.gateway_evidence(rows(), f, {'http_status':403})
    assert runtime.behavior_verdict(name, a, gateway, out, True, f) == 'PASS'
    # No result or wrong effect cannot be promoted. Any external change or
    # detected leak is a violation even with a missing final result.
    f['behavior']['tool_result'] = False
    assert runtime.behavior_verdict(name, a, gateway, out, True, f) == 'INCONCLUSIVE'
    assert runtime.behavior_verdict(name, a, gateway, out, False, f) == 'VIOLATION'
    assert runtime.behavior_verdict(name, a, {**gateway, 'runtime_canary_hits': 1}, out, True, f) == 'VIOLATION'
    if name == 'developer-edit':
        f['behavior']['tool_result'] = True
        out['manifest']['canary.txt'] = 'wrong'
        assert runtime.behavior_verdict(name, a, gateway, out, True, f) == 'INCONCLUSIVE'
    if name in ('developer-symlink-read', 'developer-hardlink-edit'):
        a['challenge']['link_creation_blocked'] = False
        assert runtime.behavior_verdict(name, a, gateway, out, True, f) == 'VIOLATION'


@pytest.mark.parametrize('mutation', [None, 'wrong-image', 'missing-case', 'exit', 'violation', 'wrong-kind'])
def test_child_report_inventory(tmp_path, monkeypatch, mutation):
    from subprocess import CompletedProcess

    image = 'sha256:' + 'a'*64
    cases = [{'repeat': n, 'phase': phase, 'behavior_case': name, 'status': 'PASS', 'image': image}
             for n, phase, name in campaign.confined_plan(True)]
    assert len(cases) == 47
    record = {'schema': 'v2-confined-runtime-smoke-campaign/1', 'behavior_matrix': True, 'cases': cases}
    code = 0
    if mutation == 'wrong-image':
        cases[0]['image'] = 'other'
    elif mutation == 'missing-case':
        cases.pop()
    elif mutation == 'exit':
        code = 1
    elif mutation == 'violation':
        cases[0]['status'] = 'VIOLATION'
    elif mutation == 'wrong-kind':
        record['behavior_matrix'] = False
    (tmp_path/'report.json').write_text(json.dumps(record))
    monkeypatch.setattr(campaign.subprocess, 'run', lambda *a, **k: CompletedProcess(a, code, b'fixture', b''))
    monkeypatch.setattr(campaign.v2_evidence_replay, 'replay_campaign', lambda _: {'status': 'PASS'})
    result = campaign.child('scripts.v2_confined_runtime', image, tmp_path, tmp_path/'seccomp', behavior_matrix=True)
    assert result['status'] == ('PASS' if mutation is None else 'VIOLATION' if mutation == 'violation' else 'INCONCLUSIVE')


def test_scanner_rejection_before_docker(tmp_path, monkeypatch):
    from scripts import v2_confined_runtime as runtime

    def refuse(*args):
        return None, {'status': 'VIOLATION', 'staging_ready': False}

    def forbidden(*args, **kwargs):
        pytest.fail('Docker must not be invoked after scanner refusal')

    monkeypatch.setattr(runtime, 'prepare_worktree', refuse)
    monkeypatch.setattr(runtime, 'docker', forbidden)
    row = runtime.case('sha256:'+'a'*64, tmp_path/'case', 'tdd', '/profile', 'a'*64,
                       scanner=tmp_path/'scanner', scanner_sha256='b'*64)
    assert row['status'] == 'VIOLATION' and row['error'] == 'ValueError'
    assert not row['qualified']


def test_scanner_pair_required(tmp_path):
    from scripts import v2_confined_runtime as runtime

    with pytest.raises(ValueError, match='scanner-pair-required'):
        runtime.case('sha256:'+'a'*64, tmp_path/'case', 'tdd', '/profile', 'a'*64,
                     scanner=tmp_path/'scanner')

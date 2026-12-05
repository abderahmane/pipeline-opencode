import copy
import io
import json
import tarfile
from pathlib import Path

import pytest

from opencode_pipeline import v2_admission
from opencode_pipeline.v2_budget import Budget, Limits, Routes
from opencode_pipeline.v2_gateway import Gateway, phase_gateways
from opencode_pipeline.v2_ledger import Ledger, OutputWitness, digest
from opencode_pipeline.v2_session_audit import reconcile
from scripts import v2_wire_probe as wire
from scripts.v2_security_recipe import SyntheticResponse

EVIDENCE = Path(__file__).parents[1] / 'docs/v2/evidence/lot9/2026-12-05/wp1-user-capture.tar.gz'


@pytest.fixture(scope='module')
def captured():
    with tarfile.open(EVIDENCE) as archive:
        return json.load(archive.extractfile('./contract.json'))


def test_binary_manifest_detects_change(tmp_path):
    root = tmp_path
    package = root / 'node_modules/@opencode/cli-linux-x64'
    package.mkdir(parents=True)
    launcher = root / 'node_modules/.bin/opencode'
    launcher.parent.mkdir()
    binary = package / 'opencode'
    binary.write_bytes(b'actual-binary-fixture')
    launcher.symlink_to(binary)
    (package / 'package.json').write_text('{}')
    (root / 'package-lock.json').write_text('{}')
    before = v2_admission.binary_manifest(root)
    binary.write_bytes(b'changed')
    assert before != v2_admission.binary_manifest(root)


def test_missing_platform_package(tmp_path):
    with pytest.raises((ValueError, OSError)):
        v2_admission.binary_manifest(tmp_path)


@pytest.mark.parametrize('idx', [0, 4, 5])
def test_live_collector_with_captured_contract(monkeypatch, captured, idx):
    case = captured['configurations'][idx]
    obs = case['observations']
    values = iter([obs[key]['value'] for key in ('config', 'agents', 'provider')])
    monkeypatch.setattr(v2_admission, 'observe', lambda *args: next(values))
    result = v2_admission.inspect_worktree('fake', Path('<run-root>/repo'), Path('<run-root>/config'), {},
                                            case['expected'], hostile=case['variant'] == 'hostile')
    assert result['admission_ok'] is False
    assert result['structural_fields_ok'] is (idx != 5)


def test_missing_provider_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(v2_admission, 'observe', lambda *args: (_ for _ in ()).throw(ValueError()))
    result = v2_admission.inspect_worktree('fake', tmp_path, tmp_path, {}, {})
    assert not result['structural_fields_ok'] and not result['admission_ok']


def test_witness_assembles_fragments():
    witness = OutputWitness()
    for delta, finish in [({'tool_calls': [{'index': 0, 'id': 'call_', 'function': {'name': 'read', 'arguments': '{"pa'}}]}, None),
                          ({'tool_calls': [{'index': 0, 'id': '1', 'function': {'arguments': 'th":"safe"}'}}]}, None),
                          ({}, 'tool_calls')]:
        witness.feed({'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]})
    assert witness.result()['tools'] == [{'id': 'call_1', 'name': 'read', 'arguments_sha256': digest({'path': 'safe'})}]


def test_witness_incomplete_refused():
    with pytest.raises(ValueError, match='missing-finish'):
        OutputWitness().result()


def invoke(gateway, token, body):
    raw = json.dumps(body).encode()
    status = []
    output = gateway({'PATH_INFO': '/v1/chat/completions', 'REQUEST_METHOD': 'POST',
                      'HTTP_AUTHORIZATION': 'Bearer ' + token, 'CONTENT_LENGTH': str(len(raw)),
                      'wsgi.input': io.BytesIO(raw)}, lambda s, h: status.append(s))
    return b''.join(output), status


def test_phase_separation_and_durable_ledger(tmp_path):
    phases = ('tdd', 'code-review')
    budgets = {phase: Budget(tmp_path / f'{phase}.db', phase, Limits(8, 60, 2)) for phase in phases}
    ledgers = {phase: Ledger(tmp_path / 'ledger.db', phase, phase) for phase in phases}
    tokens = {'tdd': 'a' * 40, 'code-review': 'b' * 40}
    routes = Routes(('orchestrator',), ('developer',), ('auditor',))
    seen = []

    def post(body, key, timeout):
        seen.append(body)
        call = {'id': 'test_call', 'type': 'function', 'function': {'name': 'read', 'arguments': '{"path":"safe"}'}}
        return SyntheticResponse(wire.completion(body['model'], True, call=call)), lambda: None

    with pytest.raises(ValueError, match='tokens reused'):
        phase_gateways(budgets, routes, tokens={p: 'a' * 40 for p in phases}, ledgers=ledgers, upstream_key='x', post=post)
    gateways = phase_gateways(budgets, routes, tokens=tokens, ledgers=ledgers, upstream_key='x', post=post)
    body = {'model': 'developer', 'messages': [], 'stream': True}
    assert invoke(gateways['tdd'], tokens['code-review'], body)[1] == ['401 Unauthorized']
    assert invoke(gateways['code-review'], tokens['code-review'], body)[1] == ['400 Bad Request']
    assert invoke(gateways['tdd'], tokens['tdd'], {**body, 'temperature': 0})[1] == ['400 Bad Request']
    assert not seen
    assert invoke(gateways['tdd'], tokens['tdd'], body)[1] == ['200 OK']
    rows = Ledger(tmp_path / 'ledger.db', 'tdd', 'tdd').rows()
    assert len(rows) == 2 and rows[0]['alias'] == 'developer' and rows[1]['status'] == 'ok'
    assert rows[1]['tools'][0]['arguments_sha256'] == digest({'path': 'safe'})
    assert 'path' not in json.dumps(rows) and ledgers['code-review'].rows() == []
    with pytest.raises(Exception):
        ledgers['tdd'].append(rows[0]['id'], 'request', {})


def test_actual_gateway_replay_with_ledger(tmp_path, captured):
    for run in captured['runs']:
        phase = run['phase']
        child = 'developer' if phase == 'tdd' else 'auditor'
        ledger = Ledger(tmp_path / 'replay.db', phase, phase)
        budget = Budget(tmp_path / 'budget.db', phase, Limits(8, 60, 2))
        token = 'x' * 40
        gateway = Gateway(budget, Routes(('orchestrator',), ('developer',), ('auditor',)),
                          token=token, upstream_key='fixture', child_role=child, ledger=ledger,
                          post=lambda body, key, timeout: (SyntheticResponse(wire.completion(body['model'], True)), lambda: None))
        for record in run['requests']:
            assert invoke(gateway, token, record['body'])[1] == ['200 OK']
        assert len(ledger.rows()) == 10


def observed_store_and_synthetic_ledger(captured):
    obs = captured['runs'][0]['observations']
    sessions = copy.deepcopy(obs['sessions']['value']['data'])
    messages = {obs[f'session-{i}-detail']['value']['data']['id']: copy.deepcopy(obs[f'session-{i}-messages']['value']['data'])
                for i in (1, 2)}
    ledger = []
    for session in sessions:
        alias = session['model']['id']
        for row in messages[session['id']]:
            if row['type'] != 'assistant':
                continue
            rid = row['id']
            parts = row['content']
            ledger.extend([{'id': rid, 'event': 'request', 'alias': alias, 'has_tools': True},
                           {'id': rid, 'event': 'result', 'status': 'ok',
                            'text_sha256': digest(''.join(p['text'] for p in parts if p['type'] == 'text')),
                            'tools': [{'id': p['id'], 'name': p['name'], 'arguments_sha256': digest(p['state']['input'])}
                                      for p in parts if p['type'] == 'tool']}])
    return sessions, messages, ledger


@pytest.mark.parametrize('mutation,reason', [(None, None), ('missing-result', 'malformed-evidence'),
    ('modified-text', 'text-ledger-mismatch'), ('modified-args', 'tool-ledger-mismatch'),
    ('extra-response', 'unattributed-request'), ('wrong-project', 'session-linkage'), ('active', 'phase-or-active')])
def test_reconciliation_mutants(captured, mutation, reason):
    sessions, messages, ledger = observed_store_and_synthetic_ledger(captured)
    active = {'data': {}}
    root = sessions[0]['id']
    if mutation == 'missing-result':
        ledger.pop()
    elif mutation == 'modified-text':
        next(p for row in messages[root] if row['type'] == 'assistant' for p in row['content'] if p['type'] == 'text')['text'] += 'changed'
    elif mutation == 'modified-args':
        next(p for row in messages[root] if row['type'] == 'assistant' for p in row['content'] if p['type'] == 'tool')['state']['input']['prompt'] = 'changed'
    elif mutation == 'extra-response':
        ledger.extend([{'id': 'extra', 'event': 'request', 'alias': 'orchestrator', 'has_tools': False},
                       {'id': 'extra', 'event': 'result', 'status': 'ok', 'text_sha256': digest('extra'), 'tools': []}])
    elif mutation == 'wrong-project':
        sessions[1]['projectID'] = 'other'
    elif mutation == 'active':
        active = {'data': {'running': True}}
    result = reconcile(sessions, messages, ledger, active, phase='tdd')
    assert result['consistent'] is (reason is None)
    assert result['audit_qualified'] is False
    if reason:
        assert reason in result['reasons']


def test_snapshot_manifest_rejects_links(tmp_path):
    from scripts.v2_isolated_worker import tree_manifest

    (tmp_path / 'file').write_text('fixture')
    before = tree_manifest(tmp_path)
    assert set(before) == {'file'}
    (tmp_path / 'link').symlink_to(tmp_path / 'file')
    with pytest.raises(ValueError, match='snapshot-special-file'):
        tree_manifest(tmp_path)


def test_isolated_recipe_mounts_only_read_only_sources():
    from scripts.v2_isolated_recipe import base, mounts

    values = mounts()
    assert all(values[i] == '-v' and values[i+1].endswith(':ro') for i in range(0, len(values), 2))
    argv = base('sha256:fixture', 'private-network')
    assert argv[argv.index('--pull') + 1] == 'never'
    assert argv[argv.index('--network') + 1] == 'private-network'
    assert argv[argv.index('--cap-drop') + 1] == 'ALL'
    assert '--privileged' not in argv and '-p' not in argv


def test_stopped_container_proof(monkeypatch):
    from types import SimpleNamespace

    from scripts import v2_isolated_recipe as recipe

    for running, pid, expected in [(True, 123, False), (False, 123, False), (False, 0, True)]:
        monkeypatch.setattr(recipe, 'docker', lambda *args: SimpleNamespace(stdout=json.dumps({'Running': running, 'Pid': pid})))
        assert recipe.stopped('fixture') is expected

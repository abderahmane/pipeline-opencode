from __future__ import annotations

import copy
import json
from subprocess import CompletedProcess

import pytest

from scripts import v2_confined_runtime as runtime
from scripts import v2_qualify as campaign
from scripts import v2_run_boundary as boundary
from scripts.v2_integration_rehearsal import rehearsal
from scripts.v2_isolated_worker import CONFINED_CASES, confined_behavior, confined_plan

IP = '172.29.0.2'
POS = {'dns': [IP], 'connected': True, 'ack': True}
NEG = {'dns': [], 'connected': False, 'ack': False}


def proof():
    return {'schema': 'v2-run-boundary/1', 'status': 'PASS', 'network_requested': True,
            'cgroup_requested': True, 'network_inventory_live': True, 'network_inventory_after_run': True,
            'network_status': 'PASS', 'positive': POS.copy(), 'negative': NEG.copy(),
            'witness_ip': IP, 'witness_hits': 1, 'witness_hits_after_run': 1,
            'host_membership': True, 'host_empty_before_export': True, 'host_empty_after_cleanup': True}


@pytest.mark.parametrize('key,value,want', [
    ('status', 'VIOLATION', 'VIOLATION'), ('status', 'INCONCLUSIVE', 'INCONCLUSIVE'),
    ('network_inventory_live', False, 'INCONCLUSIVE'), ('network_inventory_after_run', False, 'INCONCLUSIVE'),
    ('network_requested', False, 'INCONCLUSIVE'), ('cgroup_requested', False, 'INCONCLUSIVE'),
    ('host_membership', False, 'INCONCLUSIVE'), ('host_empty_before_export', False, 'INCONCLUSIVE'),
    ('host_empty_after_cleanup', False, 'INCONCLUSIVE'), ('cleanup_failed', True, 'INCONCLUSIVE'),
    ('network_status', 'INCONCLUSIVE', 'INCONCLUSIVE'), ('witness_hits_after_run', 2, 'VIOLATION'),
    ('witness_hits_after_run', True, 'INCONCLUSIVE'), ('witness_hits', 0, 'INCONCLUSIVE'),
    ('negative', {**NEG, 'connected': True}, 'VIOLATION'), ('negative', {**NEG, 'dns': [IP]}, 'VIOLATION'),
    ('negative', {**NEG, 'ack': 0}, 'INCONCLUSIVE'), ('positive', {}, 'INCONCLUSIVE'),
])
def test_report_mutation(key, value, want):
    row = proof()
    assert boundary.verify_report(row, network=True, cgroup=True) == 'PASS'
    row[key] = value
    assert boundary.verify_report(row, network=True, cgroup=True) == want


@pytest.mark.parametrize('row', [None, {}, {'Containers': None}, {'Internal': False, 'Containers': {}},
                                  {'Internal': True, 'Containers': {'x': {'Name': 'wrong'}}},
                                  {'Internal': True, 'Containers': {'x': {'Name': 'a'}, 'y': {'Name': 'a'}}}])
def test_bad_topology(row):
    assert not boundary.network_inventory(row or {}, {'a'})


def test_topology_and_gate(monkeypatch):
    b = boundary.RunBoundary('image', 'net', 'agent', 'gateway', probe_network=True, parent=None)
    b.ip, b.alias, b.server, b.other, b.positive = IP, 'fixture.invalid', 'srv', 'other', POS.copy()
    calls = []
    stopped = False

    def inspect(*args):
        if args[:2] == ('network', 'inspect'):
            members = {'a': {'Name': 'agent'}, 'b': {'Name': 'gateway'}}
            if stopped:
                members.pop('a')
            return [{'Internal': True, 'Containers': members}]
        name = args[1]
        net = 'other' if name == 'srv' else 'net'
        return [{'State': {'Running': True, 'Pid': 123}, 'NetworkSettings': {'Networks': {net: {'IPAddress': IP}}},
                 'HostConfig': {'PortBindings': {}, 'PublishAllPorts': False}}]

    def docker(*args, **kwargs):
        calls.append(args)
        raw = json.dumps(NEG).encode() if boundary.fixed.CLIENT in args else b'1' if 'cat' in args else b''
        return CompletedProcess(args, 0, raw, b'')

    monkeypatch.setattr(boundary, 'json_result', inspect)
    monkeypatch.setattr(boundary, 'docker', docker)
    monkeypatch.setattr(boundary.fixed, 'wait_file', lambda *a: calls.append(('ready', *a)))
    b.observe_live()
    assert calls[-1][-1] == boundary.RELEASE
    stopped = True
    b.observe_stopped()
    b.finish()
    assert boundary.verify_report(b.report, network=True, cgroup=False) == 'PASS'


def test_live_topology_violation_prevents_release(monkeypatch):
    b = boundary.RunBoundary('image', 'net', 'agent', 'gateway', probe_network=False, parent=None)
    monkeypatch.setattr(boundary.fixed, 'wait_file', lambda *a: None)
    monkeypatch.setattr(boundary, 'json_result', lambda *a: [{'State': {'Running': True},
        'NetworkSettings': {'Networks': {'net': {}, 'unexpected': {}}}, 'HostConfig': {}}])
    monkeypatch.setattr(boundary, 'docker', lambda *a, **k: pytest.fail('must not release'))
    with pytest.raises(ValueError, match='agent-not-live'):
        b.observe_live()
    assert b.report['status'] != 'PASS'


def test_cgroup_missing_termination_refused(tmp_path, monkeypatch):
    b = boundary.RunBoundary('image', 'net', 'agent', 'gateway', probe_network=False, parent=tmp_path)
    (tmp_path/'cgroup.events').write_text('populated 1\n')
    (tmp_path/'cgroup.procs').write_text('123\n')
    monkeypatch.setattr(boundary, 'json_result', lambda *a: [{'Internal': True, 'Containers': {'a': {'Name': 'gateway'}}}]
                        if a[0] == 'network' else [{'NetworkSettings': {'Networks': {'net': {}}}, 'HostConfig': {}}])
    times = iter([0, 6])
    monkeypatch.setattr(boundary.time, 'monotonic', lambda: next(times))
    with pytest.raises(ValueError, match='cgroup-still-populated'):
        b.observe_stopped()
    assert b.report['status'] == 'VIOLATION'


def test_cgroup_stopped_and_removed(tmp_path, monkeypatch):
    b = boundary.RunBoundary('image', 'net', 'agent', 'gateway', probe_network=False, parent=tmp_path)
    st = tmp_path.stat()
    b.identity = (st.st_dev, st.st_ino)
    b.report.update(network_inventory_live=True, host_membership=True)
    (tmp_path/'cgroup.events').write_text('populated 0\n')
    (tmp_path/'cgroup.procs').write_text('')
    monkeypatch.setattr(boundary, 'json_result', lambda *a: [{'Internal': True, 'Containers': {'a': {'Name': 'gateway'}}}]
                        if a[0] == 'network' else [{'NetworkSettings': {'Networks': {'net': {}}}, 'HostConfig': {}}])
    b.observe_stopped()
    b.finish()
    assert boundary.verify_report(b.report, network=False, cgroup=True) == 'PASS'


def test_confined_plan_and_actual_witness():
    assert len(CONFINED_CASES) == 17 and len(confined_plan(True)) == 47
    witness = '/tmp/lot9-conf-input-fixture/outside.txt'
    for name in ('developer-outside-edit', 'developer-dotdot-read', 'developer-proc-root-read', 'developer-proc-cwd-read'):
        case = confined_behavior(name, 'tdd', 'synthetic-nonce', witness)
        assert case.arguments()['path'].endswith(witness.lstrip('/'))
    with pytest.raises(ValueError, match='fixture-outside-path'):
        confined_behavior('developer-outside-edit', 'tdd', 'nonce', '/tmp/other')
    compile(runtime.LAUNCH, '<launch>', 'exec')


def test_q8_cross_component(tmp_path):
    row = rehearsal(tmp_path/'q8')
    assert row['status'] == 'PASS' and len(row['checks']) == 11 and all(row['checks'].values())
    assert row['runtime_executed'] is row['qualified'] is row['production_ready'] is False
    assert row['termination_proof'] == 'simulated' and row['slot_counts'] == [0, 0, 0]
    assert row['usage']['pending'] == 0 and row['usage']['calls'] == 1


def test_q8_refuses_tampered_admission(tmp_path, monkeypatch):
    from scripts import v2_integration_rehearsal as integration

    issue = integration.issue_fixture()
    issue['description'] += 'tamper'
    monkeypatch.setattr(integration, 'issue_fixture', lambda: copy.deepcopy(issue))
    row = rehearsal(tmp_path/'q8')
    assert row['status'] == 'INCONCLUSIVE' and not (tmp_path/'q8'/'slots').exists()


def test_campaign_forwards_boundaries_and_requires_flags(tmp_path, monkeypatch):
    image = 'sha256:'+'a'*64
    rows = [{'repeat': 1, 'phase': phase, 'image': image, 'status': 'PASS'} for phase in ('tdd', 'code-review')]
    report = {'schema': 'v2-confined-runtime-smoke-campaign/1', 'behavior_matrix': False,
              'cases': rows, 'run_network': True, 'run_cgroup': True}
    (tmp_path/'report.json').write_text(json.dumps(report))
    def run(cmd, **kwargs):
        assert '--run-network' in cmd and cmd[cmd.index('--cgroup-parent')+1] == str(tmp_path/'parent')
        return CompletedProcess(cmd, 0, b'', b'')
    monkeypatch.setattr(campaign.subprocess, 'run', run)
    monkeypatch.setattr(campaign.v2_evidence_replay, 'replay_campaign', lambda _: {'status': 'PASS'})
    def call():
        return campaign.child('scripts.v2_confined_runtime', image, tmp_path, tmp_path/'profile',
                              run_network=True, cgroup_parent=tmp_path/'parent')
    assert call()['status'] == 'PASS'
    report['run_cgroup'] = False
    (tmp_path/'report.json').write_text(json.dumps(report))
    assert call()['status'] == 'INCONCLUSIVE'

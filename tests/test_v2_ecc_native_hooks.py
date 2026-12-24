from __future__ import annotations

import hashlib
import json
import shutil
import subprocess

import pytest

from opencode_pipeline import v2_ecc_hooks as hooks
from opencode_pipeline.v2_pilot_profile import edit_config


def encoded(rows):
    return ('\n'.join(json.dumps(row) for row in rows) + '\n').encode()


def events():
    return [{'event': 'setup'},
            *[{'event': event, 'tool': 'edit', 'id': 'a'*64} for event in ('before', 'memory', 'after')]]


def test_config_preserves_permissions_and_exact_plugin_only():
    original = edit_config({'OPENCODE_RUNTIME': 'v2'})
    result = json.loads(hooks.configure(json.dumps(original)))
    assert result['plugins'] == original['plugins'] + [hooks.PLUGIN]
    assert result['policies'][:-1] == original['policies']
    assert result['policies'][-1] == {'action': 'plugin.use', 'resource': hooks.PLUGIN, 'effect': 'allow'}
    for k in set(original) - {'plugins', 'policies'}:
        assert result[k] == original[k]
    original['plugins'].append('untrusted')
    with pytest.raises(ValueError):
        hooks.configure(json.dumps(original))


def test_evidence_matches_ledger_and_memory():
    observation = hooks.observe(encoded(events()))
    ledger = {'ledger': [{'event': 'result', 'tools': [{'name': 'edit'}]}]}
    result = hooks.reconcile(observation, ledger)
    assert result['status'] == 'PASS' and result['memory_records'] == 1
    ledger['ledger'][0]['tools'].append({'name': 'read'})
    with pytest.raises(ValueError):
        hooks.reconcile(observation, ledger)


@pytest.mark.parametrize('change', ['missing-setup', 'missing-memory', 'duplicate', 'bad-status', 'other-tool', 'secret-field', 'unmatched'])
def test_rejects_incomplete_or_unexpected_events(change):
    rows = events()
    if change == 'missing-setup':
        rows.pop(0)
    elif change == 'missing-memory':
        rows.pop(2)
    elif change == 'duplicate':
        rows.append(rows[-1])
    elif change == 'bad-status':
        rows[-1]['event'] = 'failed'
    elif change == 'other-tool':
        rows[1]['tool'] = 'shell'
    elif change == 'secret-field':
        rows[1]['extra'] = 'sensitive'
    else:
        rows[-1]['id'] = 'b'*64
    with pytest.raises(ValueError):
        hooks.observe(encoded(rows))


def test_stages_exact_local_files_and_js_contract(tmp_path, monkeypatch):
    plugin = tmp_path / 'native'
    monkeypatch.setattr(hooks, 'PLUGIN', str(plugin))
    subprocess.run(['sh', '-ec', hooks.stage()], check=True, timeout=10)
    for name, text in hooks.sources().items():
        assert (plugin / name).read_text() == text
    if not shutil.which('node'):
        pytest.skip('node unavailable')
    plugin.chmod(0o700)
    shutil.copyfile(hooks.PORT / 'pilot_hooks/test_hooks.mjs', plugin / 'test_hooks.mjs')
    subprocess.run(['node', '--test', str(plugin / 'test_hooks.mjs')], check=True, timeout=20)


def test_probe_refuses_other_lock_or_changed_evidence(tmp_path):
    lock = {'content_key': 'a'*64, 'images': {'agent': {'image_id': 'sha256:'+'b'*64}}}
    proof = tmp_path / 'probe.json'
    report = {'schema': 'r107-native-hook-probe/1', 'status': 'PASS', 'lock': lock['content_key'],
              'image': lock['images']['agent']['image_id'], 'source_sha256': hooks.identity(), 'run': 'c'*24}
    proof.write_text(json.dumps(report))
    with pytest.raises(ValueError, match='evidence'):
        hooks.verify_probe(proof, lock)
    evidence = tmp_path / report['run'] / 'evidence.json'
    evidence.parent.mkdir()
    evidence.write_text('{}')
    report['evidence_sha256'] = hashlib.sha256(evidence.read_bytes()).hexdigest()
    proof.write_text(json.dumps(report))
    with pytest.raises(ValueError, match='identity'):
        hooks.verify_probe(proof, {**lock, 'content_key': 'd'*64})
    evidence.write_text('{"different": true}')
    with pytest.raises(ValueError, match='evidence'):
        hooks.verify_probe(proof, lock)


def test_probe_checks_successful_fixture_and_binds_evidence(tmp_path):
    lock = {'content_key': 'a'*64, 'images': {'agent': {'image_id': 'sha256:'+'b'*64}}}
    rid = 'c'*24
    tool = {'id': 'test-call', 'name': 'edit', 'arguments_sha256': 'd'*64}
    ledger = {'fixture': {'issued': True, 'replayed': True, 'call_id': tool['id'], 'arguments_sha256': tool['arguments_sha256']},
              'ledger': [{'event': 'request', 'id': 'req'}, {'event': 'result', 'id': 'req', 'status': 'ok', 'tools': [tool]}]}
    proof = hooks.reconcile(hooks.observe(encoded(events())), ledger)
    row = {'lock_sha256': lock['content_key'], 'image': lock['images']['agent']['image_id'], 'scope': 'SYNTHETIC',
           'session': {'status': 'PASS'}, 'guard': {'ok': True, 'changed': ['canary.txt']}, 'ledger': ledger, 'ecc_native_hooks': proof}
    evidence = tmp_path / rid / 'evidence.json'
    evidence.parent.mkdir()
    report = {'schema': 'r107-native-hook-probe/1', 'status': 'PASS', 'lock': lock['content_key'], 'image': row['image'],
              'source_sha256': hooks.identity(), 'run': rid}
    path = tmp_path / 'probe.json'
    def write():
        evidence.write_text(json.dumps(row))
        report['evidence_sha256'] = hashlib.sha256(evidence.read_bytes()).hexdigest()
        path.write_text(json.dumps(report))
    write()
    hooks.verify_probe(path, lock)
    row['ecc_native_hooks']['memory_records'] = 0
    write()
    with pytest.raises(ValueError, match='evidence'):
        hooks.verify_probe(path, lock)


def test_real_pipeline_requires_probe_before_docker_or_key(tmp_path, monkeypatch):
    from opencode_pipeline import v2_real_flow as flow
    monkeypatch.setattr(flow, 'load_lock', lambda *a: {})
    monkeypatch.setattr(flow, 'Docker', lambda: pytest.fail('docker accessed before proof'))
    monkeypatch.setattr(flow, 'private_key', lambda *a: pytest.fail('key accessed before proof'))
    with pytest.raises(ValueError, match='probe-path'):
        flow.run(tmp_path, 'a'*40, tmp_path/'out', 'task', ('app.py',), tmp_path/'lock', tmp_path/'seccomp',
                 tmp_path/'scanner', 'a'*64, key_file=tmp_path/'key', model='chosen', egress='external',
                 authorized=True, ecc_native_proof=tmp_path/'missing')


def test_native_hook_config_and_observation():
    from opencode_pipeline.v2_native_provider import config
    cfg = json.loads(hooks.configure(config('opencode/big-pickle', ('app.py',), 10, 120), native=True))
    assert cfg['plugins'] == ['-opencode.tool.patch', hooks.PLUGIN]
    rows = [{'event': 'setup'}, *[{'event': e, 'tool': 'write', 'id': 'a'*64} for e in ('before','memory','after')],
            *[{'event': e, 'tool': 'edit', 'id': 'b'*64} for e in ('before','failed')]]
    result = hooks.observe_native(encoded(rows))
    assert result['status'] == 'OBSERVED' and result['calls'] == {'write': 1}
    assert hooks.observe_native(encoded(rows[:-1]))['status'] == 'OBSERVED_INCOMPLETE'


def test_stage_with_shasum_and_spaces(tmp_path, monkeypatch):
    # Simulate a POSIX host without sha256sum, using the actual fallback.
    tools = tmp_path / 'tools'
    tools.mkdir()
    for command in ('mkdir', 'chmod', 'shasum'):
        binary = shutil.which(command)
        if binary is None:
            pytest.skip(f'{command} unavailable for POSIX shasum rehearsal')
        (tools / command).symlink_to(binary)
    plugin = tmp_path / 'native hooks'
    monkeypatch.setattr(hooks, 'PLUGIN', str(plugin))
    monkeypatch.setenv('PATH', str(tools))
    subprocess.run(['/bin/sh', '-ec', hooks.stage()], check=True, timeout=10)
    for name, content in hooks.sources().items():
        assert (plugin / name).read_text() == content

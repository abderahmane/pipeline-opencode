"""R11.1 host tests: no Docker, no local-model requests, no publication."""
from __future__ import annotations

import argparse
import base64
import io
import json
import subprocess
import sys
import tarfile

import pytest

from opencode_pipeline.v2_progress import Progress
from scripts import v2_ecc_local as local


class FakeDocker:
    def __init__(self):
        self.network = {'Internal': True, 'Driver': 'bridge', 'Scope': 'local', 'Containers': {'cid': {}}}
        self.provider = {'Id': 'cid', 'State': {'Running': True}, 'HostConfig': {'PortBindings': {}},
                         'NetworkSettings': {'Networks': {'private-model': {'IPAddress': '172.30.0.2'}}}}

    def inspect(self, *args):
        return self.network if args[0] == 'network' else self.provider


def test_endpoint():
    assert local.endpoint(FakeDocker(), 'private-model', 'llm') == ('cid', '172.30.0.2')


@pytest.mark.parametrize('change', ['external', 'extra-container', 'extra-network', 'port', 'stopped', 'public-address'])
def test_endpoint_rejects_nonisolated(change):
    docker = FakeDocker()
    if change == 'external':
        docker.network['Internal'] = False
    elif change == 'extra-container':
        docker.network['Containers']['another'] = {}
    elif change == 'extra-network':
        docker.provider['NetworkSettings']['Networks']['external'] = {}
    elif change == 'port':
        docker.provider['HostConfig']['PortBindings'] = {'80/tcp': [{}]}
    elif change == 'stopped':
        docker.provider['State']['Running'] = False
    else:
        docker.provider['NetworkSettings']['Networks']['private-model']['IPAddress'] = '8.8.8.8'
    with pytest.raises(ValueError):
        local.endpoint(docker, 'private-model', 'llm')


@pytest.mark.parametrize('name', ['host', 'bridge', 'none', 'default', '--bad'])
def test_endpoint_rejects_builtin_or_option(name):
    with pytest.raises(ValueError):
        local.endpoint(FakeDocker(), name, 'llm')


def test_scope():
    local.scope({'app.py': 0o644, 'tests/test_app.py': 0o644}, ('app.py',))


@pytest.mark.parametrize(('names', 'allowed'), [
    ({'app.py': 0o644}, ('missing.py',)), ({'app.py': 0o644}, ('app.py', 'app.py')),
    ({'tests/a.py': 0o644}, ('tests/a.py',)), ({'test_app.py': 0o644}, ('test_app.py',)),
    ({'app.py': 0o644, 'nested/.opencode/plugin.js': 0o644}, ('app.py',)),
    ({'app.py': 0o644, 'opencode.json': 0o644}, ('app.py',)),
])
def test_scope_refused(names, allowed):
    with pytest.raises(ValueError):
        local.scope(names, allowed)


def test_no_implicit_provider():
    with pytest.raises(ValueError, match='authorization'):
        local.run_local(argparse.Namespace(authorize_local_provider=False))


def monitor(tmp_path):
    root = tmp_path / 'monitor'
    progress = Progress(root)
    return progress, local.ChildProgress(root)


def test_monitor(tmp_path):
    progress, children = monitor(tmp_path)
    progress('DEVELOPMENT')
    children.event({'event': 'child-request', 'name': 'plan'})
    assert local.snapshot(children.root)['children']['plan'] == 'REQUEST_OBSERVED'
    children.event({'event': 'child-waited', 'name': 'plan'})
    state = local.snapshot(children.root)
    assert state['children']['plan'] == 'WAIT_RETURNED'
    assert state['production_ready'] is False
    assert state['scope'] == 'NATIVE_ECC_LOCAL_CANDIDATE'
    children.reset('CORRECTION')
    assert local.snapshot(children.root)['children']['plan'] == 'WAITING'


@pytest.mark.parametrize('row', [
    {'event': 'child-waited', 'name': 'plan'}, {'event': 'child-request', 'name': 'unknown'},
    {'event': 'child-request', 'name': 'plan', 'secret': 'not permitted'}, [],
])
def test_monitor_refuses_unexpected_events(tmp_path, row):
    _, children = monitor(tmp_path)
    with pytest.raises(ValueError):
        children.event(row)


def archive():
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:', format=tarfile.USTAR_FORMAT) as tar:
        entry = tarfile.TarInfo('app.py')
        entry.mode = 0o644
        entry.size = 3
        tar.addfile(entry, io.BytesIO(b'x=1'))
    return stream.getvalue()


def frame(event, name):
    return b'R111_EVENT ' + json.dumps({'event': event, 'name': name}).encode() + b'\n'


def run_stream(monkeypatch, tmp_path, data, rc=0):
    _, children = monitor(tmp_path)
    path = tmp_path / 'frames'
    path.write_bytes(data)
    original = subprocess.Popen
    def replace(args, **kwargs):
        assert args == ['docker', 'start', '-a', 'candidate']
        return original([sys.executable, '-c', 'import sys;sys.stdout.buffer.write(open(sys.argv[1],"rb").read());sys.exit(int(sys.argv[2]))', str(path), str(rc)], **kwargs)
    monkeypatch.setattr(local.subprocess, 'Popen', replace)
    return local.receive('candidate', children, 5)


def valid_frames():
    return b''.join(frame(event, name) for name in ('plan', 'code-review') for event in ('child-request', 'child-waited')) + b'R111_EXPORT ' + base64.b64encode(archive()) + b'\n'


def test_receive_native_stream(monkeypatch, tmp_path):
    assert run_stream(monkeypatch, tmp_path, valid_frames()) == archive()


@pytest.mark.parametrize('mode', ['rc', 'trailing', 'bad-export', 'no-child', 'duplicate', 'missing-end'])
def test_receive_rejects_bad_evidence(monkeypatch, tmp_path, mode):
    data = valid_frames()
    rc = 0
    if mode == 'rc':
        rc = 1
    elif mode == 'trailing':
        data += b'anything\n'
    elif mode == 'bad-export':
        data = data.split(b'R111_EXPORT ')[0] + b'R111_EXPORT bm90LXRhcg==\n'
    elif mode == 'no-child':
        data = b'R111_EXPORT ' + base64.b64encode(archive()) + b'\n'
    elif mode == 'duplicate':
        data = frame('child-request', 'plan') + data
    else:
        data = data[:-1]
    with pytest.raises(ValueError):
        run_stream(monkeypatch, tmp_path, data, rc)


def test_config_native_permissions():
    from scripts.ecc_v2_port import local_runner as runner
    catalog = {'commands': {name: {'agent': agent, 'subagent': True, 'template': 'Original $ARGUMENTS'} for name, agent in zip(runner.COMMANDS, runner.AGENTS, strict=True)},
               'agents': {agent: {'mode': 'subagent', 'permissions': [{'action': '*', 'resource': '*', 'effect': 'deny'},
                          {'action': 'read', 'resource': '*', 'effect': 'allow'}]} for agent in runner.AGENTS}}
    cfg = runner.config(catalog, 'coder:7b', '172.30.0.2', 8080, ['app.py'])
    assert cfg['plugins'] == ['-opencode.tool.write', '-opencode.tool.patch', './plugins/ecc-port']
    assert cfg['model'] == 'local-ecc/coder:7b'
    assert cfg['providers']['local-ecc']['settings'] == {
        'baseURL': 'http://172.30.0.2:8080/v1', 'encoding': 'none', 'headerTimeout': 900_000,
    }
    assert set(cfg['commands']) == set(runner.COMMANDS)
    for name in runner.COMMANDS:
        assert cfg['commands'][name]['template'].startswith(catalog['commands'][name]['template'])
        assert '120 words' in cfg['commands'][name]['template']
        assert cfg['commands'][name]['agent'] == catalog['commands'][name]['agent']
        assert cfg['commands'][name]['subagent'] is True
        assert catalog['commands'][name]['template'] == 'Original $ARGUMENTS'
    assert {r['resource'] for r in cfg['permissions'] if r['action'] == 'edit' and r['effect'] == 'allow'} == {'app.py', '/tmp/ecc-local-work/app.py'}
    assert not any(r['action'] in ('write', 'patch', 'shell') and r['effect'] == 'allow' for r in cfg['permissions'])
    assert cfg['agents']['planner']['permissions'] == catalog['agents']['planner']['permissions']
    assert cfg['agents']['planner']['model'] == 'local-ecc/coder:7b'
    assert cfg['agents']['title']['model'] == cfg['model']
    with pytest.raises(ValueError, match='scope'):
        runner.config(catalog, 'coder:7b', '172.30.0.2', 8080, ['*.py'])


@pytest.mark.parametrize('seconds', [30, 1800, 3600, 7200])
def test_orchestration_reuses_independent_gate(monkeypatch, tmp_path, seconds):
    source = tmp_path / 'source'
    source.mkdir()
    task = tmp_path / 'task.txt'
    task.write_text('modify app.py')
    out = tmp_path / 'out'
    monitor_dir = tmp_path / 'monitor'
    opts = argparse.Namespace(source=source, out=out, task_file=task, lock=tmp_path/'lock', seccomp=tmp_path/'seccomp',
           scanner=tmp_path/'scanner', monitor_directory=monitor_dir, commit='a'*40, scanner_sha256='b'*64,
           network='private-model', provider='llm', model='coder:7b', allow=['app.py'], provider_port=8080,
           seconds=seconds, test_timeout=30, authorize_local_provider=True)
    history = []
    monkeypatch.setattr(local, 'inventory', lambda *_: {'app.py': 0o644, 'tests/test_app.py': 0o644})
    monkeypatch.setattr(local, 'load_lock', lambda *_: {'images': {'agent': {'image_id': 'agent-id'}}})
    class DummyDocker:
        def image(self, ident):
            history.append(('image', ident))
    monkeypatch.setattr(local, 'Docker', DummyDocker)
    monkeypatch.setattr(local, 'endpoint', lambda *_: ('cid', '172.30.0.2'))
    monkeypatch.setattr(local, 'scan_output', lambda *_: None)
    def prepare(*_):
        out.mkdir()
        (out/'baseline.tar').write_bytes(b'base')
    monkeypatch.setattr(local, 'prepare', prepare)
    def producer(raw, task, diagnostics, out, allowed, *args, **kwargs):
        assert args[-1] == seconds
        assert kwargs['generation'] == {'mode': 'ollama', 'output': 512, 'frequency': 0.8}
        history.append(('producer', raw, task, diagnostics, allowed))
        p = out/('candidate-'+str(len(history)))
        p.write_bytes(b'candidate')
        return p
    monkeypatch.setattr(local, 'producer', producer)
    def qualify(out, candidate, allowed, *args, fix, progress, **kwargs):
        history.append(('gate', candidate.read_bytes(), allowed))
        progress('TESTS')
        failed = out/'failed.tar'
        failed.write_bytes(b'failed')
        second = fix(failed, 'test diagnostics')
        assert second.read_bytes() == b'candidate'
        progress('RETEST')
        progress('COMMIT')
        return {'status': 'PASS', 'test_exit': 0, 'commit_after': 'c'*40}
    monkeypatch.setattr(local, 'qualify', qualify)
    monkeypatch.setattr(local, 'review_bundle', lambda *_: out/'review.bundle')
    result = local.run_local(opts)
    assert result['status'] == 'PASS'
    assert result['production_ready'] is False and result['qualified'] is False and result['published'] is False
    assert [x[1] for x in history if x[0] == 'producer'] == [b'base', b'failed']
    assert local.snapshot(monitor_dir)['phase'] == 'LOCAL_PASS'
    assert json.loads((out/'ecc-local.json').read_text()) == result


def test_receive_redacted_native_error(monkeypatch, tmp_path):
    with pytest.raises(local.NativeIncomplete, match='filesystem'):
        run_stream(monkeypatch, tmp_path, b'R111_ERROR filesystem\n', 1)


@pytest.mark.parametrize('seconds', [0, -1, 7201, True, 1.5])
def test_direct_preflight_rejects_invalid_native_budget(seconds):
    opts = argparse.Namespace(model='coder:7b', provider_port=8000,
                              seconds=seconds, test_timeout=120)
    with pytest.raises(ValueError, match='local-provider-limits'):
        local.preflight(opts)


def test_native_budget_does_not_expand_test_timeout():
    opts = argparse.Namespace(model='coder:7b', provider_port=8000,
                              seconds=7200, test_timeout=301)
    with pytest.raises(ValueError, match='local-provider-limits'):
        local.preflight(opts)

"""Targeted R11.3 operator tests; no Docker or provider calls."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from opencode_pipeline.v2_progress import Progress
from scripts import v2_ecc_launch as launch
from scripts import v2_ecc_local as local

ROOT = Path(__file__).resolve().parents[1]


def profile(tmp_path):
    row = json.loads((ROOT / 'docs/v2/r113-profile.example.json').read_text())
    for name in launch.PATHS:
        row[name] = str(tmp_path / name)
    row['commit'] = 'a' * 40
    row['scanner_sha256'] = 'b' * 64
    row['model'] = 'test-model'
    return row


def write(tmp_path, row):
    p = tmp_path / 'profile.json'
    p.write_text(json.dumps(row))
    return p


def test_profile(tmp_path):
    row = profile(tmp_path)
    args = launch.load_config(write(tmp_path, row))
    assert args.source == tmp_path / 'source'
    assert args.allow == ['app.py']
    assert args.seconds == row['seconds']
    assert args.authorize_local_provider is False


@pytest.mark.parametrize('seconds', [1, 300, 301, 900, 1800, 1801, 3599, 3600, 3601, 7199, 7200])
def test_explicit_native_budget(tmp_path, seconds):
    row = profile(tmp_path)
    row['seconds'] = seconds
    assert launch.load_config(write(tmp_path, row)).seconds == seconds


@pytest.mark.parametrize(('key', 'value'), [
    ('schema', 'other'), ('source', 'relative'), ('model', None),
    ('provider_port', True), ('provider_port', 65536), ('seconds', 7201), ('seconds', 0), ('seconds', True), ('seconds', 1.5), ('test_timeout', 301),
    ('test_timeout', 0), ('allow', []), ('allow', ['a\n']),
    ('authorize_local_provider', True), ('token', 'not-allowed'),
])
def test_profile_refuses(tmp_path, key, value):
    row = profile(tmp_path)
    row[key] = value
    with pytest.raises(ValueError):
        launch.load_config(write(tmp_path, row))


def test_duplicate_and_missing(tmp_path):
    path = write(tmp_path, profile(tmp_path))
    path.write_text(path.read_text()[:-1] + ', "model":"another"}')
    with pytest.raises(ValueError, match='duplicate'):
        launch.load_config(path)
    row = profile(tmp_path)
    del row['lock']
    with pytest.raises(ValueError):
        launch.load_config(write(tmp_path, row))


def test_no_implicit_provider(tmp_path, monkeypatch, capsys):
    path = write(tmp_path, profile(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['launch', 'run', '--config', str(path)])
    def forbidden(*_args):
        pytest.fail('provider route invoked without authorization')
    monkeypatch.setattr(local, 'run_local', forbidden)
    assert launch.main() == 1
    assert json.loads(capsys.readouterr().out)['status'] == 'BLOCKED'


def test_check_does_not_run(tmp_path, monkeypatch, capsys):
    path = write(tmp_path, profile(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['launch', 'check', '--config', str(path)])
    seen = []
    monkeypatch.setattr(local, 'preflight', lambda args: seen.append(args.authorize_local_provider))
    monkeypatch.setattr(local, 'run_local', lambda _: pytest.fail('unexpected run'))
    assert launch.main() == 0
    assert seen == [False]
    assert json.loads(capsys.readouterr().out)['provider_called'] is False


def test_explicit_run(tmp_path, monkeypatch, capsys):
    path = write(tmp_path, profile(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['launch', 'run', '--config', str(path), '--authorize-local-provider'])
    seen = []
    def fake(args):
        seen.append(args.authorize_local_provider)
        return {'status': 'PASS', 'production_ready': False}
    monkeypatch.setattr(local, 'run_local', fake)
    assert launch.main() == 0
    assert seen == [True]
    assert json.loads(capsys.readouterr().out)['production_ready'] is False


def test_monitor_before_run(tmp_path):
    root = tmp_path / 'monitor'
    assert launch.waiting_reader(root)['phase'] == 'WAITING_FOR_RUN'
    assert not root.exists()
    progress = Progress(root)
    local.ChildProgress(root)
    progress('DEVELOPMENT')
    assert launch.waiting_reader(root)['phase'] == 'DEVELOPMENT'
    (root / 'children.json').write_text('{}')
    with pytest.raises(ValueError):
        launch.waiting_reader(root)


def test_monitor_refuses_symlink(tmp_path):
    root = tmp_path / 'link'
    root.symlink_to(tmp_path / 'missing')
    with pytest.raises(ValueError):
        launch.waiting_reader(root)


def test_http_monitor(tmp_path):
    row = profile(tmp_path)
    path = write(tmp_path, row)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    with subprocess.Popen([sys.executable, '-m', 'scripts.v2_ecc_launch', 'monitor', '--config', str(path), '--port', str(port)],
                          cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        try:
            for _ in range(50):
                try:
                    with urllib.request.urlopen(base + '/status', timeout=1) as response:
                        assert json.load(response)['phase'] == 'WAITING_FOR_RUN'
                    break
                except urllib.error.URLError:
                    time.sleep(.05)
            else:
                pytest.fail('monitor did not start')
            root = Path(row['monitor_directory'])
            progress = Progress(root)
            children = local.ChildProgress(root)
            progress('DEVELOPMENT')
            children.event({'event': 'child-request', 'name': 'plan'})
            with urllib.request.urlopen(base + '/status', timeout=1) as response:
                assert response.headers['Cache-Control'] == 'no-store'
                assert json.load(response)['children']['plan'] == 'REQUEST_OBSERVED'
            with pytest.raises(urllib.error.HTTPError) as failure:
                urllib.request.urlopen(urllib.request.Request(base + '/status', headers={'Host': 'public.example'}), timeout=1)
            assert failure.value.code == 403
        finally:
            proc.terminate()
            proc.wait(timeout=5)


def test_generation_profile_defaults_and_explicit(tmp_path):
    row = profile(tmp_path)
    for key in ('provider_mode', 'output_tokens', 'frequency_penalty'):
        row.pop(key)
    args = launch.load_config(write(tmp_path, row))
    assert local.generation(args) == {'mode': 'ollama', 'output': 512, 'frequency': .8}
    row.update(provider_mode='openai-compatible', output_tokens=1024, frequency_penalty=0)
    assert local.generation(launch.load_config(write(tmp_path, row))) == {
        'mode': 'openai-compatible', 'output': 1024, 'frequency': 0}


@pytest.mark.parametrize('key,value', [('provider_mode', 'external'), ('output_tokens', 0),
    ('output_tokens', True), ('output_tokens', 4097), ('frequency_penalty', -1),
    ('frequency_penalty', 2.5), ('frequency_penalty', '0.8')])
def test_generation_profile_rejects_invalid(tmp_path, key, value):
    row = profile(tmp_path)
    row[key] = value
    with pytest.raises(ValueError, match='local-generation-limits'):
        launch.load_config(write(tmp_path, row))


def test_native_budget_required(tmp_path):
    row = profile(tmp_path)
    row.pop('seconds')
    with pytest.raises(ValueError, match='profile-schema'):
        launch.load_config(write(tmp_path, row))

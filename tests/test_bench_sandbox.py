import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from benchmarks.parity import sandbox
from benchmarks.parity.fixture_forge import forge, unpack
from benchmarks.parity.fixture_proxy import proxy
from benchmarks.parity.schema import digest, plan
from opencode_pipeline.egress import proxy_allows
from tests.test_bench_replay import sample as sample

IMAGE = 'sha256:' + 'a' * 64


@pytest.fixture
def inputs(sample: tuple[Path, dict, Path], tmp_path: Path) -> tuple[Path, Path, dict]:
    repo, task, _ = sample
    corpus = tmp_path / 'corpus'
    corpus.mkdir()
    raw = b'---\nrepos: notescli\n---\n## Description\nDemo\n## Prompt\nDemo\n'
    (corpus / 'demo.md').write_bytes(raw)
    task.update(id='demo', category='correction-simple', task_file='demo.md',
                task_sha256=hashlib.sha256(raw).hexdigest(), criteria_sha256=digest(task['acceptance']))
    manifest = plan({'schema': 'bench-corpus/v2', 'synthetic': True, 'tasks': [task]},
                    corpus, 42, 5, ('v1',))
    return repo, corpus, manifest


def test_prepare_and_fetch_fixture(inputs: tuple[Path, Path, dict], tmp_path: Path) -> None:
    if shutil.which('openssl', path=os.defpath) is None:
        pytest.skip('openssl unavailable')
    repo, corpus, manifest = inputs
    out = tmp_path / 'out'
    result = sandbox.prepare_v1(manifest, corpus, manifest['runs'][0]['id'], repo, out, 'python', IMAGE)
    args = result['argv']
    assert result['campaign_admissible'] is False
    assert args[args.index('--network') + 1] == 'none'
    assert '--read-only' in args and '--cap-drop=ALL' in args and '--pull=never' in args
    assert all('/var/run/docker.sock' not in arg for arg in args)
    assert 'GITLAB_TOKEN=' in args and '--publish' not in args
    assert str(out / 'data') in ' '.join(args) and str(out / 'state') in ' '.join(args)
    assert 'EGRESS_PROXY_REQUIRED=true' in args and 'PIPELINE_CGROUP_REQUIRED=true' in args
    assert (out / 'input' / 'source.bundle').is_file()
    assert result['provider'] == 'synthetic-chat-completions-candidate'
    for name in ('provider', 'proxy'):
        staged = out / 'input' / 'benchmarks' / 'parity' / f'fixture_{name}.py'
        assert hashlib.sha256(staged.read_bytes()).hexdigest() == result[f'{name}_sha256']
    assert 'MODEL_DEV=bench-fixture/dev' in args and 'MODEL_FALLBACK_ENABLED=false' in args
    root = tmp_path / 'forge'
    bare = root / 'bench' / 'notescli.git'
    unpack(out / 'input' / 'source.bundle', bare, result['commit'], bare=True)
    checkout = tmp_path / 'checkout'
    unpack(out / 'input' / 'source.bundle', checkout, result['commit'], bare=False)
    assert (checkout / 'result.txt').read_text() == 'old\n'
    with (forge(root, out / 'input' / 'fixture.crt', out / 'input' / 'fixture.key') as port,
          proxy(port) as relay):
        relay_url = f'http://127.0.0.1:{relay.port}'
        assert proxy_allows(relay_url, '127.0.0.1', port) is True
        wrong_port = 1 if port != 1 else 2
        assert proxy_allows(relay_url, '127.0.0.1', wrong_port) is False
        assert proxy_allows(relay_url, 'bench-denied.invalid') is False
        fetched = subprocess.check_output(['git', 'fetch', f'https://127.0.0.1:{port}/bench/notescli.git', 'main'],
                                          cwd=checkout, stderr=subprocess.STDOUT, timeout=15,
                                          env={'PATH': os.defpath, 'GIT_CONFIG_GLOBAL': os.devnull,
                                               'GIT_CONFIG_NOSYSTEM': '1', 'GIT_ALLOW_PROTOCOL': 'https',
                                               'GIT_SSL_CAINFO': str(out / 'input' / 'fixture.crt'),
                                               'HTTPS_PROXY': relay_url, 'NO_PROXY': ''})
        assert b'FETCH_HEAD' in fetched
        assert relay.forwarded_bytes > 0  # actual TLS bytes traversed the relay
    assert (repo / 'result.txt').read_text() == 'old\n'
    with pytest.raises(FileExistsError):
        sandbox.prepare_v1(manifest, corpus, manifest['runs'][0]['id'], repo, out, 'python', IMAGE)


def test_unpinned_image_refused(inputs: tuple[Path, Path, dict], tmp_path: Path) -> None:
    repo, corpus, manifest = inputs
    with pytest.raises(ValueError, match='immutable'):
        sandbox.prepare_v1(manifest, corpus, manifest['runs'][0]['id'], repo,
                           tmp_path / 'out', 'python', 'latest')
    assert not (tmp_path / 'out').exists()


def test_functional_plan(sample: tuple[Path, dict, Path], tmp_path: Path) -> None:
    repo, task, delivery = sample
    criteria = tmp_path / 'criteria'
    criteria.mkdir()
    script = criteria / 'verify.py'
    code = b'raise SystemExit(99)\n'
    script.write_bytes(code)
    out = tmp_path / 'functional'
    result = sandbox.prepare_functional(repo, task, delivery, out, script, hashlib.sha256(code).hexdigest(), IMAGE)
    assert result['content_replay']['criteria_passed'] is True
    assert result['campaign_admissible'] is False
    assert (out / 'candidate' / 'result.txt').read_text() == 'new\n'
    assert (out / 'oracle' / 'verify.py').read_bytes() == code
    assert not (out / 'candidate' / '.git').exists()
    assert all('readonly' in arg for arg in result['argv'] if arg.startswith('type=bind'))
    assert (repo / 'result.txt').read_text() == 'old\n'
    with pytest.raises(ValueError, match='digest mismatch'):
        sandbox.prepare_functional(repo, task, delivery, tmp_path / 'other', script, '0' * 64, IMAGE)


def test_docker_timeout_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    name = 'bench-' + 'a' * 32
    monkeypatch.setattr(sandbox.os, 'geteuid', lambda: 1000)
    monkeypatch.setattr(sandbox.shutil, 'which', lambda *_args, **_kwargs: '/usr/bin/docker')

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(argv[3])
        assert kwargs['env'] == {'PATH': os.defpath, 'LC_ALL': 'C', 'HOME': '/nonexistent', 'DOCKER_CONFIG': '/nonexistent'}
        if argv[3] == 'start':
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(sandbox.subprocess, 'run', run)
    with pytest.raises(subprocess.TimeoutExpired):
        sandbox._run_isolated(sandbox._base(IMAGE, name), name, 1)
    assert calls == ['create', 'start', 'rm']

"""Offline, read-only Git HTTPS fixture for a single V1 rehearsal.

Runs INSIDE the dedicated Docker sandbox with a candidate synthetic provider. The production
pipeline's normal preflight and cgroup requirements still apply.
"""
from __future__ import annotations

import functools
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from benchmarks.parity.cgroup_fixture import probe_inside
from benchmarks.parity.fixture_provider import FixtureServer, candidate_config, provider
from benchmarks.parity.fixture_proxy import proxy
from scripts.safe_git import _bounded_git


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def list_directory(self, path: str | os.PathLike[str]) -> None:
        self.send_error(403)
        return None


@contextmanager
def forge(root: Path, certificate: Path, key: Path, port: int = 0) -> Iterator[int]:
    handler = functools.partial(QuietHandler, directory=str(root))
    with ThreadingHTTPServer(('127.0.0.1', port), handler) as server:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield int(server.server_port)
        finally:
            server.shutdown()
            thread.join(timeout=5)


def unpack(bundle: Path, destination: Path, commit: str, *, bare: bool) -> None:
    if not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError('only reviewed SHA-1 fixture commits supported')
    destination.mkdir(mode=0o700, parents=True)
    args = ('init', '--bare') if bare else ('init',)
    _bounded_git(args, destination)
    _bounded_git(('bundle', 'unbundle', str(bundle)), destination)
    _bounded_git(('update-ref', 'refs/heads/main', commit), destination)
    _bounded_git(('symbolic-ref', 'HEAD', 'refs/heads/main'), destination)
    if bare:
        _bounded_git(('update-server-info',), destination)
    else:
        _bounded_git(('reset', '--hard', commit), destination)
    if _bounded_git(('rev-parse', 'HEAD'), destination).strip() != commit:
        raise ValueError('fixture commit mismatch')


def record_provider(state: Path, fake: FixtureServer, exit_code: int) -> bool:
    """Diagnostic counts only: same-UID output is not an attestation of origin."""
    observed = any(event['status'] == 200 for event in fake.events)
    evidence = {'schema': 'bench-provider-observation/v1', 'synthetic': True,
                'pipeline_exit_code': exit_code, 'requests_seen': fake.count,
                'events': fake.events, 'completion_request_seen': observed,
                'opencode_origin_verified': False, 'campaign_admissible': False}
    fd = os.open(state / 'fixture-provider.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(evidence, stream, sort_keys=True)
        stream.write('\n')
    return observed


def main() -> int:
    repo, commit, task = sys.argv[1:]
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', repo) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}\.md', task):
        raise ValueError('invalid fixture arguments')
    # Must succeed before repository setup or invoking main.py. A failed
    # probe is retained, but cannot be turned into an admission proof.
    try:
        evidence = probe_inside(os.environ.get('BENCH_CGROUP_PATH', ''))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        evidence = {'schema': 'bench-cgroup-probe/v1', 'error': str(exc), 'campaign_admissible': False}
        passed = False
    else:
        passed = True
    fd = os.open('/state/fixture-cgroup.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(evidence, stream, sort_keys=True)
        stream.write('\n')
    if not passed:
        return 1
    inputs = Path('/bench-input')
    bundle = inputs / 'source.bundle'
    unpack(bundle, Path('/data') / repo, commit, bare=False)
    with tempfile.TemporaryDirectory(prefix='bench-forge-') as tmp:
        root = Path(tmp)
        unpack(bundle, root / 'bench' / f'{repo}.git', commit, bare=True)
        with (forge(root, inputs / 'fixture.crt', inputs / 'fixture.key', 9443) as port,
              provider(repo) as fake, proxy(port) as relay):
            env = dict(os.environ)
            env.update(GITLAB_URL=f'https://127.0.0.1:{port}',
                       GIT_SSL_CAINFO=str(inputs / 'fixture.crt'),
                       HTTPS_PROXY=f'http://127.0.0.1:{relay.port}',
                       HTTP_PROXY=f'http://127.0.0.1:{relay.port}',
                       https_proxy=f'http://127.0.0.1:{relay.port}',
                       http_proxy=f'http://127.0.0.1:{relay.port}',
                       NO_PROXY='127.0.0.1', no_proxy='127.0.0.1',
                       EGRESS_PROBE_ALLOWED='127.0.0.1',
                       EGRESS_PROBE_DENIED='example.com',
                       OPENCODE_CONFIG_CONTENT=json.dumps(candidate_config(int(fake.server_port))))
            # No --publish, no monkeypatch, no bypass of the production checks.
            exit_code = subprocess.run(['python3', '/app/main.py', '--task-file', str(inputs / task)],
                                       env=env, check=False).returncode
            observed = record_provider(Path('/state'), fake, exit_code)
            return exit_code if exit_code else (0 if observed else 1)


if __name__ == '__main__':
    raise SystemExit(main())

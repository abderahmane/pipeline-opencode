"""Bounded local Docker client and attested quota-backed work volume for R10."""
from __future__ import annotations

import json
import os
import selectors
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from .v2_confinement import AgentProfile, attest, docker_args, seccomp_digest
from .v2_output_guard import MAX_ARCHIVE, validate_archive
from .v2_run_state import RunJournal, quota_bytes, volume_args

MIB = 1024**2
CREDENTIALS = ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'OPENROUTER_API_KEY', 'OMNIROUTE_API_KEY',
               'PIPELINE_V2_GATEWAY_TOKEN', 'DOCKER_HOST', 'DOCKER_CONTEXT', 'AGENT_RUNNER_URL')
LOAD = r'''import os,sys,tarfile,pathlib
with tarfile.open(fileobj=sys.stdin.buffer, mode='r|') as t:
 for m in t:
  p=pathlib.Path('/work')/m.name
  if m.isdir():p.mkdir(mode=0o700,parents=True,exist_ok=True)
  elif m.isfile():
   p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
   with p.open('xb') as f:f.write(t.extractfile(m).read());os.fchmod(f.fileno(),m.mode)
  else:raise ValueError('bad member')
'''
EXPORT = r'''import os,sys,tarfile
with tarfile.open(fileobj=sys.stdout.buffer,mode='w|',format=tarfile.USTAR_FORMAT,dereference=False) as t:
 for n in sorted(os.listdir('/work')):t.add('/work/'+n,arcname=n)
'''


class DockerError(RuntimeError):
    pass


def host_env() -> dict[str, str]:
    if any(os.getenv(k) for k in CREDENTIALS):
        raise ValueError('ambient-provider-or-docker-credentials')
    return {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR') if k in os.environ}


def bounded(argv: list[str], *, data: bytes = b'', timeout: float = 90, limit: int = MIB,
            merge_stderr: bool = False) -> tuple[int, bytes]:
    """Bounded pipe capture, even on nonzero exit; stdin never appears in argv."""
    if timeout <= 0 or limit <= 0 or len(data) > MAX_ARCHIVE:
        raise ValueError('command-limits')
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as stdin:
        stdin.write(data)
        stdin.seek(0)
        with subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL,
                              env=host_env()) as p:
            try:
                assert p.stdout is not None
                result = bytearray()
                with selectors.DefaultSelector() as sel:
                    sel.register(p.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not sel.select(remaining):
                            raise subprocess.TimeoutExpired(argv[:2], timeout)
                        chunk = os.read(p.stdout.fileno(), min(65536, limit + 1 - len(result)))
                        if not chunk:
                            break
                        result.extend(chunk)
                        if len(result) > limit:
                            raise ValueError('capture-limit')
                return p.wait(timeout=max(0, deadline - time.monotonic())), bytes(result)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()


class Docker:
    def __init__(self) -> None:
        endpoint = self.command('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}').decode().strip()
        if not endpoint.startswith('unix://'):
            raise ValueError('docker-not-local')

    def result(self, *args: str, data: bytes = b'', timeout: float = 90, limit: int = MIB,
               merge_stderr: bool = False) -> tuple[int, bytes]:
        return bounded(['docker', *args], data=data, timeout=timeout, limit=limit, merge_stderr=merge_stderr)

    def command(self, *args: str, data: bytes = b'', timeout: float = 90, limit: int = MIB) -> bytes:
        code, raw = self.result(*args, data=data, timeout=timeout, limit=limit)
        if code:
            raise DockerError('docker-command-failed:' + args[0])
        return raw

    def inspect(self, *args: str) -> dict[str, Any]:
        rows = json.loads(self.command(*args))
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise DockerError('inspect-shape')
        return dict(rows[0])

    def image(self, image: str) -> None:
        row = self.inspect('image', 'inspect', image)
        if row.get('Id') != image or (row.get('Config') or {}).get('Volumes'):
            raise DockerError('image-identity-or-volumes')

    def remove(self, name: str) -> None:
        self.command('rm', '-f', name, timeout=30)
        if self.result('inspect', name, timeout=10)[0] == 0:
            raise DockerError('container-residual')

    def stopped(self, name: str) -> int:
        state = self.inspect('inspect', name)['State']
        if state.get('Running') is not False or state.get('Pid') != 0 or state.get('Status') != 'exited':
            raise DockerError('container-not-quiescent')
        return int(state['ExitCode'])


class WorkVolume:
    """Keeper keeps tmpfs mounted across helpers/agent; fail closed on disappearance."""
    def __init__(self, docker: Docker, journal: RunJournal, helper: str, seccomp: Path, staging: bytes):
        self.docker, self.journal, self.helper, self.seccomp = docker, journal, helper, seccomp
        self.name = 'pl2-' + journal.run_id
        self.keeper = self.name + '-keeper'
        self.sha = seccomp_digest(json.loads(seccomp.read_text()))
        self.size = quota_bytes(len(staging))
        self.docker.command(*volume_args(journal.run_id, len(staging)))
        self._verify_volume()
        # The keeper has no network, no secret and no root privilege.
        self.create(self.keeper, helper, 'helper', 'none', 'python3', ['-c', 'import time; time.sleep(604800)'])
        self.docker.command('start', self.keeper)
        self.check_keeper()
        validate_archive(staging)
        code, _ = self.run('load', helper, 'helper', 'none', 'python3', ['-c', LOAD], data=staging)
        if code:
            raise DockerError('load-failed')
        # Detect loss of mount or file modes before the agent can run.
        copied_raw = self.export()
        if copied_raw != staging:
            from .v2_output_guard import file_modes, manifest
            original, copied = validate_archive(staging), validate_archive(copied_raw)
            if manifest(original) != manifest(copied) or file_modes(original) != file_modes(copied):
                raise DockerError('load-roundtrip')
        self.journal.transition('LOADED')

    def _verify_volume(self) -> None:
        row = self.docker.inspect('volume', 'inspect', self.name)
        expected = {'type': 'tmpfs', 'device': 'tmpfs', 'o': f'size={self.size},uid=1000,gid=1000,mode=0700,nosuid,nodev'}
        if row.get('Driver') != 'local' or row.get('Options') != expected or (row.get('Labels') or {}).get('pl2.run') != self.journal.run_id:
            raise DockerError('volume-options')

    def check_keeper(self) -> None:
        self._verify_volume()
        row = self.docker.inspect('inspect', self.keeper)
        if row['State'].get('Running') is not True or row.get('RestartCount') != 0:
            raise DockerError('volume-keeper-lost')

    def create(self, name: str, image: str, role: str, network: str, entry: str, args: list[str], *, stdin: bool = False) -> None:
        self.docker.image(image)
        profile = AgentProfile(image, network, self.name, role=role, seccomp_sha256=self.sha)
        self.docker.command('create', '--name', name, '--label', 'pl2.run=' + self.journal.run_id,
                            *(['-i'] if stdin else []), *docker_args(profile, seccomp_path=str(self.seccomp)),
                            '--entrypoint', entry, image, *args)
        try:
            row = self.docker.inspect('inspect', name)
            if attest(row, profile):
                raise DockerError('container-attestation')
        except BaseException:
            self.docker.remove(name)
            raise

    def run(self, suffix: str, image: str, role: str, network: str, entry: str, args: list[str], *,
            data: bytes = b'', timeout: float = 90, limit: int = MIB, merge_stderr: bool = False) -> tuple[int, bytes]:
        self.check_keeper()
        name = self.name + '-' + suffix
        self.create(name, image, role, network, entry, args, stdin=bool(data))
        try:
            rc, raw = self.docker.result('start', '-ai' if data else '-a', name, data=data, timeout=timeout, limit=limit, merge_stderr=merge_stderr)
            if self.docker.stopped(name) != rc:
                raise DockerError('exit-code-mismatch')
            self.check_keeper()
            return rc, raw
        finally:
            self.docker.remove(name)

    def export(self) -> bytes:
        rc, raw = self.run('export', self.helper, 'export', 'none', 'python3', ['-c', EXPORT], limit=MAX_ARCHIVE)
        if rc:
            raise DockerError('export-failed')
        return raw

    def remove_verified(self) -> None:
        if not self.journal.removal_allowed():
            raise DockerError('unverified-volume-removal')
        self.docker.remove(self.keeper)
        self.docker.command('volume', 'rm', self.name)
        self.journal.transition('REMOVED')

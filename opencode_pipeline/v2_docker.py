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
            merge_stderr: bool = False, truncate: bool = False) -> tuple[int, bytes]:
    """Bounded capture; optional log-only truncation drains the pipe to EOF."""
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
                overflow = False
                with selectors.DefaultSelector() as sel:
                    sel.register(p.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not sel.select(remaining):
                            raise subprocess.TimeoutExpired(argv[:2], timeout)
                        chunk = os.read(p.stdout.fileno(), 65536 if truncate else min(65536, limit + 1 - len(result)))
                        if not chunk:
                            break
                        if truncate:
                            room = limit - len(result)
                            overflow = overflow or len(chunk) > room
                            result.extend(chunk[:room])
                        else:
                            result.extend(chunk)
                            if len(result) > limit:
                                raise ValueError('capture-limit')
                if overflow:
                    marker = b'\n[output truncated]\n'[:limit]
                    result = result[:limit - len(marker)] + marker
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
               merge_stderr: bool = False, truncate: bool = False) -> tuple[int, bytes]:
        return bounded(['docker', *args], data=data, timeout=timeout, limit=limit, merge_stderr=merge_stderr, truncate=truncate)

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
        self.quiescent_runs: dict[str, int] = {}
        self.size = quota_bytes(len(staging))
        self.docker.command(*volume_args(journal.run_id, len(staging)))
        self._verify_volume()
        # The keeper has no network, no secret and no root privilege.
        self.create(self.keeper, helper, 'helper', 'none', 'python3', ['-c', 'import time; time.sleep(604800)'])
        self.docker.command('start', self.keeper)
        keeper = self.docker.inspect('inspect', self.keeper)
        journal.record(volume={'size': self.size, 'keeper_id': keeper['Id'], 'started_at': keeper['State']['StartedAt'], 'helper': helper, 'seccomp_sha256': self.sha})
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

    @classmethod
    def attach(cls, docker: Docker, journal: RunJournal, helper: str, seccomp: Path) -> WorkVolume:
        """Reopen only an existing, continuously mounted volume; never recreate it."""
        row = journal.row.get('volume')
        if not isinstance(row, dict) or row.get('helper') != helper or row.get('seccomp_sha256') != seccomp_digest(json.loads(seccomp.read_text())):
            raise DockerError('volume-checkpoint-mismatch')
        obj = cls.__new__(cls)
        obj.docker, obj.journal, obj.helper, obj.seccomp = docker, journal, helper, seccomp
        obj.name = 'pl2-' + journal.run_id
        obj.keeper = obj.name + '-keeper'
        obj.sha = row['seccomp_sha256']
        obj.size = row['size']
        obj.quiescent_runs = {}
        obj.check_keeper()
        return obj

    def _verify_volume(self) -> None:
        row = self.docker.inspect('volume', 'inspect', self.name)
        expected = {'type': 'tmpfs', 'device': 'tmpfs', 'o': f'size={self.size},uid=1000,gid=1000,mode=0700,nosuid,nodev'}
        if row.get('Driver') != 'local' or row.get('Options') != expected or (row.get('Labels') or {}).get('pl2.run') != self.journal.run_id:
            raise DockerError('volume-options')

    def check_keeper(self) -> None:
        self._verify_volume()
        row = self.docker.inspect('inspect', self.keeper)
        if (row['State'].get('Running') is not True or row.get('RestartCount') != 0
                or row.get('Id') != self.journal.row.get('volume', {}).get('keeper_id')
                or not row['State'].get('StartedAt')
                or row['State']['StartedAt'] != self.journal.row.get('volume', {}).get('started_at')
                or row.get('Image') != self.helper
                or len([m for m in row.get('Mounts', []) if m.get('Type') == 'volume'
                        and m.get('Name') == self.name and m.get('Destination') == '/work' and m.get('RW') is True]) != 1
                or (row.get('Config', {}).get('Labels') or {}).get('pl2.run') != self.journal.run_id):
            raise DockerError('volume-keeper-lost')

    def create(self, name: str, image: str, role: str, network: str, entry: str, args: list[str], *, stdin: bool = False, dependencies: WorkVolume | None = None, native_ip: bool | int = False) -> None:
        if native_ip and (network != 'opencode-v2-direct-internal' or role not in ('developer', 'auditor') or (native_ip is not True and (native_ip not in (61,62) or role!='auditor'))):
            raise ValueError('native-provider-network')
        self.docker.image(image)
        if dependencies is not None:
            dependencies.check_keeper()
            if dependencies.docker is not self.docker or dependencies.sha != self.sha or dependencies.journal.row['state'] != 'LOADED':
                raise DockerError('dependency-volume-identity')
        profile = AgentProfile(image, network, self.name, role=role, seccomp_sha256=self.sha,
                               dependency_volume=dependencies.name if dependencies is not None else None)
        self.docker.command('create', '--name', name, '--label', 'pl2.run=' + self.journal.run_id,
                            *(['-i'] if stdin else []), *docker_args(profile, seccomp_path=str(self.seccomp)),
                            *(['--ip', '10.214.0.'+str(60 if native_ip is True else native_ip)] if native_ip else []),
                            '--entrypoint', entry, image, *args)
        try:
            row = self.docker.inspect('inspect', name)
            if attest(row, profile):
                raise DockerError('container-attestation')
        except BaseException:
            self.docker.remove(name)
            raise

    def run(self, suffix: str, image: str, role: str, network: str, entry: str, args: list[str], *,
            data: bytes = b'', timeout: float = 90, limit: int = MIB, merge_stderr: bool = False,
            dependencies: WorkVolume | None = None, truncate: bool = False) -> tuple[int, bytes]:
        self.check_keeper()
        name = self.name + '-' + suffix
        self.create(name, image, role, network, entry, args, stdin=bool(data), dependencies=dependencies)
        try:
            if truncate and role != 'test':
                raise ValueError('truncation-test-only')
            rc, raw = self.docker.result('start', '-ai' if data else '-a', name, data=data, timeout=timeout, limit=limit, merge_stderr=merge_stderr, truncate=truncate)
            stopped_code = self.docker.stopped(name)
            if stopped_code != rc:
                raise DockerError('exit-code-mismatch')
            self.quiescent_runs[suffix] = stopped_code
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

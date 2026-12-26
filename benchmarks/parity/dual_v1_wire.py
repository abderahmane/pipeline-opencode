"""Private bootstrap and bounded command mailbox for trusted V1 supervisors."""
from __future__ import annotations

import array
import json
import math
import os
import re
import socket
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from opencode_pipeline import agent_runner, cgroups
from opencode_pipeline.host_slots import T
from opencode_pipeline.parallel_slots import Attempt, SlotError
from opencode_pipeline.runtime_guard import require_v1
from opencode_pipeline.v3_host_ipc import HostSession, RemoteSlots, _valid_id

REPOS = ('fixture-backend', 'fixture-frontend')
LIMIT = 1024 * 1024
MODELS = {f'bench-fixture/{m}' for m in ('branch', 'dev', 'review', 'commit', 'retry')}


def send_fd(sock: socket.socket, endpoint: socket.socket) -> None:
    if sock.sendmsg([b'V1'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                               array.array('i', [endpoint.fileno()]))]) != 2:
        raise SlotError('incomplete bootstrap')


def recv_fd(sock: socket.socket) -> socket.socket:
    size = array.array('i').itemsize
    cloexec = getattr(socket, 'MSG_CMSG_CLOEXEC', None)
    if not isinstance(cloexec, int):
        raise SlotError('Linux atomic close-on-exec ancillary support required')
    data, ancillary, flags, _ = sock.recvmsg(2, socket.CMSG_SPACE(size), cloexec)
    fds: list[int] = []
    try:
        for level, kind, value in ancillary:
            if (level, kind) != (socket.SOL_SOCKET, socket.SCM_RIGHTS) or len(value) % size:
                raise SlotError('invalid bootstrap ancillary data')
            received = array.array('i')
            received.frombytes(value)
            fds.extend(received)
        if data != b'V1' or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(fds) != 1:
            raise SlotError('invalid bootstrap capability')
        fd = fds.pop()
        try:
            result = socket.socket(fileno=fd)
        except BaseException:
            os.close(fd)
            raise
        if result.family != socket.AF_UNIX or result.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_SEQPACKET:
            result.close()
            raise SlotError('invalid worker endpoint')
        os.set_inheritable(result.fileno(), False)
        return result
    finally:
        for fd in fds:
            os.close(fd)


def peer(sock: socket.socket) -> tuple[int, int, int]:
    ids = array.array('i')
    peercred = getattr(socket, 'SO_PEERCRED', None)
    if not isinstance(peercred, int):
        raise SlotError('Linux peer credentials required')
    ids.frombytes(sock.getsockopt(socket.SOL_SOCKET, peercred, 3 * ids.itemsize))
    return int(ids[0]), int(ids[1]), int(ids[2])


def file_name(attempt: Attempt, suffix: str) -> str:
    if not re.fullmatch(r'[0-9a-f]{32}', attempt.attempt_id) or suffix not in ('request', 'reply'):
        raise SlotError('invalid recipe attempt identity')
    return f'{attempt.attempt_id}.{suffix}.json'


def write_json(path: Path, value: object) -> None:
    raw = json.dumps(value, allow_nan=False, ensure_ascii=True).encode()
    if len(raw) > LIMIT:
        raise SlotError('recipe message too large')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(raw)


def read_json(path: Path) -> dict[str, Any]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > LIMIT:
            raise SlotError('invalid recipe message file')
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise SlotError('recipe message too large')
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise SlotError('recipe object required')
    return data


def validate_request(data: dict[str, Any], repo: str) -> dict[str, Any]:
    if repo not in REPOS or set(data) != {'cmd', 'cwd', 'timeout', 'config', 'merge'}:
        raise SlotError('unsupported recipe request')
    cmd = data['cmd']
    if (not isinstance(cmd, list) or not all(isinstance(x, str) and '\0' not in x for x in cmd)
            or len(cmd) < 6 or cmd[:3] != ['opencode', 'run', '--model'] or cmd[3] not in MODELS
            or cmd[-2] != '--' or '--' in cmd[4:-2] or len(cmd[-1].encode()) > 256 * 1024):
        raise SlotError('only synthetic OpenCode V1 invocations accepted')
    options = cmd[4:-2]
    while options:
        if options[0] == '--print-logs':
            options = options[1:]
        elif len(options) >= 2 and options[0] in ('--log-level', '--variant', '--command'):
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', options[1]):
                raise SlotError('invalid V1 option')
            options = options[2:]
        else:
            raise SlotError('unsupported V1 option')
    timeout = data['timeout']
    config = data['config']
    if (data['cwd'] != f'/data/{repo}' or type(timeout) not in (int, float)
            or not math.isfinite(timeout) or not 0 < timeout <= 3600 or type(data['merge']) is not bool
            or not isinstance(config, dict) or set(config) - {'provider', 'enabled_providers', 'permission',
                                                                'agent', 'instructions', 'default_agent', 'tools'}):
        raise SlotError('invalid recipe scope or configuration')
    return data


class ExecutingProof(Protocol):
    def execute(self, attempt: Attempt, deadline: float) -> None: ...


class RecipeSession(HostSession):
    """Additional execute operation only in the explicitly selected recipe."""

    def __init__(self, *args: Any, executor: ExecutingProof, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.executor = executor
        self.executed: set[str] = set()

    def _dispatch(self, value: dict[str, object]) -> str:
        if value.get('op') != 'execute':
            return super()._dispatch(value)
        if set(value) != {'v', 'seq', 'op', 'ids'} or not isinstance(value['ids'], list) or len(value['ids']) != 1:
            raise SlotError('invalid execution envelope')
        # serve() has already checked the sequence/version.
        aid = _valid_id(value['ids'][0])
        if self.outstanding.get(aid) != 'active' or aid in self.executed or time.monotonic() >= self.deadline:
            raise SlotError('execution not authorized or already used')
        self.executed.add(aid)
        self.executor.execute(Attempt(self.lease.run_id, aid), self.deadline)
        return 'ok'


class RecipeRemote(RemoteSlots):
    def execute(self, attempt: Attempt, timeout: float) -> None:
        self._call('execute', (attempt,), ('ok',), timeout=timeout + 12)


class Dispatch:
    """Worker-owned adapter. No Docker socket or ledger inside supervisor."""

    def __init__(self, remote: RecipeRemote, mailbox: Path, repo: str) -> None:
        self.remote = remote
        self.mailbox = mailbox
        self.repo = repo
        self.active: Attempt | None = None

    def prepare(self, attempt: Attempt) -> Boundary:
        return Boundary(self, attempt)

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        require_v1()
        if not cgroups.enabled() or not cgroups.required() or agent_runner.agent_url():
            raise SlotError('dedicated offline dispatch requires V1 and mandatory cgroup controls')
        attempt = self.active
        if attempt is None:
            raise SlotError('no active dispatch boundary')
        timeout = kwargs['timeout']
        config = json.loads((kwargs.get('env') or {}).get('OPENCODE_CONFIG_CONTENT', '{}'))
        if kwargs.get('stdin') not in (None, subprocess.DEVNULL):
            raise SlotError('unsupported stdin')
        request = validate_request({'cmd': cmd, 'cwd': str(kwargs.get('cwd')), 'timeout': timeout,
                                    'config': config, 'merge': kwargs.get('stderr') == subprocess.STDOUT}, self.repo)
        write_json(self.mailbox / file_name(attempt, 'request'), request)
        self.remote.execute(attempt, timeout)
        reply = read_json(self.mailbox / file_name(attempt, 'reply'))
        if (set(reply) != {'code', 'out', 'err'} or type(reply['code']) is not int
                or not isinstance(reply['out'], str) or not isinstance(reply['err'], str)):
            raise SlotError('invalid execution result')
        out, err = reply['out'], reply['err']
        if kwargs.get('stdout') is not None and hasattr(kwargs['stdout'], 'write'):
            kwargs['stdout'].write(out + err)
        if not kwargs.get('capture_output'):
            return subprocess.CompletedProcess(cmd, reply['code'])
        return subprocess.CompletedProcess(cmd, reply['code'], out if kwargs.get('text') else out.encode(),
                                           err if kwargs.get('text') else err.encode())


class Boundary:
    def __init__(self, dispatch: Dispatch, attempt: Attempt) -> None:
        self.dispatch = dispatch
        self.attempt = attempt

    def invoke(self, call: Callable[[], T], deadline: float) -> T:
        if self.dispatch.active is not None or time.monotonic() >= deadline:
            raise SlotError('invalid dispatch boundary')
        self.dispatch.active = self.attempt
        try:
            return call()
        finally:
            self.dispatch.active = None

    def stop(self, deadline: float) -> bool:
        # Only means local dispatch is no longer active. Host verifies cleanup.
        return self.dispatch.active is None and time.monotonic() < deadline

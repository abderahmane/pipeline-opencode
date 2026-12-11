"""Trusted entrypoint for the offline ECC recipe, not a production agent service."""
from __future__ import annotations

import errno
import json
import os
import select
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from opencode_pipeline import cgroups, ecc
from opencode_pipeline.config import Config
from opencode_pipeline.ecc_parallel_supervisor import AuditRequest
from opencode_pipeline.ecc_parallel_worker import observe_v1_attempt
from opencode_pipeline.hardening import deny_proc_inspection


def require_write_refusal(path: Path) -> None:
    """Trusted pre-agent witness; the parent still checks its own mountinfo."""
    try:
        fd = os.open(path / '.ecc-write-probe', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        if exc.errno == errno.EROFS:
            return
        raise ValueError('write refusal was not EROFS') from exc
    os.close(fd)
    raise ValueError('snapshot unexpectedly writable')


def main() -> None:
    # Imported from the separately mounted, reviewed fixture directory.
    from benchmarks.parity.fixture_provider import candidate_config, provider

    if os.getpid() != 1 or os.geteuid() != 1000 or not deny_proc_inspection():
        raise SystemExit(125)
    if sys.stdin.readline(16) != 'PROBE\n':
        raise SystemExit(125)
    require_write_refusal(Path('/audit-repo'))
    require_write_refusal(Path('/audit-repo/.git'))
    group = cgroups.create_run_cgroup()
    if group is None or not cgroups.required() or not cgroups.enabled():
        raise SystemExit(125)
    # A real detached witness, independently observed and killed by the host.
    child = subprocess.Popen([sys.executable, '-c',
                              'import os,sys,time; sys.stdin.read(1); os.setsid(); '
                              'print("ready",flush=True); time.sleep(120)'],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True)
    try:
        if not group.attach(child.pid):
            raise SystemExit(125)
        assert child.stdin is not None and child.stdout is not None
        child.stdin.write('1')
        child.stdin.flush()
        if not select.select([child.stdout], [], [], 5)[0] or child.stdout.readline() != 'ready\n':
            raise SystemExit(125)
        print(json.dumps({'witness_group': group.path.name}), flush=True)
        if child.wait(timeout=15) != -9:
            raise SystemExit(125)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        for stream in (child.stdin, child.stdout):
            if stream is not None:
                stream.close()
        group.kill_and_clean()
    raw = sys.stdin.readline(4096)
    data = json.loads(raw)
    if data['phase'] not in ('security', 'review') or data['model'] != 'bench-fixture/review':
        raise SystemExit(125)
    phase = data['phase']
    prompt = ecc.SECURITY_PROMPT if phase == 'security' else ecc.REVIEW_PROMPT
    command = ecc.ECC_SECURITY_COMMAND if phase == 'security' else ecc.ECC_REVIEW_COMMAND
    if data['command'] not in (None, command):
        raise SystemExit(125)
    request = AuditRequest(data['job_id'], phase, ecc._Snapshot(**data['snapshot']), data['model'],
                           prompt, data['command'], data['deadline'])
    with provider('audit-repo') as fake:
        os.environ['OPENCODE_CONFIG_CONTENT'] = json.dumps(candidate_config(int(fake.server_port)))
        config = Config()
        observation = observe_v1_attempt(Path('/audit-repo'), Path('/tmp/audit.log'), config, request)
        if observation is None or not fake.events:
            raise SystemExit(125)
        print(json.dumps(asdict(observation), ensure_ascii=True), flush=True)


if __name__ == '__main__':
    main()

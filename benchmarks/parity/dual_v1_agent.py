"""Single-use isolated synthetic agent. Host, not this process, proves cleanup."""
from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from benchmarks.parity.dual_v1_wire import read_json, validate_request
from benchmarks.parity.fixture_provider import candidate_config, provider
from opencode_pipeline.agent_permissions import agent_permission_env

MAX_STREAM = 128 * 1024


def run_agent(request: dict[str, Any], repo: str) -> dict[str, Any]:
    with provider(repo) as fake:
        config = {**request['config'], **candidate_config(int(fake.server_port))}
        env = {'PATH': os.environ['PATH'], 'HOME': '/home/node', 'LANG': 'C.UTF-8',
               'OPENCODE_CONFIG_CONTENT': json.dumps(config), 'OPENCODE_RUNTIME': 'v1',
               'AGENT_PERMISSIONS_ENABLED': 'true', 'AGENT_ALLOW_GIT_WRITE': 'false'}
        env.update(agent_permission_env(env))
        with subprocess.Popen(request['cmd'], cwd=request['cwd'], env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT if request['merge'] else subprocess.PIPE) as proc:
            streams: dict[int, bytearray] = {}
            assert proc.stdout is not None
            stdout_fd = proc.stdout.fileno()
            stderr_fd = proc.stderr.fileno() if proc.stderr else -1
            deadline = time.monotonic() + request['timeout']
            with selectors.DefaultSelector() as sel:
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        streams[pipe.fileno()] = bytearray()
                        sel.register(pipe, selectors.EVENT_READ)
                try:
                    while sel.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError('agent deadline')
                        for key, _ in sel.select(remaining):
                            part = os.read(key.fd, 65536)
                            if not part:
                                sel.unregister(key.fileobj)
                            else:
                                streams[key.fd].extend(part)
                                if len(streams[key.fd]) > MAX_STREAM:
                                    raise ValueError('agent output exceeds recipe cap')
                    code = proc.wait(timeout=max(.001, deadline - time.monotonic()))
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        # Host will kill the entire cgroup even on this failure.
                        proc.wait(timeout=1)
        return {'code': code, 'out': streams[stdout_fd].decode('utf-8', 'replace'),
                'err': streams.get(stderr_fd, bytearray()).decode('utf-8', 'replace'),
                'events': fake.events}


def main() -> None:
    repo = sys.argv[1]
    # The host must independently verify namespaces/mounts/placement before
    # publishing GO. The directory is read-only in this container.
    if os.geteuid() != 1000:
        raise SystemExit(125)
    deadline = time.monotonic() + 30
    while not Path('/agent-input/go').is_file():
        if time.monotonic() >= deadline:
            raise SystemExit(125)
        time.sleep(.05)
    request = validate_request(read_json(Path('/agent-input/request.json')), repo)
    print(json.dumps(run_agent(request, repo), ensure_ascii=True), flush=True)


if __name__ == '__main__':
    main()

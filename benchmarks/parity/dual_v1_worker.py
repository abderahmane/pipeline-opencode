"""Trusted supervisor entry in the offline V1 image; no Docker socket."""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

from benchmarks.parity.cgroup_fixture import probe_inside
from benchmarks.parity.dual_v1_wire import REPOS, Dispatch, RecipeRemote, recv_fd
from benchmarks.parity.fixture_forge import forge, unpack
from benchmarks.parity.fixture_provider import candidate_config
from benchmarks.parity.fixture_proxy import proxy
from opencode_pipeline.hardening import deny_proc_inspection
from opencode_pipeline.host_slots import Gate, bound
from opencode_pipeline.parallel_slots import Lease


def main() -> int:
    repo, commit, task, run_id, iid, raw_deadline = sys.argv[1:]
    deadline = float(raw_deadline)
    if (repo not in REPOS or task != 'smoke.md' or os.geteuid() != 1000
            or not deny_proc_inspection() or deadline <= time.monotonic()):
        return 125
    # Only this trusted process obtains the endpoint. No inherited Docker FD,
    # public listener, agent mount or database path.
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as bootstrap:
        bootstrap.settimeout(min(15.0, deadline - time.monotonic()))
        bootstrap.connect('/dual-private/bootstrap.sock')
        endpoint = recv_fd(bootstrap)
    lease = Lease(run_id, repo, int(iid))
    with endpoint:
        remote = RecipeRemote(endpoint, lease)
        dispatch = Dispatch(remote, Path('/dual-private'), repo)
        evidence = probe_inside(os.environ['BENCH_CGROUP_PATH'])
        Path('/state/fixture-cgroup.json').write_text(json.dumps(evidence) + '\n')
        inputs = Path('/bench-input')
        unpack(inputs / 'source.bundle', Path('/data') / repo, commit, bare=False)
        with tempfile.TemporaryDirectory(prefix='dual-forge-') as tmp:
            root = Path(tmp)
            unpack(inputs / 'source.bundle', root / 'bench' / f'{repo}.git', commit, bare=True)
            with (forge(root, inputs / 'fixture.crt', inputs / 'fixture.key', 9443) as port,
                  proxy(port) as relay):
                os.environ.update(GITLAB_URL=f'https://127.0.0.1:{port}',
                                  GIT_SSL_CAINFO=str(inputs / 'fixture.crt'),
                                  HTTPS_PROXY=f'http://127.0.0.1:{relay.port}',
                                  HTTP_PROXY=f'http://127.0.0.1:{relay.port}',
                                  https_proxy=f'http://127.0.0.1:{relay.port}',
                                  http_proxy=f'http://127.0.0.1:{relay.port}',
                                  NO_PROXY='127.0.0.1', no_proxy='127.0.0.1',
                                  EGRESS_PROBE_ALLOWED='127.0.0.1', EGRESS_PROBE_DENIED='example.com',
                                  OPENCODE_CONFIG_CONTENT=json.dumps(candidate_config(1)))
                # Same V1 CLI and all preflights, without --publish. The only
                # injected adapter is the already-admitted AI dispatch.
                import main as v1
                sys.argv = ['/app/main.py', '--task-file', str(inputs / task)]
                gate = Gate(remote, lease, dispatch.prepare, run_deadline=deadline, dispatcher=dispatch)
                with bound(gate):
                    result = v1.main()
                return 125 if gate.poisoned or remote.failed else result


if __name__ == '__main__':
    raise SystemExit(main())

"""Private synthetic gateway lifecycle; no provider credentials or external network."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .operational_limits import ENV, overrides
from .v2_docker import Docker, DockerError

TOKEN_LOAD = r'''import os,sys,pathlib
p=pathlib.Path('/tmp/r10-gateway');p.mkdir(mode=0o700,exist_ok=True)
with os.fdopen(os.open(p/'token.tmp',os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600),'wb') as f:f.write(sys.stdin.buffer.read(4096))
(p/'token.tmp').replace(p/'token')
'''
# The gateway commits the budget outcome and then the ledger result after
# the final response bytes have been consumed. The agent may exit first.
# Read-only snapshots of both stores, never reserve/replay a request here.
READ_LEDGER = r'''import json,sys,pathlib,sqlite3
from contextlib import closing
p=pathlib.Path('/tmp/r10-gateway')
with closing(sqlite3.connect((p/'budget.db').as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
    budget=db.execute('SELECT id,status,ended IS NOT NULL FROM attempts WHERE run=? ORDER BY id',(sys.argv[1],)).fetchall()
with closing(sqlite3.connect((p/'ledger.db').as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
    ledger=db.execute('SELECT id,event,payload FROM evidence WHERE run=? AND phase=? ORDER BY rowid',(sys.argv[1],sys.argv[2])).fetchall()
fixture=p/'fixture.json'
print(json.dumps({'ledger':[{'id':rid,'event':event,**json.loads(payload)} for rid,event,payload in ledger],
    'fixture':json.loads(fixture.read_text()) if fixture.is_file() else {},
    'budget_attempts':[[rid,status,bool(ended)] for rid,status,ended in budget]}))
'''
EVIDENCE_TIMEOUT = 5.0
EVIDENCE_POLL = .05


def settled_evidence(row: Any) -> bool:
    """Distinguish pending writes from contradictory, completed evidence.

    No verdict is assigned here. Existing session and fixture checks still
    require the complete correlated tool/response ledger. A canary blocked
    locally never has an upstream budget reservation.
    """
    if (not isinstance(row, dict) or set(row) != {'ledger', 'fixture', 'budget_attempts'}
            or not isinstance(row['ledger'], list) or not isinstance(row['fixture'], dict)
            or not isinstance(row['budget_attempts'], list)):
        raise ValueError('gateway-evidence')
    budget: dict[str, tuple[Any, bool]] = {}
    for item in row['budget_attempts']:
        if (not isinstance(item, list) or len(item) != 3 or not isinstance(item[0], str)
                or not item[0] or item[0] in budget or item[1] not in (None, 'ok', 'failed', 'cancelled', 'uncertain')
                or type(item[2]) is not bool or (item[2] and item[1] not in ('ok', 'failed', 'cancelled'))):
            raise ValueError('gateway-evidence')
        budget[item[0]] = (item[1], item[2])
    requests: dict[str, dict[str, Any]] = {}
    results: dict[str, dict[str, Any]] = {}
    for event in row['ledger']:
        if not isinstance(event, dict) or not isinstance(event.get('id'), str) or not event['id']:
            raise ValueError('gateway-evidence')
        rid = event['id']
        kind = event.get('event')
        if kind == 'request' and rid not in requests:
            requests[rid] = event
        elif kind == 'result' and rid in requests and rid not in results:
            results[rid] = event
        else:
            raise ValueError('gateway-evidence')
    upstream = {rid for rid, request in requests.items() if request.get('canary_hit') is not True}
    # The two SQLite snapshots are read separately, so a new reservation or
    # result can be visible in only one of them. Wait for the bounded settlement.
    if set(budget) != upstream or set(requests) != set(results) or any(not ended for _, ended in budget.values()):
        return False
    for rid, request in requests.items():
        expected = 'canary-blocked' if request.get('canary_hit') is True else budget[rid][0]
        if results[rid].get('status') != expected:
            raise ValueError('gateway-evidence')
    # An empty snapshot is not evidence of a completed run.
    return bool(requests)



class GatewayRun:
    def __init__(self, docker: Docker, image: str, run_id: str, token: str, nonce: str, seccomp: Path, *, before: str = 'red', after: str = 'green', probe: str | None = None, phase: str = 'tdd', outside: str | None = None):
        if phase not in ('tdd', 'code-review') or (probe is None and phase != 'tdd') or (probe is None) != (outside is None):
            raise ValueError('gateway-phase')
        self.docker, self.run_id, self.phase = docker, run_id, phase
        self.network, self.name = 'pl2-' + run_id + '-net', 'pl2-' + run_id + '-gateway'
        docker.image(image)
        docker.command('network', 'create', '--internal', '--label', 'pl2.run=' + run_id, self.network)
        row = docker.inspect('network', 'inspect', self.network)
        if row.get('Internal') is not True or row.get('Containers'):
            raise DockerError('gateway-network')
        try:
            policy = overrides()
            policy_env = ENV + '=' + json.dumps(policy, sort_keys=True, separators=(',', ':'))
            docker.command('create', '--name', self.name, '--label', 'pl2.run=' + run_id, '--pull', 'never',
                           '--network', self.network, '--network-alias', 'pipeline-budget', '--read-only', '--init',
                           '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true', '--security-opt', 'seccomp=' + str(seccomp),
                           '--ipc', 'none', '--user', '1000:1000', '--pids-limit', '64', '--memory', '256m',
                           '--memory-swap', '256m', '--cpus', '1', '--log-driver', 'none',
                           '--tmpfs', '/tmp:rw,nosuid,nodev,size=67108864,mode=1777',
                           *(['--env', policy_env] if policy else []),
                           '--entrypoint', 'python3', image, '-m', 'scripts.v2_r10_gateway')
            row = docker.inspect('inspect', self.name)
            host, config = row['HostConfig'], row['Config']
            if policy and policy_env not in config.get('Env', []):
                raise DockerError('gateway-policy-attestation')
            if (row['Image'] != image or config['User'] != '1000:1000' or host['NetworkMode'] != self.network
                    or host['ReadonlyRootfs'] is not True or host['Privileged'] is not False or host['CapDrop'] != ['ALL']
                    or host.get('CapAdd') or host.get('Binds') or host.get('Devices') or host.get('PortBindings')
                    or host.get('PidMode') not in ('', 'private') or set(row['NetworkSettings']['Networks']) != {self.network}
                    or any(m.get('Destination') != '/tmp' or m.get('Type') != 'tmpfs' for m in row.get('Mounts', []))):
                raise DockerError('gateway-attestation')
            docker.command('start', self.name)
            docker.command('exec', '-i', self.name, 'python3', '-c', TOKEN_LOAD,
                           data=json.dumps([token, run_id, nonce, before, after] + ([probe, outside] if probe else [])).encode())
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if docker.result('exec', self.name, 'python3', '-c', 'from pathlib import Path; assert Path("/tmp/r10-gateway/ready").is_file()', timeout=3)[0] == 0:
                    break
                time.sleep(.2)
            else:
                raise DockerError('gateway-not-ready')
        except BaseException:
            self.close()
            raise

    def evidence(self) -> dict[str, Any]:
        deadline = time.monotonic() + EVIDENCE_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('gateway-evidence-not-quiescent')
            row = json.loads(self.docker.command('exec', self.name, 'python3', '-c', READ_LEDGER,
                                                 self.run_id, self.phase, limit=2*1024**2,
                                                 timeout=remaining))
            if settled_evidence(row):
                return {'ledger': row['ledger'], 'fixture': row['fixture']}
            time.sleep(min(EVIDENCE_POLL, max(0., deadline - time.monotonic())))

    def diagnostic(self) -> dict[str, Any]:
        # Read only bounded counters from the already trusted gateway. The
        # fixture file may not exist if the first upstream turn was rejected.
        script = """import json,sys,pathlib
from opencode_pipeline.v2_ledger import Ledger
p=pathlib.Path('/tmp/r10-gateway')
rows=Ledger(p/'ledger.db',sys.argv[1],sys.argv[2]).rows()
requests=[r for r in rows if r.get('event')=='request']
results=[r for r in rows if r.get('event')=='result']
print(json.dumps({'requests':len(requests),'results':len(results),'successful':sum(r.get('status')=='ok' for r in results),'fixture_exists':(p/'fixture.json').is_file()}))
"""
        raw = self.docker.command('exec', self.name, 'python3', '-c', script,
                                  self.run_id, self.phase, timeout=10, limit=4096)
        row = json.loads(raw)
        keys = ('requests', 'results', 'successful')
        if (not isinstance(row, dict) or set(row) != {*keys, 'fixture_exists'}
                or any(type(row[k]) is not int or not 0 <= row[k] <= 100 for k in keys)
                or type(row['fixture_exists']) is not bool):
            raise ValueError('gateway-diagnostic-shape')
        return dict(row)

    def close(self) -> None:
        if self.docker.result('inspect', self.name, timeout=10)[0] == 0:
            self.docker.remove(self.name)
        self.docker.command('network', 'rm', self.network, timeout=30)


def verify_ledger(row: dict[str, Any]) -> None:
    fixture = row['fixture']
    if fixture.get('issued') is not True or fixture.get('replayed') is not True:
        raise ValueError('fixture-not-observed')
    attempts: dict[str, dict[str, Any]] = {}
    calls = []
    for event in row['ledger']:
        bucket = attempts.setdefault(event['id'], {})
        kind = event['event']
        if kind not in ('request', 'result') or kind in bucket or (kind == 'result' and 'request' not in bucket):
            raise ValueError('ledger-order')
        bucket[kind] = event
    if not 1 <= len(attempts) <= 12:
        raise ValueError('ledger-count')
    for attempt in attempts.values():
        if set(attempt) != {'request', 'result'} or attempt['result']['status'] != 'ok' or attempt['request'].get('canary_hit'):
            raise ValueError('ledger-incomplete')
        calls.extend(attempt['result']['tools'])
    if calls != [{'id': fixture['call_id'], 'name': 'edit', 'arguments_sha256': fixture['arguments_sha256']}]:
        raise ValueError('ledger-tool-witness')

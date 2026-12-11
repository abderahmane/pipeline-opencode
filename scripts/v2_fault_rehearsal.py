"""Q5/Q7: real local Gateway and SQLite fault rehearsal, no provider or Docker.

A killed disposable process proves the persistence of a reservation, not
container quiescence or a real OpenCode session outcome.
"""
from __future__ import annotations

import io
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterable, Iterator
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_budget import Budget, BudgetDenied, Limits, Routes
from opencode_pipeline.v2_gateway import Gateway, IncompleteResponse
from opencode_pipeline.v2_ledger import Ledger
from scripts.v2_campaign_resume import write_json

MODES = ('rate-limit', 'child-error', 'timeout', 'empty-stream', 'truncated-stream', 'cancel', 'disconnect')
CHUNK = b'data: {"choices":[{"index":0,"delta":{"content":"fixture"},"finish_reason":"stop"}]}\n\n'
DONE = b'data: [DONE]\n\n'


class FixtureResponse:
    def __init__(self, mode: str, budget: Budget):
        self.mode, self.budget = mode, budget
        self.status_code = {'rate-limit': 429, 'child-error': 500}.get(mode, 200)
        self.closed = False

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        if self.mode == 'empty-stream':
            return
        yield CHUNK
        if self.mode == 'cancel':
            self.budget.cancel()
        if self.mode != 'truncated-stream':
            yield DONE

    def close(self) -> None:
        self.closed = True


def fault(root: Path, mode: str, phase: str) -> dict[str, Any]:
    if mode not in MODES or phase not in ('tdd', 'code-review'):
        raise ValueError('invalid-fault-fixture')
    root.mkdir(mode=0o700)
    role = 'developer' if phase == 'tdd' else 'auditor'
    token = secrets.token_hex(32)
    budget = Budget(root/'budget.db', 'fixture', Limits(1, 60, 1))
    ledger = Ledger(root/'ledger.db', 'fixture', phase)
    calls: list[str] = []
    responses: list[FixtureResponse] = []
    closes: list[bool] = []

    def post(body: dict[str, Any], key: str, timeout: float) -> tuple[FixtureResponse, Callable[[], None]]:
        calls.append(body['model'])
        if mode == 'timeout':
            raise TimeoutError('synthetic timeout')
        response = FixtureResponse(mode, budget)
        responses.append(response)
        return response, lambda: closes.append(True)

    gateway = Gateway(budget, Routes(('main',), ('dev', 'dev-fallback'), ('audit', 'audit-fallback')),
                      token=token, upstream_key='synthetic-fixture', child_role=role, post=post, ledger=ledger)

    def request() -> tuple[list[str], Iterable[bytes]]:
        body = json.dumps({'model': role, 'messages': [], 'stream': True}).encode()
        status: list[str] = []
        result = gateway({'PATH_INFO': '/v1/chat/completions', 'REQUEST_METHOD': 'POST',
                          'HTTP_AUTHORIZATION': 'Bearer '+token, 'CONTENT_LENGTH': str(len(body)),
                          'wsgi.input': io.BytesIO(body)}, lambda s, h: status.append(s))
        return status, result

    status, stream = request()
    failure = None
    try:
        if mode == 'disconnect':
            next(iter(stream))
            if not isinstance(stream, Generator):
                raise ValueError('synthetic-stream-not-generator')
            stream.close()
        else:
            b''.join(stream)
    except (TimeoutError, IncompleteResponse) as exc:
        failure = type(exc).__name__
    before = budget.summary()
    rows = ledger.rows()
    retry, stream = request()
    b''.join(stream)
    after = Budget(root/'budget.db', 'fixture', Limits(1, 60, 1)).summary()
    expected_outcome = 'failed' if mode in ('rate-limit', 'child-error') else 'uncertain'
    expected_http = ('429 Too Many Requests' if mode == 'rate-limit' else '502 Bad Gateway'
                     if mode in ('child-error', 'timeout') else '200 OK')
    expected_failure = ('IncompleteResponse' if mode in ('empty-stream', 'truncated-stream') else
                        'TimeoutError' if mode == 'cancel' else None)
    checks = {
        'http': status == [expected_http], 'failure': failure == expected_failure,
        'one_upstream': calls == ['dev' if phase == 'tdd' else 'audit'],
        'ledger_pair': len(rows) == 2 and rows[0]['id'] == rows[1]['id']
                       and [r['event'] for r in rows] == ['request', 'result']
                       and rows[1]['status'] == expected_outcome and ledger.rows() == rows,
        'reservation': before['calls'] == 1 and before['active'] == int(expected_outcome == 'uncertain'),
        'cancel_state': before['cancelled'] is (mode == 'cancel'),
        'no_replay': retry == ['429 Too Many Requests'] and after == before,
        'transport_closed': all(r.closed for r in responses) and len(closes) == len(responses),
    }
    return {'case': mode, 'phase': phase, 'status': 'PASS' if all(checks.values()) else 'INCONCLUSIVE',
            'checks': checks, 'ledger_outcome': expected_outcome, 'observed_http': status,
            'observed_failure': failure, 'budget': after}


CRASH = '''from pathlib import Path
import sys,time
from opencode_pipeline.v2_budget import Budget,Limits
from opencode_pipeline.v2_ledger import Ledger
p=Path(sys.argv[1]); b=Budget(p/'budget.db','crash',Limits(2,60,1))
b.admit('attempt','developer','dev')
Ledger(p/'ledger.db','crash','tdd').append('attempt','request',{'alias':'developer'})
print('reserved',flush=True)
time.sleep(60)
'''


def crash(root: Path) -> dict[str, Any]:
    root.mkdir(mode=0o700)
    proc = subprocess.Popen([sys.executable, '-c', CRASH, str(root)], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env={k: os.environ[k] for k in ('PATH', 'HOME', 'LANG') if k in os.environ})
    # Wait for the durable request, not an arbitrary sleep. Only our own child is killed.
    ready = False
    try:
        end = time.monotonic() + 10
        while time.monotonic() < end and proc.poll() is None:
            try:
                if Ledger(root/'ledger.db', 'crash', 'tdd').rows():
                    ready = True
                    break
            except (OSError, sqlite3.Error):
                pass
            time.sleep(.02)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)
    budget = Budget(root/'budget.db', 'crash', Limits(2, 60, 1))
    blocked = False
    try:
        budget.admit('retry', 'developer', 'dev')
    except BudgetDenied:
        blocked = True
    observed = budget.summary()
    rows = Ledger(root/'ledger.db', 'crash', 'tdd').rows()
    checks = {'reserved_before_kill': ready, 'child_killed': proc.returncode == -9,
              'reservation_retained': observed['calls'] == observed['active'] == 1,
              'retry_blocked': blocked, 'unmatched_request_retained': rows == [
                  {'id': 'attempt', 'event': 'request', 'alias': 'developer'}]}
    return {'case': 'local-process-crash', 'checks': checks, 'status': 'PASS' if all(checks.values()) else 'INCONCLUSIVE',
            'budget': observed, 'container_quiescence_proved': False}


def rehearsal(root: Path) -> dict[str, Any]:
    root.mkdir(mode=0o700)
    rows = [fault(root/f'{phase}-{mode}', mode, phase) for phase in ('tdd', 'code-review') for mode in MODES]
    rows.append(crash(root/'crash'))
    report = {'schema': 'v2-local-fault-rehearsal/1', 'scope': 'real-local-gateway-synthetic-upstream-local-child-only',
              'status': 'PASS' if all(r['status'] == 'PASS' for r in rows) else 'INCONCLUSIVE',
              'cases': rows, 'qualified': False, 'production_ready': False}
    write_json(root/'report.json', report)
    return report

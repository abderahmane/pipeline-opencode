"""Offline native parent/child qualification through the external transport.

Only the two existing positive G3 cases are accepted. No real key, gateway
service, repository, model endpoint, publication or production admission.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_budget import Budget, Limits, Routes
from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_external_gateway import (
    PORTS,
    ProbeQuota,
    Reply,
    Route,
    native_call_limit,
)
from opencode_pipeline.v2_external_live import native_transport
from opencode_pipeline.v2_failure_detail import (
    gateway_rows_diagnostic,
    safe_diagnostics,
)
from opencode_pipeline.v2_gateway import Gateway
from opencode_pipeline.v2_ledger import Ledger, title_prompt_digest
from opencode_pipeline.v2_recovery import durable
from scripts import v2_actions_prepare as prep
from scripts.v2_external_live import (
    Quiet,
    UnixServer,
    relay_close,
    relay_start,
    runtime_failure,
)
from scripts.v2_r10_native_fixture import NativeFixture
from scripts.v2_wire_probe import completion

CASES = {'developer-edit': ('tdd', 'developer'), 'auditor-read': ('code-review', 'auditor')}
KEY = 'synthetic-external-delegation-only'
# Synthetic quotas are isolated by case AND role, not a real provider quota.
# The existing six-attempt native transport cap still applies per fixture route.
# The historical G3 total is 12 for one parent/child exercise.
FIXTURE_CALLS = 12
# A WSGI response is an iterator: the agent can observe the last byte before
# the generator's finally block has committed the ledger result. Evidence must
# wait for that bounded settlement, then still reconcile strictly.
RECONCILE_TIMEOUT = 5.0
RECONCILE_POLL = 0.01


class RequestTracker:
    """Count WSGI requests whose response iterator has not been finalized."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: set[str] = set()

    def start(self) -> str:
        token = uuid.uuid4().hex
        with self._lock:
            self._active.add(token)
        return token

    def finish(self, token: str) -> None:
        with self._lock:
            self._active.discard(token)

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._active)


class GuardedResponse:
    """A WSGI response that always finalizes, even if never iterated.

    A generator's finally block does not run until its first next() call, so a
    server closing an untouched response would otherwise leave a request in
    flight forever. close() is idempotent and finalizes exactly once.
    """

    def __init__(self, response: Iterable[bytes], tracker: RequestTracker, token: str) -> None:
        self._iterator: Iterator[bytes] = iter(response)
        self._tracker = tracker
        self._token = token
        self._closed = False

    def __iter__(self) -> GuardedResponse:
        return self

    def __next__(self) -> bytes:
        if self._closed:
            raise StopIteration
        try:
            return next(self._iterator)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            close = getattr(self._iterator, 'close', None)
            if close is not None:
                close()
        finally:
            self._tracker.finish(self._token)


class DelegationTransport:
    def __init__(self, case: str, nonce: str, outside: str, directory: Path, *, cycle_stage: str | None = None):
        if case not in CASES:
            raise ValueError('external-delegation-case')
        self.phase, self.child = CASES[case]
        self.fixture = NativeFixture(case, nonce, outside)
        if cycle_stage is not None:
            from scripts.v2_external_cycle import case_for, contents

            if case != case_for(cycle_stage):
                raise ValueError('external-cycle-case')
            before, after = contents(cycle_stage)
            self.fixture.before = before.rstrip('\n')
            self.fixture.after = after.rstrip('\n')
        self.quota = ProbeQuota(directory)
        # Do not pin a day here: reserve() books on the real UTC day, which can
        # change between the parent and child calls. Reconciliation reads the
        # days actually present in the reservation ledger.
        self.routes = {role: Route('freellmapi', 'fixture-' + role, 'fixture-model-' + role,
                                  'fixture-model-' + role, PORTS['freellmapi'])
                       for role in ('orchestrator', self.child)}
        self.posts = {route.request_model: native_transport(route, self.quota, confirmed=True, send=self.send)
                      for route in self.routes.values()}

    def send(self, route: Route, key: str, body: dict[str, Any] | None) -> Reply:
        role = next((alias for alias, selected in self.routes.items() if selected == route), None)
        if key != KEY or role is None:
            raise ValueError('external-delegation-fixture-route')
        if body is None:
            return Reply(200, {}, json.dumps({'data': [{'id': route.request_model}]}).encode())
        if body.get('model') != route.request_model or body.get('stream') is not False:
            raise ValueError('external-delegation-fixture-model')
        # The external adapter converts SSE to nonstreaming and removes the
        # stream_options envelope. Restore the original title protocol shape
        # for the existing fixture's title-only classifier, not for routing.
        title_body = {'model': role, 'messages': body['messages'], 'stream': True,
                      'stream_options': {'include_usage': True}}
        if not body.get('tools') and title_prompt_digest(title_body) is not None:
            raw = completion(role, False, self.fixture.title)
        else:
            raw = self.fixture.reply({**body, 'model': role})
        data = json.loads(raw)
        for call in data['choices'][0]['message'].get('tool_calls', []):
            fn = call['function']
            expected = ('subagent', {'agent': self.fixture.child, 'description': 'Synthetic delegation',
                         'prompt': self.fixture.prompt}) if role == 'orchestrator' else (self.fixture.case.tool, self.fixture.arguments())
            if (fn['name'], json.loads(fn['arguments'])) != expected:
                raise ValueError('external-delegation-tool-boundary')
        data['model'] = route.model
        return Reply(200, {'x-routed-via': route.identity, 'x-fallback-attempts': '0'}, json.dumps(data).encode())

    def post(self, body: dict[str, Any], key: str, timeout: float) -> Any:
        model = body.get('model')
        if key != KEY or not isinstance(model, str) or model not in self.posts:
            raise ValueError('external-delegation-fixture-route')
        # No new tool grants. The pinned G3 profile already scopes permissions;
        # expose to the simulated upstream only the tools needed by this phase.
        role = next(alias for alias, route in self.routes.items() if route.request_model == model)
        wanted = {'subagent'} if role == 'orchestrator' else {'read', 'edit'} if role == 'developer' else {'read'}
        if 'tools' in body:
            body = {**body, 'tools': [tool for tool in body['tools'] if tool.get('function', {}).get('name') in wanted]}
        return self.posts[model](body, key, timeout)

    def accounting(self, ledger: list[dict[str, Any]], budget: dict[str, Any]) -> dict[str, Any]:
        requests = [row for row in ledger if row['event'] == 'request']
        results = [row for row in ledger if row['event'] == 'result']
        if (not requests or len(requests) != len(results) or len({row['id'] for row in requests}) != len(requests)
                or {row['id'] for row in requests} != {row['id'] for row in results}
                or any(row.get('status') != 'ok' for row in results)
                or budget['active'] != 0 or budget['expired'] or budget['calls'] != len(requests)
                or len(requests) > FIXTURE_CALLS):
            raise ValueError('external-delegation-accounting')
        counts = {}
        for role, route in self.routes.items():
            count = sum(row.get('alias') == role and row.get('upstream_model') == route.request_model for row in requests)
            # Reconcile against the real reservation rows, not a day captured
            # before a possible UTC rollover. Each day must still respect the
            # unchanged provider/day ceiling.
            per_day = self.quota.reservation_days(route)
            quota = self.quota.summary_reservations(route, per_day)
            if (count < 1 or quota['attempts'] != count or quota['unreported_attempts'] != 0
                    or quota['by_status'] != {'SYNTHETIC_PASS': count}
                    or sum(per_day.values()) != count
                    or any(calls > native_call_limit(route) for calls in per_day.values())
                    or budget['by_role'][role] != count or budget['ok_by_role'][role] != count
                    or budget['by_model'].get(route.request_model) != count):
                raise ValueError('external-delegation-accounting')
            counts[role] = {'route': route.identity, 'calls': count, 'reported_tokens': quota['reported_tokens'],
                            'reservation_days': sorted(per_day)}
        if sum(row['calls'] for row in counts.values()) != len(requests):
            raise ValueError('external-delegation-accounting')
        return {'status': 'PASS', 'mode': 'FIXTURE', 'roles': counts, 'calls': len(requests),
                'scope': 'offline-case-role-quota', 'real_inference_calls': 0}


def observe_http(app: Callable[[dict[str, Any], Callable], Iterable[bytes]], counts: Counter[int],
                 tracker: RequestTracker | None = None) -> Callable:
    """Observe only status codes, including pre-ledger rejections."""
    def observed(env: dict[str, Any], start: Callable) -> Iterable[bytes]:
        def record(status: str, headers: list[tuple[str, str]], *args: Any) -> Any:
            code = status.split(' ', 1)[0]
            if len(code) == 3 and code.isascii() and code.isdecimal() and 100 <= int(code) <= 599:
                counts[int(code)] += 1
            return start(status, headers, *args)
        if tracker is None:
            return app(env, record)
        token = tracker.start()
        try:
            response = app(env, record)
        except BaseException:
            tracker.finish(token)
            raise
        # Closing the wrapper also closes the app iterator, whose finally block
        # commits the ledger result and closes the budget. It is safe to close
        # before the first byte, after an early break, or at normal exhaustion.
        return GuardedResponse(response, tracker, token)
    return observed


def reconcile_gateway(transport: DelegationTransport, ledger: Ledger, budget: Budget,
                      tracker: RequestTracker, *, timeout: float | None = None,
                      poll: float = RECONCILE_POLL, clock: Callable[[], float] = time.monotonic,
                      sleep: Callable[[float], None] = time.sleep) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Wait for in-flight settlement, then apply the unchanged strict reconciliation."""
    # Resolve the constant at call time so a bounded test override is honoured;
    # a definition-time default would silently keep the production deadline.
    allowed = RECONCILE_TIMEOUT if timeout is None else timeout
    deadline = clock() + allowed
    while True:
        if tracker.count == 0:
            rows = ledger.rows()
            try:
                return rows, transport.accounting(rows, budget.summary())
            except ValueError as exc:
                if exc.args != ('external-delegation-accounting',):
                    raise
        if clock() >= deadline:
            raise ValueError('gateway-evidence-not-quiescent')
        sleep(poll)


class ExternalFixtureGateway:
    """Same private gateway interface as GatewayRun, using the external adapter."""
    def __init__(self, docker: Docker, helper: str, rid: str, token: str, nonce: str, seccomp: Path,
                 directory: Path, *, probe: str, phase: str, outside: str, cycle_stage: str | None = None):
        if probe not in CASES or CASES[probe][0] != phase:
            raise ValueError('external-delegation-case')
        self.transport = DelegationTransport(probe, nonce, outside, directory / 'external-quota',
                                             cycle_stage=cycle_stage)
        self.budget = Budget(directory / 'external-budget.db', rid, Limits(FIXTURE_CALLS, 240, 1))
        self.ledger = Ledger(directory / 'external-ledger.db', rid, phase)
        routes = self.transport.routes
        denied = 'fixture-denied-model'
        app = Gateway(self.budget, Routes((routes['orchestrator'].request_model,),
                      (routes['developer'].request_model if 'developer' in routes else denied,),
                      (routes['auditor'].request_model if 'auditor' in routes else denied,)),
                      token=token, upstream_key=KEY, child_role=self.transport.child,
                      post=self.transport.post, ledger=self.ledger, canaries=(nonce,))
        # Seal bounded fixture responses before the client can close the stream.
        # Keep uncertain/incomplete upstream attempts blocked by Gateway.
        app.buffered_responses = True
        self.http_counts: Counter[int] = Counter()
        self.in_flight = RequestTracker()
        self.stack = ExitStack()
        try:
            temp = self.stack.enter_context(tempfile.TemporaryDirectory(prefix='v2-delegate-', dir='/tmp'))
            path = Path(temp) / 'relay.sock'
            server = self.stack.enter_context(UnixServer(str(path), Quiet))
            server.set_app(observe_http(app, self.http_counts, self.in_flight))
            path.chmod(0o666)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.stack.callback(thread.join, 60)
            self.stack.callback(server.shutdown)
            self.network, relay = relay_start(docker, helper, rid, seccomp, path)
            self.stack.callback(relay_close, docker, self.network, relay)
        except BaseException:
            self.close()
            raise

    def evidence(self) -> dict[str, Any]:
        ledger, accounting = reconcile_gateway(self.transport, self.ledger, self.budget, self.in_flight)
        return {'ledger': ledger, 'fixture': self.transport.fixture.evidence(), 'external_transport': accounting}

    def diagnostic(self) -> dict[str, Any]:
        rows = self.ledger.rows()
        budget = self.budget.summary()
        fixture = self.transport.fixture.evidence()
        counts = self.http_counts.copy()
        detail = gateway_rows_diagnostic(rows)
        detail.update(relay_http_statuses=sorted(counts), relay_responses=sum(counts.values()),
                      relay_4xx=sum(n for code, n in counts.items() if 400 <= code < 500),
                      relay_5xx=sum(n for code, n in counts.items() if 500 <= code < 600),
                      budget_calls=budget['calls'], budget_active=budget['active'], budget_expired=budget['expired'],
                      in_flight=self.in_flight.count,
                      fixture_errors=fixture['errors'], child_requests=fixture['child_requests'],
                      **{key: fixture[key] for key in ('tool_issued', 'tool_result', 'delegation_issued', 'read_seen')})
        clean = safe_diagnostics({'gateway': detail})
        return dict(clean['gateway'])

    def close(self) -> None:
        try:
            self.budget.cancel()
        finally:
            self.stack.close()


def run(out: Path) -> dict[str, Any]:
    from scripts.v2_r10_behavior import native_case

    if out.resolve() != out or out.exists():
        raise ValueError('external-delegation-output')
    # Refuse even an accidentally supplied real gateway credential. The new
    # executable cannot opt into LIVE and has no real transport argument.
    if any(os.getenv(name) for name in ('V2_GATEWAY_API_KEY', 'V2_GATEWAY_ENV_FILE', 'V2_GATEWAY_STATE_B64')):
        raise ValueError('external-delegation-refuses-credentials')
    out.mkdir(mode=0o700)
    prior_umask = os.umask(0o077)
    report: dict[str, Any] = {'schema': 'v2-external-native-delegation/1', 'status': 'BLOCKED',
        'transport_mode': 'FIXTURE', 'synthetic': True, 'pilot_only': True, 'real_inference_calls': 0,
        'live_admission': False, 'production_ready': False, 'published': False,
        'native_ecc_commands_qualified': False, 'tdd_cycle_qualified': False, 'audit_independence_proven': False,
        'cases': {}}
    try:
        docker = Docker()
        old, _, refs = prep.historical()
        images = prep.restore_pinned(docker, refs, old)
        scanner = out / 'gitleaks'
        prep.copy_scanner(docker, images['ecc'], scanner, old['scanner_sha256'])
        for name in CASES:
            result = native_case(name, out / name, docker, old, prep.OLD / 'seccomp.json', scanner,
                                 old['scanner_sha256'], external_fixture=True)
            # Publish only a small, bounded summary, not G3's full ledger.
            session = result.get('session', {})
            report['cases'][name] = {'status': result['status'], 'session': {
                key: session.get(key) for key in ('status', 'consistent', 'sessions', 'independent_reader')},
                'delegation_proof': result.get('delegation_proof'), 'external_transport': result.get('external_transport'),
                'failed_step': result.get('failed_step')}
            if (result['status'] != 'PASS' or result.get('delegation_proof') != 'independent-session-and-ledger'
                    or result.get('external_transport', {}).get('status') != 'PASS'
                    or session.get('status') != 'PASS' or session.get('consistent') is not True
                    or session.get('sessions') != 2 or session.get('independent_reader') is not True):
                return report
        report['status'] = 'FIXTURE_NATIVE_DELEGATION_PASS'
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        report['runtime_reason'] = runtime_failure(exc)
    finally:
        try:
            durable(out / 'summary.json', json.dumps(report, sort_keys=True).encode())
        finally:
            os.umask(prior_umask)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    report = run(args.out)
    print(json.dumps(report, sort_keys=True))
    return 0 if report['status'] == 'FIXTURE_NATIVE_DELEGATION_PASS' else 2


if __name__ == '__main__':
    raise SystemExit(main())

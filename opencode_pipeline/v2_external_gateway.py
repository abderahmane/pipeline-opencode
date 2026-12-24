"""Loopback-only experimental gateway qualification, not LIVE admission.

These clients never receive a repository, issue, tool execution or GitLab key.
An operator must isolate the upstream account before a synthetic inference.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting

from .v2_budget import ROLES
from .v2_contract import parse_json

GATEWAYS = frozenset({'freellmapi', 'omniroute'})
PORTS = {'freellmapi': 3001, 'omniroute': 20128}
BOOTSTRAP_MODELS = frozenset({'openai/gpt-oss-20b', 'openai/gpt-oss-120b'})
MAX_RESPONSE = setting('v2_external_gateway.max_response', 2 * 1024 * 1024)
MAX_OUTPUT = setting('v2_external_gateway.max_output', 256)
RESERVATION = setting('v2_external_gateway.reservation', 2048)  # Local accounting unit, not a provider token guarantee.
NATIVE_DAILY_CALLS = setting('v2_external_gateway.native_daily_calls', 1000)  # Authorized Groq native pilot ceiling, shared per provider/day.
OTHER_NATIVE_DAILY_CALLS = setting('v2_external_gateway.other_native_daily_calls', 6)  # Unchanged ceiling for other providers and delegation fixtures.
NATIVE_RESERVATION = setting('v2_external_gateway.native_reservation', 32768)
DAILY_CALLS = setting('v2_external_gateway.daily_calls', 3)  # Shared local provider cap across both gateways; not account-wide.
TIMEOUT = setting('v2_external_gateway.timeout', 45)
IDENTIFIER = re.compile(r'[A-Za-z0-9_.:-]+(?:/[A-Za-z0-9_.:-]+)*\Z')
PROVIDER = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}\Z')


def external_model(model: str) -> bool:
    return model.partition('/')[0].casefold() in GATEWAYS


def _exact_id(value: str) -> bool:
    return (len(value) <= 160 and bool(IDENTIFIER.fullmatch(value))
            and all(part not in {'.', '..'} for part in value.split('/'))
            and value.split('/')[0].casefold().split(':')[0] not in {'auto', 'fusion', 'combo'})


@dataclass(frozen=True)
class Route:
    gateway: str
    provider: str
    model: str
    request_model: str
    port: int
    qualified_dispatch: bool = False

    def __post_init__(self) -> None:
        if self.gateway not in GATEWAYS or not PROVIDER.fullmatch(self.provider):
            raise ValueError('gateway-route')
        if not _exact_id(self.model) or not _exact_id(self.request_model):
            raise ValueError('gateway-model')
        if self.provider in GATEWAYS or self.provider in {'auto', 'fusion', 'combo'}:
            raise ValueError('gateway-provider')
        if self.gateway == 'omniroute' and self.request_model != self.identity:
            raise ValueError('gateway-model-pin')
        if type(self.port) is not int or not 1024 <= self.port <= 65535:
            raise ValueError('gateway-port')
        if type(self.qualified_dispatch) is not bool or (self.qualified_dispatch and not bootstrap_route(self)):
            raise ValueError('gateway-qualified-dispatch')

    @property
    def wire_model(self) -> str:
        # Only the reviewed ephemeral bootstrap sets this flag after exact
        # administrative route readback. Native OpenCode keeps its own ID.
        return self.provider + ':' + self.model if self.qualified_dispatch else self.request_model

    @property
    def identity(self) -> str:
        return self.provider + '/' + self.model

    def headers(self) -> dict[str, str]:
        if self.gateway == 'freellmapi':
            return {'X-FreeLLM-Cache': 'off', 'X-FreeLLM-Compress': 'off'}
        return {'X-OmniRoute-No-Cache': 'true', 'X-OmniRoute-Budget-Fallback': 'strict',
                'x-omniroute-provider': self.provider}

    def body(self, *, tools: bool) -> dict[str, Any]:
        # Fixed, public canary only. No arbitrary caller prompt or code.
        body: dict[str, Any] = {
            'model': self.wire_model, 'stream': False, 'max_tokens': MAX_OUTPUT,
            'messages': [{'role': 'user', 'content': 'Reply exactly: GATEWAY_OK'}],
        }
        if tools:
            body['messages'][0]['content'] = 'Call the function canary with value GATEWAY_OK.'
            body['tools'] = [{'type': 'function', 'function': {'name': 'canary',
                'description': 'Synthetic tool; never executed', 'parameters': {
                    'type': 'object', 'properties': {'value': {'type': 'string'}},
                    'required': ['value'], 'additionalProperties': False}}}]
            body['tool_choice'] = {'type': 'function', 'function': {'name': 'canary'}}
        return body


def native_call_limit(route: Route) -> int:
    return NATIVE_DAILY_CALLS if route.provider == 'groq' else OTHER_NATIVE_DAILY_CALLS


def bootstrap_route(route: Route) -> bool:
    return (route.gateway == 'freellmapi' and route.provider == 'groq'
            and route.model in BOOTSTRAP_MODELS and route.request_model == route.model
            and route.port == PORTS['freellmapi'])


@dataclass(frozen=True)
class Reservation:
    attempt: str
    remaining: int


class ProbeQuota:
    """Conservative durable reservations; failed/uncertain calls are not refunded."""

    def __init__(self, directory: Path, *, day: Callable[[], str] | None = None):
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or directory.resolve() != directory.absolute()
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError('gateway-ledger-directory')
        self.path = directory / 'gateway-quota.sqlite3'
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise ValueError('gateway-ledger-file')
        finally:
            os.close(fd)
        self.day = day or (lambda: datetime.now(UTC).date().isoformat())
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS attempts (id TEXT PRIMARY KEY, day TEXT NOT NULL, '
                       'gateway TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, '
                       'request_model TEXT NOT NULL, status TEXT NOT NULL, http INTEGER, tokens INTEGER)')
            # In-place migration preserves every legacy reservation, including PENDING.
            columns = {row[1] for row in db.execute('PRAGMA table_info(attempts)')}
            for column in ('run_id', 'role'):
                if column not in columns:
                    db.execute(f'ALTER TABLE attempts ADD COLUMN {column} TEXT')
            db.execute('CREATE TABLE IF NOT EXISTS native_runs (id TEXT PRIMARY KEY, day TEXT NOT NULL, '
                       'gateway TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, '
                       'request_model TEXT NOT NULL, port INTEGER NOT NULL, dispatch INTEGER NOT NULL, '
                       'role TEXT NOT NULL, status TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS attempts_run ON attempts(run_id)')

    def _binding(self, route: Route, role: str, day: str) -> tuple[str, str, str, str, str, int, int, str]:
        if role not in ROLES:
            raise ValueError('gateway-run-role')
        return (day, route.gateway, route.provider, route.model, route.request_model,
                route.port, int(route.qualified_dispatch), role)

    def start_native_run(self, run_id: str, route: Route, role: str) -> None:
        if not re.fullmatch(r'[a-f0-9]{24}', run_id):
            raise ValueError('gateway-run-id')
        binding = self._binding(route, role, self.day())
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            try:
                db.execute('INSERT INTO native_runs VALUES (?,?,?,?,?,?,?,?,?,?)', (run_id, *binding, 'OPEN'))
            except sqlite3.IntegrityError as exc:
                raise ValueError('gateway-run-replay') from exc

    def _require_open(self, db: sqlite3.Connection, run_id: str, route: Route, role: str, day: str) -> None:
        row = db.execute('SELECT day,gateway,provider,model,request_model,port,dispatch,role,status '
                         'FROM native_runs WHERE id=?', (run_id,)).fetchone()
        if row != (*self._binding(route, role, day), 'OPEN'):
            raise ValueError('gateway-run-binding')

    def _reservation_ceiling(self, route: Route, native: bool) -> int:
        return native_call_limit(route) if native else DAILY_CALLS

    def reserve(self, route: Route, *, native: bool = False, run_id: str | None = None,
                role: str | None = None) -> Reservation:
        if (run_id is None) != (role is None) or (run_id is not None and not native):
            raise ValueError('gateway-run-binding')
        day, attempt = self.day(), uuid.uuid4().hex
        ceiling = self._reservation_ceiling(route, native)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if run_id is not None and role is not None:
                self._require_open(db, run_id, route, role, day)
            row = db.execute('SELECT COUNT(*) FROM attempts WHERE day=? AND provider=?',
                             (day, route.provider)).fetchone()
            if row is None or type(row[0]) is not int or not 0 <= row[0] < ceiling:
                raise ValueError('gateway-local-quota-exhausted')
            count = int(row[0]) + 1
            db.execute('INSERT INTO attempts(id,day,gateway,provider,model,request_model,status,http,tokens,run_id,role) '
                       'VALUES (?,?,?,?,?,?,?,NULL,NULL,?,?)',
                       (attempt, day, route.gateway, route.provider, route.model, route.request_model,
                        'PENDING', run_id, role))
        return Reservation(attempt, ceiling - count)

    @staticmethod
    def _summary_rows(rows: list[tuple[Any, ...]]) -> dict[str, Any]:
        return {'scope': 'local-runner-provider-day', 'attempts': len(rows),
                'reported_tokens': sum(row[1] for row in rows if type(row[1]) is int),
                'unreported_attempts': sum(row[1] is None for row in rows),
                'by_status': {status: sum(row[0] == status for row in rows)
                              for status in sorted({row[0] for row in rows})},
                'by_model': {model: sum(row[2] == model for row in rows)
                             for model in sorted({row[2] for row in rows})},
                'by_role': {role: sum(row[3] == role for row in rows)
                            for role in sorted({row[3] for row in rows})}}

    def reservation_days(self, route: Route) -> dict[str, int]:
        """Every day with a real reservation for the provider, with its count."""
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            rows = db.execute('SELECT day, COUNT(*) FROM attempts WHERE provider=? GROUP BY day ORDER BY day',
                              (route.provider,)).fetchall()
        return {day: count for day, count in rows if type(day) is str and type(count) is int}

    def summary_reservations(self, route: Route, days: Mapping[str, int]) -> dict[str, Any]:
        """Summarize exactly the days that hold this provider's reservations."""
        if not days or len(days) > DAILY_CALLS * 8:
            raise ValueError('gateway-ledger-days')
        if any(not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', day)
               or type(count) is not int or count < 1 for day, count in days.items()):
            raise ValueError('gateway-ledger-days')
        marks = ','.join('?' for _ in days)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            rows = db.execute('SELECT status,tokens,model,COALESCE(role, \'unattributed\') FROM attempts '
                              f'WHERE provider=? AND day IN ({marks})',
                              (route.provider, *days)).fetchall()
        return self._summary_rows(rows)

    def summary(self, route: Route, *, day: str | None = None) -> dict[str, Any]:
        # A single-day view remains the conservative default for probes; a run
        # spanning UTC midnight reconciles the actual reservation days instead.
        selected = self.day() if day is None else day
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            rows = db.execute('SELECT status,tokens,model,COALESCE(role, \'unattributed\') FROM attempts '
                              'WHERE day=? AND provider=?', (selected, route.provider)).fetchall()
        return self._summary_rows(rows)

    def seal_native_run(self, run_id: str, route: Route, role: str, calls: int) -> dict[str, Any]:
        if type(calls) is not int or not 1 <= calls <= native_call_limit(route):
            raise ValueError('gateway-run-reconciliation')
        status = 'SYNTHETIC_PASS' if route.gateway == 'freellmapi' else 'INCONCLUSIVE'
        day = self.day()
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self._require_open(db, run_id, route, role, day)
            rows = db.execute('SELECT day,gateway,provider,model,request_model,role,status,http,tokens '
                              'FROM attempts WHERE run_id=?', (run_id,)).fetchall()
            binding = (*self._binding(route, role, day)[:5], role, status, 200)
            if len(rows) != calls or any(row[:8] != binding or type(row[8]) is not int
                                          or not 0 <= row[8] <= NATIVE_RESERVATION for row in rows):
                raise ValueError('gateway-run-reconciliation')
            db.execute('UPDATE native_runs SET status=? WHERE id=?', ('SEALED', run_id))
        return {'status': 'SEALED', 'run_id': run_id, 'role': role, 'route': route.identity,
                'attempts': calls, 'reported_tokens': sum(row[8] for row in rows),
                'scope': 'host-local-reservations-not-upstream-attempts', 'cross_runner_proven': False}

    def finish(self, reservation: Reservation, report: Mapping[str, Any], *, native: bool = False) -> None:
        status = report.get('status')
        if status not in ('REFUSED', 'SYNTHETIC_PASS', 'INCONCLUSIVE'):
            raise ValueError('gateway-ledger-status')
        http = report.get('http')
        usage = report.get('usage')
        tokens = usage.get('total_tokens') if isinstance(usage, dict) else None
        if (http is not None and (type(http) is not int or not 100 <= http <= 599)) or (
                tokens is not None and (type(tokens) is not int or not 0 <= tokens <= (NATIVE_RESERVATION if native else RESERVATION))):
            raise ValueError('gateway-ledger-result')
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            cursor = db.execute('UPDATE attempts SET status=?, http=?, tokens=? WHERE id=? AND status=?',
                                (status, http, tokens, reservation.attempt, 'PENDING'))
            if cursor.rowcount != 1:
                raise ValueError('gateway-ledger-attempt')


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Mapping[str, str]
    raw: bytes
    error_class: str | None = None


_ERROR_CODES = ('tool_use_failed', 'invalid_request_error', 'invalid_value',
                'unsupported_value', 'context_length_exceeded', 'model_not_found',
                'provider_rejected_request')
_ERROR_PARAMS = ('tool_choice', 'tools', 'messages', 'max_tokens', 'max_completion_tokens',
                 'reasoning_effort', 'reasoning_format', 'model', 'temperature', 'response_format')
PUBLIC_ERROR_CLASSES = frozenset((*_ERROR_CODES, *('invalid-' + p for p in _ERROR_PARAMS), 'unknown'))


def _bad_request_class(response: http.client.HTTPResponse, deadline: float) -> str:
    # Read at most 16 KiB of a synthetic error, in memory only. Never copy
    # messages, failed generations, raw codes or other upstream text out.
    try:
        if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
            return 'unknown'
        raw = bytearray()
        while time.monotonic() < deadline:
            chunk = response.read1(min(8192, 16385 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > 16384:
                return 'unknown'
        else:
            return 'unknown'
        data = parse_json(bytes(raw))
        error = data.get('error') if isinstance(data, dict) else None
        if isinstance(error, dict):
            code, param = error.get('code'), error.get('param')
            if code == 'tool_use_failed':
                return 'tool_use_failed'
            if isinstance(param, str) and param in _ERROR_PARAMS:
                return 'invalid-' + param
            if isinstance(code, str) and code in _ERROR_CODES:
                return code
            if error.get('type') == 'invalid_request_error':
                # The pinned FreeLLMAPI schema uses a fixed prefix and field path,
                # not an OpenAI param. Emit only an allowlisted root field.
                message = error.get('message')
                if isinstance(message, str):
                    match = re.match(r'Invalid request: ([a-z_]+)(?:\.[A-Za-z0-9_]+)*: ', message)
                    if match and match[1] in _ERROR_PARAMS:
                        return 'invalid-' + match[1]
                return 'invalid_request_error'
    except (ValueError, RecursionError, OSError, http.client.HTTPException):
        pass
    return 'unknown'


def retry_after_seconds(value: str | None) -> int | None:
    # Groq documents delay-seconds. Reject dates, arbitrary text and oversized
    # values instead of publishing or interpreting untrusted header contents.
    if value is None or not re.fullmatch(r'[0-9]{1,5}', value):
        return None
    delay = int(value)
    return delay if delay <= 86400 else None


def request(route: Route, key: str, body: dict[str, Any] | None) -> Reply:
    """Only numeric IPv4 loopback, no proxies, redirects, or client retries."""
    if not key or len(key) > 4096 or any(not 33 <= ord(c) <= 126 for c in key):
        raise ValueError('gateway-key')
    connection = http.client.HTTPConnection('127.0.0.1', route.port, timeout=TIMEOUT)
    deadline = time.monotonic() + TIMEOUT
    headers = {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
               'Accept': 'application/json', 'Accept-Encoding': 'identity', **route.headers()}
    try:
        connection.request('GET' if body is None else 'POST', '/v1/models' if body is None else '/v1/chat/completions',
                           body=None if body is None else json.dumps(body), headers=headers)
        with connection.getresponse() as response:
            if response.status != 200:
                # Only the fixed public synthetic Groq routes may inspect an
                # error classification; no error body ever leaves transport.
                error_class = (_bad_request_class(response, deadline)
                               if response.status == 400 and body is not None and bootstrap_route(route)
                               else None)
                safe_error: dict[str, str] = {}
                if response.status == 429 and body is not None and bootstrap_route(route):
                    values = [v for n, v in response.getheaders() if n.lower() == 'retry-after']
                    delay = retry_after_seconds(values[0]) if len(values) == 1 else None
                    if delay is not None:
                        safe_error['retry-after'] = str(delay)
                return Reply(response.status, safe_error, b'', error_class)
            if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
                raise ValueError('gateway-response-encoding')
            raw = bytearray()
            while chunk := response.read1(8192):
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE or time.monotonic() >= deadline:
                    raise ValueError('gateway-response-bound')
            # Duplicates are ambiguous; never merge identity headers silently.
            safe: dict[str, str] = {}
            for name, value in response.getheaders():
                lower = name.lower()
                if lower in {'x-routed-via', 'x-fallback-attempts', 'x-fallback-trail',
                             'x-omniroute-cache', 'x-omniroute-idempotent'}:
                    if lower in safe:
                        raise ValueError('gateway-duplicate-header')
                    safe[lower] = value
            if key.encode() in raw:
                raise ValueError('gateway-secret-echo')
            return Reply(response.status, safe, bytes(raw))
    finally:
        connection.close()


Transport = Callable[[Route, str, dict[str, Any] | None], Reply]


def catalog(route: Route, key: str, *, transport: Transport = request) -> dict[str, Any]:
    reply = transport(route, key, None)
    if reply.status != 200:
        return {'status': 'REFUSED', 'http': reply.status, 'inference_calls': 0}
    data = parse_json(reply.raw)
    if not isinstance(data, dict) or not isinstance(data.get('data'), list):
        raise ValueError('gateway-catalog')
    if route.qualified_dispatch:
        # The pinned FreeLLMAPI catalog advertises group slugs, not literal
        # platform:model IDs. The admin already proved the sole eligible key
        # and exact model row. Require one ready real group, never select its
        # slug for inference. Virtual entries omit execution_status.
        ready = [row for row in data['data'] if isinstance(row, dict) and row.get('execution_status') == 'ready']
        matches = [row for row in ready if row.get('available') is True
                   and row.get('owned_by') == 'freellmapi' and isinstance(row.get('id'), str)
                   and _exact_id(row['id'])] if len(ready) == 1 else []
        if matches and sum(isinstance(row, dict) and row.get('id') == matches[0]['id'] for row in data['data']) != 1:
            matches = []
    else:
        matches = [row for row in data['data'] if isinstance(row, dict) and row.get('id') == route.request_model]
    return {'status': 'LISTED' if len(matches) == 1 else 'NOT_UNIQUE', 'gateway': route.gateway,
            'requested_model': route.request_model, 'inference_calls': 0, 'free_proven': False}


def probe(route: Route, key: str, quota: ProbeQuota, *, operator_confirmed: bool = False,
          tools: bool = False, transport: Transport = request) -> dict[str, Any]:
    # A user attestation is not machine proof. Even PASS is only synthetic.
    if operator_confirmed is not True:
        raise ValueError('gateway-operator-confirmation-required')
    if catalog(route, key, transport=transport)['status'] != 'LISTED':
        raise ValueError('gateway-catalog-model-unavailable')
    reservation = quota.reserve(route)
    report: dict[str, Any] = {'gateway': route.gateway, 'expected_route': route.identity,
        'requested_model': route.request_model, 'synthetic': True, 'tools_requested': tools,
        'client_attempts': 1, 'attempt_id': reservation.attempt, 'local_daily_remaining': reservation.remaining,
        'reserved_units': RESERVATION,
        'live_admission': False, 'free_proven': False, 'upstream_attempts_proven': False}
    result = _perform_probe(route, key, report, tools=tools, transport=transport)
    quota.finish(reservation, result)
    return result


def _perform_probe(route: Route, key: str, report: dict[str, Any], *, tools: bool,
                   transport: Transport) -> dict[str, Any]:
    try:
        reply = transport(route, key, route.body(tools=tools))
        report['http'] = reply.status
        if reply.status != 200:
            return dict(report, status='REFUSED', reason='http-status')
        data = parse_json(reply.raw)
        if not isinstance(data, dict) or data.get('error') or not isinstance(data.get('choices'), list):
            raise ValueError('gateway-response')
        if data.get('model') not in (route.model, route.identity):
            return dict(report, status='REFUSED', reason='model-mismatch')
        if route.gateway == 'freellmapi':
            if reply.headers.get('x-routed-via') != route.identity:
                return dict(report, status='REFUSED', reason='route-mismatch-or-missing')
            if reply.headers.get('x-fallback-attempts') not in (None, '0') or reply.headers.get('x-fallback-trail'):
                return dict(report, status='REFUSED', reason='fallback-observed')
            report['identity'] = 'GATEWAY_REPORTED_MATCH'
        else:
            if reply.headers.get('x-omniroute-cache', '').upper() == 'HIT' or reply.headers.get('x-omniroute-idempotent') == 'true':
                return dict(report, status='REFUSED', reason='cached-response')
            # No authenticated actual-upstream receipt established in this audit.
            report['identity'] = 'UPSTREAM_NOT_PROVEN'
        usage = data.get('usage')
        if not isinstance(usage, dict):
            raise ValueError('gateway-usage-missing')
        prompt, completion, total = (usage.get(k) for k in ('prompt_tokens', 'completion_tokens', 'total_tokens'))
        if (type(prompt) is not int or type(completion) is not int or type(total) is not int
                or min(prompt, completion, total) < 0):
            raise ValueError('gateway-usage-invalid')
        if total != prompt + completion or completion > MAX_OUTPUT or total > RESERVATION:
            raise ValueError('gateway-usage-bound')
        report['usage'] = dict(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)
        choices = data['choices']
        if len(choices) != 1 or not isinstance(choices[0], dict) or not isinstance(choices[0].get('message'), dict):
            raise ValueError('gateway-choices')
        message = choices[0]['message']
        if tools:
            calls = message.get('tool_calls')
            if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
                raise ValueError('gateway-tool-canary')
            function = calls[0].get('function')
            if (calls[0].get('type') != 'function' or not isinstance(function, dict)
                    or function.get('name') != 'canary' or not isinstance(function.get('arguments'), str)
                    or parse_json(function['arguments'].encode()) != {'value': 'GATEWAY_OK'}):
                raise ValueError('gateway-tool-canary')
        elif message.get('content') != 'GATEWAY_OK' or message.get('tool_calls'):
            raise ValueError('gateway-text-canary')
        return dict(report, status='SYNTHETIC_PASS' if route.gateway == 'freellmapi' else 'INCONCLUSIVE',
                    canary='PASS')
    except (OSError, http.client.HTTPException, ValueError):
        # Do not leak errors, raw prompts, headers, responses or credentials.
        return dict(report, status='REFUSED', reason='transport-or-contract')

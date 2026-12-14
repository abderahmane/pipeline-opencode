"""Synthetic transport integration for a bounded multi-file issue inventory."""
from __future__ import annotations

import io
import json
from unittest.mock import Mock

import pytest

from opencode_pipeline.v2_budget import Budget, Limits
from opencode_pipeline.v2_external_gateway import PORTS, ProbeQuota, Reply, Route
from opencode_pipeline.v2_external_live import GroqPacer
from opencode_pipeline.v2_ledger import Ledger
from opencode_pipeline.v2_r13_issue_gateway import issue_gateway_candidate
from scripts.v2_r10_gateway import completion

RUN = 'a' * 24
TOKEN = 'local-token-' + 'z' * 32
KEY = 'fixture-upstream-key'
READABLE = frozenset({'src/app.py', 'tests/test_app.py', 'README.md'})
EDITABLE = frozenset({'src/app.py', 'tests/test_app.py'})


class Clock:
    now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def route_for(role):
    model = 'openai/gpt-oss-120b' if role == 'auditor' else 'openai/gpt-oss-20b'
    return Route('freellmapi', 'groq', model, model, PORTS['freellmapi'], True)


def tool(name):
    return {'type': 'function', 'function': {'name': name, 'parameters': {
        'type': 'object', 'properties': {'path': {'type': 'string'}}, 'required': ['path']}}}


def fixture(tmp_path, role='developer', *, calls=None, changed=None, **overrides):
    route = route_for(role)
    quota = ProbeQuota(tmp_path / 'quota')
    clock = Clock()
    pacer = GroqPacer(quota.path, clock=clock, sleep=clock.sleep)
    budget = Budget(tmp_path / 'budget.db', RUN, Limits(8, 600, 1))
    ledger = Ledger(tmp_path / 'ledger.db', RUN, 'tdd' if role == 'developer' else 'code-review')
    seen = []

    def send(selected, key, body):
        assert key == KEY and selected == route
        if body is None:
            return Reply(200, {}, json.dumps({'data': [{'id': 'group', 'owned_by': 'freellmapi',
                'available': True, 'execution_status': 'ready'}]}).encode())
        seen.append(body)
        call = None if not calls else calls[len(seen) - 1]
        row = json.loads(completion(route.model, False, 'done', call))
        headers = {'x-routed-via': route.identity, 'x-fallback-attempts': '0'}
        if changed == 'wrong-route':
            headers['x-routed-via'] = 'other/model'
        if changed == 'fallback':
            headers['x-fallback-attempts'] = '1'
        if changed == 'paid':
            row['usage']['cost'] = 1
        if changed == 'secret':
            row['choices'][0]['message']['content'] = KEY
        if changed == 'rate':
            return Reply(429, {'retry-after': '90'}, b'')
        return Reply(200, headers, json.dumps(row).encode())

    kwargs = dict(role=role, route=route, quota=quota, pacer=pacer, budget=budget,
                  ledger=ledger, token=TOKEN, key=KEY, readable=READABLE,
                  editable=EDITABLE if role == 'developer' else frozenset(),
                  confirmed=True, send=send)
    kwargs.update(overrides)
    app = issue_gateway_candidate(**kwargs)
    return app, quota, ledger, seen, route


def invoke(app, role, *, stream=False, messages=None):
    body = {'model': role, 'stream': stream, 'messages': messages or [
        {'role': 'user', 'content': 'Synthetic issue: update app and test.'}],
        'tools': [tool(name) for name in ('read', 'edit', 'shell', 'subagent')]}
    raw = json.dumps(body).encode()
    start = Mock()
    response = b''.join(app({'HTTP_AUTHORIZATION': 'Bearer ' + TOKEN,
        'PATH_INFO': '/v1/chat/completions', 'REQUEST_METHOD': 'POST',
        'CONTENT_LENGTH': str(len(raw)), 'wsgi.input': io.BytesIO(raw)}, start))
    return start.call_args.args[0], response


def call(name, path, number=1):
    args = {'path': path}
    if name == 'edit':
        args.update(oldString='a', newString='b')
    return {'id': 'call' + str(number), 'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(args)}}


@pytest.mark.parametrize('stream', [False, True])
def test_multi_file_developer(tmp_path, stream):
    calls = [call('read', '/work/tests/test_app.py'), call('edit', '/work/src/app.py', 2)]
    app, quota, ledger, seen, route = fixture(tmp_path, calls=calls)
    for expected in calls:
        status, response = invoke(app, 'developer', stream=stream)
        assert status.startswith('200')
        assert expected['id'].encode() in response
        if stream:
            assert response.endswith(b'data: [DONE]\n\n')
    assert len(seen) == 2
    tools = {t['function']['name']: t['function']['parameters']['properties']['path']['enum']
             for t in seen[0]['tools']}
    assert tools == {'read': sorted('/work/' + p for p in READABLE),
                     'edit': sorted('/work/' + p for p in EDITABLE)}
    assert quota.summary(route)['attempts'] == 2
    assert all(r['status'] == 'ok' for r in ledger.rows() if r['event'] == 'result')


@pytest.mark.parametrize('role', ['orchestrator', 'auditor'])
def test_read_only_roles(tmp_path, role):
    app, _, ledger, seen, route = fixture(tmp_path, role, calls=[call('read', '/work/README.md')])
    assert invoke(app, 'developer')[0].startswith('400')
    assert not seen
    assert invoke(app, role)[0].startswith('200')
    assert [t['function']['name'] for t in seen[0]['tools']] == ['read']
    assert seen[0]['model'] == route.wire_model
    assert all(r['alias'] == role for r in ledger.rows() if r['event'] == 'request')


@pytest.mark.parametrize('role,name,path', [
    ('developer', 'edit', '/work/README.md'), ('developer', 'read', '/etc/passwd'),
    ('developer', 'read', '/work/../src/app.py'), ('developer', 'read', 'src/app.py'),
    ('developer', 'edit', '/work/.env'), ('developer', 'shell', '/work/src/app.py'),
    ('orchestrator', 'edit', '/work/src/app.py'), ('auditor', 'edit', '/work/src/app.py'),
])
def test_invalid_tools_never_delivered(tmp_path, role, name, path):
    app, quota, ledger, _, route = fixture(tmp_path, role, calls=[call(name, path)])
    status, response = invoke(app, role)
    assert not status.startswith('200')
    assert b'call1' not in response
    assert quota.summary(route)['attempts'] == 1
    assert all(r['status'] != 'ok' for r in ledger.rows() if r['event'] == 'result')


@pytest.mark.parametrize('changed', ['wrong-route', 'fallback', 'paid', 'secret', 'rate'])
def test_upstream_failure_no_retry(tmp_path, changed):
    app, quota, ledger, seen, route = fixture(tmp_path, changed=changed)
    assert not invoke(app, 'developer')[0].startswith('200')
    assert len(seen) == quota.summary(route)['attempts'] == 1
    assert all(r['status'] != 'ok' for r in ledger.rows() if r['event'] == 'result')


@pytest.mark.parametrize('overrides', [
    {'confirmed': False}, {'editable': frozenset({'outside.py'})},
    {'readable': frozenset({'.env'}), 'editable': frozenset({'.env'})},
    {'route': route_for('auditor')},
])
def test_construction_refuses_invalid_contract(tmp_path, overrides):
    with pytest.raises(ValueError):
        fixture(tmp_path, **overrides)


def test_history_wrong_path_rejected_before_upstream(tmp_path):
    app, quota, _, seen, route = fixture(tmp_path)
    messages = [{'role': 'assistant', 'tool_calls': [call('read', '/etc/passwd')]}]
    assert not invoke(app, 'developer', messages=messages)[0].startswith('200')
    assert not seen and quota.summary(route)['attempts'] == 0


def test_schema_preserves_existing_restrictions():
    from opencode_pipeline.v2_r13_issue_gateway import narrow_paths
    from opencode_pipeline.v2_real_provider import EditBoundary

    boundary = EditBoundary(READABLE, EDITABLE)
    read = tool('read')
    path = read['function']['parameters']['properties']['path']
    path['enum'] = ['/work/src/app.py', '/outside']
    result = narrow_paths({'tools': [read]}, boundary)
    assert result['tools'][0]['function']['parameters']['properties']['path']['enum'] == ['/work/src/app.py']
    assert path['enum'] == ['/work/src/app.py', '/outside']
    path['enum'] = ['/outside']
    with pytest.raises(ValueError, match='schema-empty'):
        narrow_paths({'tools': [read]}, boundary)


def test_schema_without_path_refused():
    from opencode_pipeline.v2_r13_issue_gateway import narrow_paths
    from opencode_pipeline.v2_real_provider import EditBoundary

    with pytest.raises(ValueError, match='tool-schema'):
        narrow_paths({'tools': [{'function': {'name': 'read', 'parameters': {}}}]},
                     EditBoundary(READABLE, EDITABLE))


def test_overlarge_inventory_refused(tmp_path):
    with pytest.raises(ValueError, match='inventory'):
        fixture(tmp_path, readable=frozenset(f'file-{i}.txt' for i in range(129)))


def test_mismatched_ledger_run_refused(tmp_path):
    ledger = Ledger(tmp_path / 'foreign.db', 'b' * 24, 'tdd')
    with pytest.raises(ValueError, match='ledger scope mismatch'):
        fixture(tmp_path, ledger=ledger)


def test_readonly_role_cannot_receive_writable_inventory(tmp_path):
    with pytest.raises(ValueError, match='real-provider-inventory'):
        fixture(tmp_path, 'auditor', editable=EDITABLE)

from __future__ import annotations

import json
from pathlib import Path

import pytest

from opencode_pipeline.v2_budget import Budget, Limits
from opencode_pipeline.v2_ledger import Ledger
from opencode_pipeline.v2_real_provider import EditBoundary, build_gateway
from scripts.v2_r10_gateway import Response, completion


@pytest.mark.parametrize('tool,args', [
    ('write', {'path': '/work/app.py', 'content': 'x'}),
    ('edit', {'path': '/work/tests.py', 'oldString': 'x', 'newString': 'y'}),
    ('read', {'path': '/work/../.env'}),
    ('read', {'path': '/work/.env'}),
])
def test_real_boundary_denies_tool_or_path(tool, args):
    policy = EditBoundary(frozenset(('app.py', 'tests.py')), frozenset(('app.py',)))
    with pytest.raises(ValueError):
        policy.check_call(tool, args)


def body():
    return {'model': 'real-model', 'messages': [], 'stream': True,
            'tools': [{'type': 'function', 'function': {'name': name}} for name in ('read', 'edit', 'write', 'shell')]}


def test_real_provider_filters_and_buffers_complete_response():
    seen = []
    call = {'id': 'call1', 'type': 'function', 'function': {'name': 'edit', 'arguments': json.dumps({'path': '/work/app.py', 'oldString': 'x', 'newString': 'y'})}}
    raw = completion('real-model', True, '', call)
    def transport(request, key, timeout):
        seen.append(request)
        return Response(raw), lambda: None
    policy = EditBoundary(frozenset(('app.py',)), frozenset(('app.py',)))
    response, close = policy.wrap(transport)(body(), 'dummy', 5)
    assert [t['function']['name'] for t in seen[0]['tools']] == ['read', 'edit']
    assert b''.join(response.iter_content(1024)) == raw
    close()


def test_real_provider_refuses_forced_write_before_release():
    call = {'id': 'call1', 'type': 'function', 'function': {'name': 'write', 'arguments': '{"path":"/work/app.py","content":"x"}'}}
    policy = EditBoundary(frozenset(('app.py',)), frozenset(('app.py',)))
    with pytest.raises(ValueError, match='unadvertised-tool'):
        policy.wrap(lambda *a: (Response(completion('real-model', True, '', call)), lambda: None))(body(), 'dummy', 5)


def test_gateway_requires_real_authorization_and_disables_other_roles(tmp_path: Path):
    budget = Budget(tmp_path/'budget.db', 'run', Limits(2, 60, 1))
    ledger = Ledger(tmp_path/'ledger.db', 'run', 'tdd')
    args = dict(model='real-model', token='t'*40, upstream_key='dummy', readable=frozenset(('app.py',)), editable=frozenset(('app.py',)))
    with pytest.raises(ValueError, match='authorization'):
        build_gateway(budget, ledger, **args, authorized=False)
    gateway = build_gateway(budget, ledger, **args, authorized=True)
    assert gateway.allowed == frozenset(('developer',))
    assert gateway.routes.developer == ('real-model',)


def test_real_provider_rejects_legacy_function_call():
    policy = EditBoundary(frozenset(('app.py',)), frozenset(('app.py',)))
    raw = json.dumps({'choices': [{'index': 0, 'message': {'function_call': {'name': 'write', 'arguments': '{}'}}, 'finish_reason': 'function_call'}]}).encode()
    request = body() | {'stream': False}
    with pytest.raises(ValueError, match='legacy-call'):
        policy.wrap(lambda *a: (Response(raw), lambda: None))(request, 'dummy', 5)

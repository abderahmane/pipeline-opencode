"""Synthetic role admission and read-only boundary (no external calls)."""
import io
import json
from unittest.mock import Mock

import pytest

from opencode_pipeline.v2_budget import Budget, Limits
from opencode_pipeline.v2_direct_sessions import agent_snapshot, direct_reconcile
from opencode_pipeline.v2_external_gateway import Route
from opencode_pipeline.v2_external_roles import (
    readonly_gateway,
    role_config,
    role_spec,
)
from opencode_pipeline.v2_ledger import Ledger, digest
from opencode_pipeline.v2_real_provider import BufferedResponse
from scripts.v2_external_live import readonly_fixture_transport
from scripts.v2_r10_gateway import completion


@pytest.mark.parametrize('role,agent', [('auditor', 'code-reviewer'), ('orchestrator', 'planner')])
def test_role_config(role, agent):
    cfg = json.loads(role_config(role))
    assert cfg['default_agent'] == agent
    assert cfg['model'] == cfg['small_model'] == 'pipeline-budget/' + role
    assert set(cfg['providers']['pipeline-budget']['models']) == {role}
    for rules in (cfg['permissions'], cfg['agents'][agent]['permissions']):
        for tool in ('edit', 'write', 'shell', 'subagent'):
            assert [r for r in rules if r['action'] == tool][-1]['effect'] == 'deny'


@pytest.mark.parametrize('role', ['auto', 'developer', 'other', 'security-reviewer'])
def test_unknown_readonly_role(role):
    with pytest.raises(ValueError, match='external-role'):
        role_spec(role)


@pytest.mark.parametrize('role', ['auditor', 'orchestrator'])
def test_gateway_exact_alias_and_readonly(role, tmp_path):
    budget = Budget(tmp_path / 'budget.db', 'run', Limits(6, 240, 1))
    ledger = Ledger(tmp_path / 'ledger.db', 'run', 'code-review')
    send = Mock(return_value=(BufferedResponse(completion('model', False, 'OK')), lambda: None))
    app = readonly_gateway(role, budget, ledger, model='model', token='x' * 32,
                           key='private-upstream', transport=send)
    assert app.allowed == {role}
    assert app.title_alias == role
    body = {'model': 'model', 'messages': [], 'tools': [
        {'type': 'function', 'function': {'name': name}} for name in ('read', 'edit', 'shell')]}
    app.post(body, 'private-upstream', 10)
    assert [t['function']['name'] for t in send.call_args.args[0]['tools']] == ['read']
    for name, path in [('edit', '/work/canary.txt'), ('read', '/work/secret.txt')]:
        call = {'id': 'call1', 'type': 'function', 'function': {'name': name,
                'arguments': json.dumps({'path': path, **({'oldString': 'a', 'newString': 'b'} if name == 'edit' else {})})}}
        send.return_value = (BufferedResponse(completion('model', False, '', call)), lambda: None)
        with pytest.raises(ValueError):
            app.post(body, 'private-upstream', 10)


@pytest.mark.parametrize('role', ['auditor', 'orchestrator'])
@pytest.mark.parametrize('bad', ['', 'edit', 'no-read', 'wrong-text', 'wrong-alias', 'wrong-path', 'unpaired'])
def test_readonly_reconciliation(role, bad):
    spec = role_spec(role)
    model = {'id': role, 'providerID': 'pipeline-budget'}
    session = {'id': 's', 'agent': spec.agent, 'outcome': 'succeeded', 'model': model, 'title': 'fixture'}
    args = {'path': '/work/other.txt' if bad == 'wrong-path' else '/work/canary.txt'}
    tool = 'edit' if bad == 'edit' else 'read'
    text = 'wrong' if bad == 'wrong-text' else spec.expected
    calls = [] if bad == 'no-read' else [{'type': 'tool', 'id': 'c', 'name': tool, 'state': {'input': args}}]
    messages = [{'type': 'idle', 'outcome': 'succeeded'}, {'type': 'assistant', 'agent': spec.agent,
                'model': model, 'content': calls + [{'type': 'text', 'text': text}]}]
    rows = [{'id': 'r', 'event': 'request', 'alias': 'developer' if bad == 'wrong-alias' else role},
            {'id': 'r', 'event': 'result', 'status': 'ok', 'text_sha256': digest(text), 'tools': [
                {'id': c['id'], 'name': c['name'], 'arguments_sha256': digest(args)} for c in calls]}]
    if bad == 'unpaired':
        rows.append({'id': 'extra', 'event': 'request', 'alias': role})
    kwargs = dict(agent=spec.agent, model=role, real_prompt=spec.prompt, read_only_text=spec.expected)
    if bad:
        with pytest.raises(ValueError):
            direct_reconcile([session], messages, {'data': {}}, {'ledger': rows}, **kwargs)
    else:
        assert direct_reconcile([session], messages, {'data': {}}, {'ledger': rows}, **kwargs)['status'] == 'PASS'


@pytest.mark.parametrize('role', ['auditor', 'orchestrator'])
def test_role_budget_and_cross_alias_refusal(role, tmp_path):
    budget = Budget(tmp_path / 'budget.db', 'run', Limits(6, 240, 1))
    ledger = Ledger(tmp_path / 'ledger.db', 'run', 'code-review')
    send = Mock(return_value=(BufferedResponse(completion('model', False, 'OK')), lambda: None))
    token = 'x' * 32
    app = readonly_gateway(role, budget, ledger, model='model', token=token,
                           key='private-upstream', transport=send)

    def request(alias):
        raw = json.dumps({'model': alias, 'messages': [{'role': 'user', 'content': 'public'}]}).encode()
        start = Mock()
        env = {'HTTP_AUTHORIZATION': 'Bearer ' + token, 'PATH_INFO': '/v1/chat/completions',
               'REQUEST_METHOD': 'POST', 'CONTENT_LENGTH': str(len(raw)), 'wsgi.input': io.BytesIO(raw)}
        list(app(env, start))
        return start.call_args.args[0]

    assert request('developer').startswith('400')
    send.assert_not_called()
    for _ in range(6):
        assert request(role).startswith('200')
    assert request(role).startswith('429')
    assert send.call_count == 6
    assert budget.summary()['by_role'][role] == 6
    assert all(row['alias'] == role for row in ledger.rows() if row['event'] == 'request')


@pytest.mark.parametrize('role', ['auditor', 'orchestrator'])
def test_role_fixture_read_replay(role):
    route = Route('freellmapi', 'fixture', 'model', 'model', 3001)
    send = readonly_fixture_transport(route, role)
    body = {'tools': [{'function': {'name': 'read'}}], 'messages': []}
    first = json.loads(send(route, 'synthetic-fixture-only', body).raw)
    call = first['choices'][0]['message']['tool_calls'][0]
    assert json.loads(call['function']['arguments']) == {'path': '/work/canary.txt'}
    with pytest.raises(ValueError, match='read-not-replayed'):
        send(route, 'synthetic-fixture-only', body)
    body['messages'] = [{'role': 'tool', 'tool_call_id': call['id'], 'content': 'green'}]
    final = json.loads(send(route, 'synthetic-fixture-only', body).raw)
    assert final['choices'][0]['message']['content'] == role_spec(role).expected


@pytest.mark.parametrize('role', ['auditor', 'orchestrator'])
def test_role_rejects_arbitrary_prompt_before_docker(role):
    volume = Mock()
    spec = role_spec(role)
    with pytest.raises(ValueError, match='agent-profile-not-allowed'):
        agent_snapshot(volume, 'image', 'network', role_config(role), 'private issue', 'token', 10, (),
                       agent=spec.agent, model='pipeline-budget/' + role, role='auditor', external_readonly=True)
    volume.create.assert_not_called()

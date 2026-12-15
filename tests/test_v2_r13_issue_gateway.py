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


@pytest.mark.parametrize('child', ['developer', 'auditor'])
@pytest.mark.parametrize('scenario', ['success', 'child-first', 'repeat', 'premature-seal'])
def test_native_delegation_routes_and_seals(tmp_path, child, scenario):
    from opencode_pipeline.native_v2 import AUDITOR, DEVELOPER
    from opencode_pipeline.v2_r13_issue_gateway import delegation_gateway_candidate

    agent = DEVELOPER if child == 'developer' else AUDITOR
    prompt = 'Review the approved public fixture.'
    delegation = {'id': 'delegation1', 'type': 'function', 'function': {'name': 'subagent',
                  'arguments': json.dumps({'agent': agent, 'description': 'Qualification', 'prompt': prompt})}}
    calls = [delegation, call('edit' if child == 'developer' else 'read', '/work/src/app.py', 2), None]
    sent = []
    quota = ProbeQuota(tmp_path / 'quota')
    clock = Clock()
    budget = Budget(tmp_path / 'budget.db', RUN, Limits(8, 600, 1))
    ledger = Ledger(tmp_path / 'ledger.db', RUN, 'tdd' if child == 'developer' else 'code-review')

    def send(route, key, body):
        if body is None:
            return Reply(200, {}, json.dumps({'data': [{'id': 'group', 'owned_by': 'freellmapi',
                'available': True, 'execution_status': 'ready'}]}).encode())
        result = calls[len(sent)]
        sent.append((route, body))
        return Reply(200, {'x-routed-via': route.identity, 'x-fallback-attempts': '0'},
                     completion(route.model, False, 'done', result))

    controller = delegation_gateway_candidate(child=child, prompt=prompt, quota=quota,
        pacer=GroqPacer(quota.path, clock=clock, sleep=clock.sleep), budget=budget, ledger=ledger,
        token=TOKEN, key=KEY, readable=READABLE, editable=EDITABLE if child == 'developer' else frozenset(),
        confirmed=True, send=send)

    # Actual WSGI invocation; parent may only delegate, child may only read/edit.
    def request(role, tools, messages=None):
        raw = json.dumps({'model': role, 'messages': messages or [{'role': 'user', 'content': prompt}],
                          'tools': tools, 'stream': False}).encode()
        start = Mock()
        result = b''.join(controller.app({'HTTP_AUTHORIZATION': 'Bearer ' + TOKEN,
            'PATH_INFO': '/v1/chat/completions', 'REQUEST_METHOD': 'POST',
            'CONTENT_LENGTH': str(len(raw)), 'wsgi.input': io.BytesIO(raw)}, start))
        return start.call_args.args[0], result

    sub = {'type': 'function', 'function': {'name': 'subagent', 'parameters': {'type': 'object',
           'properties': {k: {'type': 'string'} for k in ('agent', 'description', 'prompt')},
           'required': ['agent', 'description', 'prompt']}}}
    if scenario == 'child-first':
        assert not request(child, [tool('read')])[0].startswith('200')
        assert not sent
        with pytest.raises(ValueError, match='accounting'):
            controller.seal()
        return
    assert request('orchestrator', [tool('read'), sub])[0].startswith('200')
    if scenario == 'premature-seal':
        with pytest.raises(ValueError, match='accounting'):
            controller.seal()
        assert budget.summary()['cancelled'] is True
        return
    assert request(child, [tool('read'), tool('edit'), sub])[0].startswith('200')
    if scenario == 'repeat':
        calls[2] = delegation
    status, _ = request('orchestrator', [sub], [{'role': 'assistant', 'tool_calls': [delegation]},
        {'role': 'tool', 'tool_call_id': 'delegation1', 'content': 'done'}])
    if scenario == 'repeat':
        assert not status.startswith('200')
        with pytest.raises(ValueError, match='accounting'):
            controller.seal()
        return
    assert status.startswith('200')
    assert [r.model for r, _ in sent] == [route_for('orchestrator').model, route_for(child).model,
                                         route_for('orchestrator').model]
    assert [t['function']['name'] for t in sent[0][1]['tools']] == ['subagent']
    assert [t['function']['name'] for t in sent[1][1]['tools']] == (['read', 'edit'] if child == 'developer' else ['read'])
    assert sent[2][1]['tools'] == []
    report = controller.seal()
    assert report['calls'] == 3 and report['roles']['orchestrator']['attempts'] == 2
    assert report['roles'][child]['attempts'] == 1 and report['production_ready'] is False
    assert report['native_delegation_qualified'] is False
    assert budget.summary()['cancelled'] is True


@pytest.mark.parametrize('change', ['wrong-child', 'wrong-prompt', 'two-calls', 'parent-read'])
def test_delegation_boundary_refuses_unapproved_output(change):
    from opencode_pipeline.native_v2 import AUDITOR, DEVELOPER
    from opencode_pipeline.v2_r13_issue_gateway import DelegationBoundary
    from opencode_pipeline.v2_real_provider import BufferedResponse

    boundary = DelegationBoundary(READABLE, 'developer', 'Approved prompt', lambda: False)
    args = {'agent': AUDITOR if change == 'wrong-child' else DEVELOPER,
            'description': 'Qualification', 'prompt': 'Other prompt' if change == 'wrong-prompt' else 'Approved prompt'}
    first = {'id': 'one', 'type': 'function', 'function': {'name': 'subagent', 'arguments': json.dumps(args)}}
    if change == 'parent-read':
        first = call('read', '/work/src/app.py')
    row = json.loads(completion('model', False, '', first))
    if change == 'two-calls':
        row['choices'][0]['message']['tool_calls'].append({**first, 'id': 'two'})
    send = Mock(return_value=(BufferedResponse(json.dumps(row).encode()), lambda: None))
    guarded = boundary.wrap(send)
    with pytest.raises(ValueError):
        guarded({'model': 'model', 'messages': [], 'tools': [tool('subagent'), tool('read')]}, KEY, 20)
    assert [t['function']['name'] for t in send.call_args.args[0]['tools']] == ['subagent']


@pytest.mark.parametrize('child,fault', [(child, fault) for child in ('developer', 'auditor')
    for fault in ('none', 'other-file', 'mode', 'missing-file', 'wrong-prompt', 'wrong-text', 'active',
                  'wrong-parent', 'new-file', 'wrong-content', 'extra-dir', 'missing-required-read',
                  'unexpected-verdict', 'private-volume', 'private-volume-wrong-mode')]
    + [('developer', fault) for fault in ('refactor-noop', 'refactor-noop-no-optin', 'refactor-noop-wrong-verdict')])
def test_delegated_export_evidence(tmp_path, child, fault):
    import tarfile

    from opencode_pipeline.native_v2 import AUDITOR, DEVELOPER
    from opencode_pipeline.v2_r13_issue_gateway import delegation_gateway_candidate

    prompt = 'Review approved project.'
    root_prompt = 'Delegate approved task.'
    args = {'agent': DEVELOPER if child == 'developer' else AUDITOR,
            'description': 'Qualification', 'prompt': prompt}
    delegation = {'id': 'delegation1', 'type': 'function', 'function': {
        'name': 'subagent', 'arguments': json.dumps(args)}}
    noop = fault.startswith('refactor-noop')
    child_text = 'REFACTOR: NO_CHANGE' if noop and fault != 'refactor-noop-wrong-verdict' else 'child done'
    leaf = call('edit' if child == 'developer' and not noop else 'read', '/work/src/app.py', 2)
    outputs = [(delegation, ''), (leaf, ''), (None, child_text), (None, 'parent done')]
    quota = ProbeQuota(tmp_path / 'quota')
    clock = Clock()
    budget = Budget(tmp_path / 'budget.db', RUN, Limits(8, 600, 1))
    ledger = Ledger(tmp_path / 'ledger.db', RUN, 'tdd' if child == 'developer' else 'code-review')

    def send(route, key, body):
        if body is None:
            return Reply(200, {}, json.dumps({'data': [{'id': 'group', 'owned_by': 'freellmapi',
                'available': True, 'execution_status': 'ready'}]}).encode())
        called, text = outputs.pop(0)
        return Reply(200, {'x-routed-via': route.identity, 'x-fallback-attempts': '0'},
                     completion(route.model, False, text, called))

    candidate = delegation_gateway_candidate(child=child, prompt=prompt, quota=quota,
        pacer=GroqPacer(quota.path, clock=clock, sleep=clock.sleep), budget=budget, ledger=ledger,
        token=TOKEN, key=KEY, readable=READABLE, editable=EDITABLE if child == 'developer' else frozenset(),
        confirmed=True, send=send)
    sub = {'type': 'function', 'function': {'name': 'subagent', 'parameters': {'type': 'object',
           'properties': {k: {'type': 'string'} for k in ('agent', 'description', 'prompt')}}}}

    def request(role, tools, text):
        raw = json.dumps({'model': role, 'messages': [{'role': 'user', 'content': text}],
                          'tools': tools, 'stream': False}).encode()
        start = Mock()
        result = b''.join(candidate.app({'HTTP_AUTHORIZATION': 'Bearer ' + TOKEN,
            'PATH_INFO': '/v1/chat/completions', 'REQUEST_METHOD': 'POST',
            'CONTENT_LENGTH': str(len(raw)), 'wsgi.input': io.BytesIO(raw)}, start))
        assert start.call_args.args[0].startswith('200')
        return json.loads(result)['choices'][0]['message']

    p1 = request('orchestrator', [sub], root_prompt)
    c1 = request(child, [tool('read'), tool('edit')], prompt)
    c2 = request(child, [tool('read')], prompt)
    p2 = request('orchestrator', [sub], root_prompt)

    def model(alias):
        return {'providerID': 'pipeline-budget', 'id': alias}

    def assistant(message, alias, identifier):
        parts = [{'type': 'text', 'text': message['content']}] if message.get('content') else []
        for called in message.get('tool_calls', []):
            parts.append({'type': 'tool', 'id': called['id'], 'name': called['function']['name'],
                'state': {'input': json.loads(called['function']['arguments']), 'metadata': {'sessionID': 'child'}}})
        return {'id': identifier, 'type': 'assistant', 'agent': 'pipeline-' + alias,
                'model': model(alias), 'content': parts}

    root = {'id': 'root', 'agent': 'pipeline-orchestrator', 'model': model('orchestrator'),
            'outcome': 'succeeded', 'projectID': 'project', 'location': '/work'}
    sub_session = {**root, 'id': 'child', 'parentID': 'other' if fault == 'wrong-parent' else 'root',
                   'agent': 'pipeline-' + child, 'model': model(child)}
    messages = {'root': [{'id': 'r0', 'type': 'idle', 'outcome': 'succeeded'}, assistant(p2, 'orchestrator', 'r1'),
        {'id': 'r2', 'type': 'synthetic', 'metadata': {'source': 'subagent', 'state': 'completed', 'childID': 'child'},
         'text': child_text}, assistant(p1, 'orchestrator', 'r3'), {'id': 'r4', 'type': 'user', 'text': root_prompt}],
        'child': [{'id': 'c0', 'type': 'idle', 'outcome': 'succeeded'}, assistant(c2, child, 'c1'),
         assistant(c1, child, 'c2'), {'id': 'c3', 'type': 'user', 'text': 'wrong' if fault == 'wrong-prompt' else prompt}]}
    if fault == 'wrong-text':
        messages['child'][1]['content'][0]['text'] = 'wrong'

    def archive(files, mode=0o644, extra_dir=False, directory_mode=0o755):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as tar:
            if extra_dir:
                entry = tarfile.TarInfo('extra')
                entry.type = tarfile.DIRTYPE
                entry.mode = 0o755
                tar.addfile(entry)
            if fault.startswith('private-volume'):
                for name in ('src', 'tests'):
                    entry = tarfile.TarInfo(name)
                    entry.type = tarfile.DIRTYPE
                    entry.mode = directory_mode
                    tar.addfile(entry)
            for path, data in sorted(files.items()):
                entry = tarfile.TarInfo(path)
                entry.size = len(data)
                entry.mode = mode if path == 'src/app.py' else 0o644
                tar.addfile(entry, io.BytesIO(data))
        return stream.getvalue()

    before = dict.fromkeys(READABLE, b'a')
    after = dict(before)
    if child == 'developer' and not noop:
        after['src/app.py'] = b'b'
    if fault == 'other-file':
        after['tests/test_app.py'] = b'not witnessed'
    if fault == 'missing-file':
        del after['README.md']
    if fault == 'new-file':
        after['new.py'] = b'new'
    if fault == 'wrong-content':
        after['src/app.py'] = b'not witnessed'
    kwargs = dict(sessions=[root, sub_session], messages=messages,
                  active={'data': {'child': 'busy'}} if fault == 'active' else {'data': {}},
                  root_prompt=root_prompt, baseline=archive(before),
                  exported=archive(after, 0o755 if fault == 'mode' else 0o644, fault == 'extra-dir'))
    if fault == 'missing-required-read':
        kwargs['required_reads'] = frozenset({'README.md'})
    if fault == 'unexpected-verdict':
        kwargs['expected_child_text'] = 'REVIEW: ACCEPTED'
    if fault.startswith('private-volume'):
        kwargs['private_volume'] = True
        kwargs['exported'] = archive(after, directory_mode=0o700 if fault == 'private-volume' else 0o777)
    if noop:
        kwargs['refactor_noop'] = fault != 'refactor-noop-no-optin'
        kwargs['required_reads'] = frozenset({'src/app.py'})
    if fault not in ('none', 'private-volume', 'refactor-noop'):
        with pytest.raises(ValueError, match='issue-phase-'):
            candidate.verify_export(**kwargs)
    else:
        report = candidate.verify_export(**kwargs)
        assert report['status'] == 'CANDIDATE_EVIDENCE_PASS'
        assert report['changed'] == (['src/app.py'] if child == 'developer' and not noop else [])
        assert report['accounting']['calls'] == 4
        assert report['production_ready'] is False
    assert budget.summary()['cancelled'] is True

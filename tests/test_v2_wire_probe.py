import http.client
import json

import pytest

from scripts.v2_wire_probe import MARKER, TOKEN, completion, fixture, tool_shape


@pytest.mark.parametrize('stream', [False, True])
def test_completion(stream):
    body = completion('orchestrator', stream)
    assert MARKER.encode() in body
    if stream:
        assert body.endswith(b'data: [DONE]\n\n')
    else:
        assert json.loads(body)['choices'][0]['finish_reason'] == 'stop'


@pytest.mark.parametrize('path,auth,status', [('/v1/chat/completions', TOKEN, 200),
    ('/v1/chat/completions', 'wrong', 401), ('/v1/responses', TOKEN, 404)])
def test_local_http(path, auth, status):
    with fixture() as server:
        conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
        body = json.dumps({'model': 'orchestrator', 'messages': [{'role': 'user', 'content': 'secret-canary'}]})
        conn.request('POST', path, body, {'Authorization': 'Bearer ' + auth, 'Content-Type': 'application/json'})
        response = conn.getresponse()
        assert response.status == status
        response.read()
        conn.close()
        assert len(server.events) == (1 if status == 200 else 0)
        assert 'secret-canary' not in repr(server.events)


def test_tool_shape_no_values():
    tools = [{'function': {'name': 'subagent', 'description': 'private', 'parameters': {
        'properties': {'agent': {'default': 'secret'}}, 'required': ['agent']}}}]
    assert tool_shape(tools) == [{'name': 'subagent', 'fields': ['agent'], 'required': ['agent']}]


@pytest.mark.parametrize("devices,expected", [
    ({"lo": (0x9, 772)}, True),
    ({"lo": (0x9, 772), "tunl0": (0x80, 768), "ip6tnl0": (0x80, 769)}, True),
    ({"lo": (0x9, 772), "tunl0": (0x81, 768)}, False),
    ({"lo": (0x9, 772), "ip6tnl0": (0x81, 769)}, False),
    ({"lo": (0x9, 772), "eth0": (0, 1)}, False),
    ({"lo": (0x9, 772), "tunl0": (0, 1)}, False),
    ({"lo": (0x8, 772)}, False),
    ({"lo": (0x1, 772)}, False),
    ({"tunl0": (0, 768)}, False),
    ({}, False),
])
def test_loopback_only(tmp_path, devices, expected):
    from scripts.v2_wire_probe import loopback_only
    for name, (flags, kind) in devices.items():
        path = tmp_path / name
        path.mkdir()
        (path / "flags").write_text(hex(flags))
        (path / "type").write_text(str(kind))
    assert loopback_only(tmp_path) is expected


def test_loopback_only_missing_metadata(tmp_path):
    from scripts.v2_wire_probe import loopback_only
    (tmp_path / "lo").mkdir()
    assert not loopback_only(tmp_path)


def test_loopback_only_invalid_metadata(tmp_path):
    from scripts.v2_wire_probe import loopback_only
    path = tmp_path / "lo"
    path.mkdir()
    (path / "flags").write_text("invalid")
    (path / "type").write_text("772")
    assert not loopback_only(tmp_path)


@pytest.mark.parametrize('phase,model', [('tdd', 'developer'), ('code-review', 'auditor')])
@pytest.mark.parametrize('stream', [True, False])
def test_delegation_correlation(phase, model, stream):
    from scripts.v2_wire_probe import Delegation
    d = Delegation(phase)
    tools = [{'function': {'name': 'subagent'}}]
    raw = d.reply({'model': 'orchestrator', 'stream': stream, 'messages': [], 'tools': tools})
    assert b'tool_calls' in raw and d.call_id.encode() in raw
    assert d.child.encode() in raw and d.issued and not d.correlated
    child = d.reply({'model': model, 'stream': stream, 'messages': [{'role': 'user', 'content': d.prompt}]})
    assert d.child_marker.encode() in child
    wrong = {'role': 'tool', 'tool_call_id': 'wrong', 'content': d.child_marker}
    assert d.parent_marker.encode() not in d.reply({'model': 'orchestrator', 'messages': [wrong]})
    right = {**wrong, 'tool_call_id': d.call_id}
    assert d.parent_marker.encode() in d.reply({'model': 'orchestrator', 'messages': [right]})
    assert d.correlated and d.child_requests == 1 and not d.errors


def test_unexpected_child_and_uncorrelated_result():
    from scripts.v2_wire_probe import Delegation
    d = Delegation('tdd')
    d.reply({'model': 'auditor', 'messages': [{'role': 'user', 'content': d.prompt}]})
    assert d.errors == ['unexpected-child'] and not d.child_requests
    d.issued = True
    d.reply({'model': 'orchestrator', 'messages': [{'role': 'tool', 'tool_call_id': d.call_id,
                                                   'content': d.child_marker}]})
    assert not d.correlated and 'result-without-child' in d.errors


@pytest.mark.parametrize('variant,expected', [('exact', True), ('wrong-agent', False),
    ('wrong-prompt', False), ('wrong-id', False), ('wrong-role', False), ('no-marker', False)])
def test_replayed_delegation_id(variant, expected):
    from scripts.v2_wire_probe import Delegation
    d = Delegation('tdd')
    d.issued = True
    d.reply({'model': d.model, 'messages': [{'role': 'user', 'content': d.prompt}]})
    args = {'agent': d.child, 'description': 'Synthetic delegation', 'prompt': d.prompt}
    if variant == 'wrong-agent':
        args['agent'] = 'other'
    if variant == 'wrong-prompt':
        args['prompt'] = 'other'
    call = {'role': 'assistant', 'tool_calls': [{'id': 'rewritten', 'function': {
        'name': 'subagent', 'arguments': json.dumps(args)}}]}
    result = {'role': 'user' if variant == 'wrong-role' else 'tool',
              'tool_call_id': 'different' if variant == 'wrong-id' else 'rewritten',
              'content': 'no result' if variant == 'no-marker' else d.child_marker}
    reply = d.reply({'model': 'orchestrator', 'messages': [call, result]})
    assert d.correlated is expected
    assert (d.parent_marker.encode() in reply) is expected
    assert d.correlation_kind == ('replayed-exact-call' if expected else None)
    evidence = json.dumps(d.evidence())
    for secret in (d.child_marker, d.prompt, d.call_id, 'rewritten', 'different'):
        assert secret not in evidence


def test_replayed_call_must_precede_result():
    from scripts.v2_wire_probe import Delegation
    d = Delegation('tdd')
    d.issued = True
    d.child_requests = 1
    args = {'agent': d.child, 'description': 'Synthetic delegation', 'prompt': d.prompt}
    call = {'role': 'assistant', 'tool_calls': [{'id': 'new', 'function': {
        'name': 'subagent', 'arguments': json.dumps(args)}}]}
    result = {'role': 'tool', 'tool_call_id': 'new', 'content': d.child_marker}
    d.reply({'model': 'orchestrator', 'messages': [result, call]})
    assert not d.correlated


@pytest.mark.parametrize('variant,expected', [
    ('observed', True), ('no-prior', False), ('wrong-id', False),
    ('wrong-agent', False), ('changed-prefix', False), ('wrong-role', False),
    ('no-marker', False), ('duplicate-marker', False), ('no-child', False),
    ('two-children', False), ('early-marker', False), ('empty-ack', False),
])
def test_async_notification(variant, expected):
    from scripts.v2_wire_probe import Delegation
    d = Delegation('tdd')
    d.issued = True
    d.child_requests = 0 if variant == 'no-child' else 2 if variant == 'two-children' else 1
    args = {'agent': 'wrong' if variant == 'wrong-agent' else d.child,
            'description': 'Synthetic delegation', 'prompt': d.prompt}
    call = {'role': 'assistant', 'content': None, 'tool_calls': [{'id': d.call_id,
        'function': {'name': 'subagent', 'arguments': json.dumps(args)}}]}
    prior = [{'role': 'system', 'content': 'fixture'},
             {'role': 'user', 'content': d.child_marker if variant == 'early-marker' else 'fixture'},
             call, {'role': 'tool', 'tool_call_id': 'wrong' if variant == 'wrong-id' else d.call_id,
                    'content': '' if variant == 'empty-ack' else 'ack'}]
    if variant != 'no-prior':
        d.reply({'model': 'orchestrator', 'messages': prior})
    if variant == 'changed-prefix':
        prior[0] = {'role': 'system', 'content': 'changed'}
    marker = 'none' if variant == 'no-marker' else d.child_marker
    if variant == 'duplicate-marker':
        marker += marker
    messages = prior + [{'role': 'assistant', 'content': 'waiting'},
                        {'role': 'assistant' if variant == 'wrong-role' else 'user', 'content': marker}]
    reply = d.reply({'model': 'orchestrator', 'messages': messages})
    assert d.async_correlated is expected
    assert not d.correlated
    assert (d.parent_marker.encode() in reply) is expected
    assert d.correlation_kind == ('async-user-notification' if expected else None)
    assert d.child_marker not in json.dumps(d.evidence())


def test_session_observation_redacted_and_not_qualified(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from scripts.v2_wire_probe import Delegation, session_observation
    d = Delegation('tdd')
    routes = {r: {'get': {}} for r in ('/api/session', '/api/session/{sessionID}',
                                       '/api/session/{sessionID}/message')}
    fixtures = {
        '/openapi.json': {'paths': routes},
        '/api/session': {'data': [{'id': 'ses_root'}, {'id': 'ses_child'}]},
        '/api/session/ses_root': {'id': 'ses_root', 'agent': 'pipeline-orchestrator'},
        '/api/session/ses_child': {'id': 'ses_child', 'parentID': 'ses_root', 'agent': 'pipeline-developer'},
        '/api/session/ses_root/message': [{'content': d.parent_marker}],
        '/api/session/ses_child/message': [{'content': d.child_marker}, {'content': d.prompt}],
    }
    def run(args, **kwargs):
        assert args[:4] == ['opencode', 'api', '--standalone', 'GET']
        kwargs['stdout'].write(json.dumps(fixtures[args[-1]]).encode())
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('scripts.v2_wire_probe.subprocess.run', run)
    result = session_observation(b'{"sessionID":"ses_root"}\n', d, tmp_path, {})
    assert result['audit_qualified'] is False
    assert not result['errors']
    assert len(result['sessions']) == 2
    child = result['sessions'][1]
    assert child['identity']['parent_fields'] == {'parentID': 'session-1'}
    assert child['/message']['markers']['child_result']
    raw = json.dumps(result)
    for value in (d.child_marker, d.prompt, d.parent_marker, 'ses_root', 'ses_child'):
        assert value not in raw


def test_session_observation_missing_api(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from scripts.v2_wire_probe import Delegation, session_observation
    def run(args, **kwargs):
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr('scripts.v2_wire_probe.subprocess.run', run)
    result = session_observation(b'', Delegation('tdd'), tmp_path, {})
    assert result['audit_qualified'] is False
    assert result['errors'] and not result['sessions']


@pytest.mark.parametrize('variant', ['ok', 'extra', 'wrong-parent', 'wrong-model', 'wrong-provider',
                                    'missing-detail', 'detail-mismatch', 'project', 'location', 'duplicate'])
def test_session_linkage(variant):
    import copy

    from scripts.v2_wire_probe import Delegation, session_linkage
    d = Delegation('tdd')
    rows = [{'id': 'root', 'agent': 'pipeline-orchestrator',
             'model': {'id': 'orchestrator', 'providerID': 'pipeline-budget'},
             'projectID': 'project', 'location': {'directory': '/fixture'}},
            {'id': 'child', 'parentID': 'root', 'agent': d.child,
             'model': {'id': d.model, 'providerID': 'pipeline-budget'},
             'projectID': 'project', 'location': {'directory': '/fixture'}}]
    if variant == 'extra':
        rows.append(copy.deepcopy(rows[0]))
    if variant == 'wrong-parent':
        rows[1]['parentID'] = 'other'
    if variant == 'wrong-model':
        rows[1]['model']['id'] = 'auditor'
    if variant == 'wrong-provider':
        rows[1]['model']['providerID'] = 'other'
    if variant == 'project':
        rows[1]['projectID'] = 'other'
    if variant == 'location':
        rows[1]['location']['directory'] = '/other'
    if variant == 'duplicate':
        rows[1]['id'] = 'root'
    details = {r['id']: copy.deepcopy(r) for r in rows}
    if variant == 'missing-detail':
        details.pop('child')
    if variant == 'detail-mismatch':
        details['child']['agent'] = 'other'
    assert session_linkage({'data': rows}, details, d)['ok'] is (variant == 'ok')


def test_message_trace_redacted_and_typed():
    from scripts.v2_wire_probe import Delegation, message_trace
    d = Delegation('tdd')
    value = {'data': [{'type': 'assistant', 'agent': d.child,
                       'model': {'id': d.model, 'providerID': 'pipeline-budget'},
                       'content': [{'type': 'text', 'text': d.child_marker},
                                   {'type': 'tool-result', 'output': 'prefix ' + d.call_id,
                                    'sessionID': 'secret-child-id', 'private-key': 'private-value'}]}]}
    trace = message_trace(value, d, {'secret-child-id': 'session-2'})
    assert trace['shape_ok']
    msg = trace['messages'][0]
    assert msg['type'] == 'assistant' and msg['provider_matches']
    assert {'path': '.content[0].text', 'signal': 'child_result', 'exact': True, 'count': 1} in msg['hits']
    assert {'path': '.content[1].sessionID', 'signal': 'ref_session-2', 'exact': True, 'count': 1} in msg['hits']
    for secret in (d.child_marker, d.call_id, 'secret-child-id', 'private-key', 'private-value'):
        assert secret not in json.dumps(trace)


@pytest.mark.parametrize('bad', [None, [], {'data': [None]}, {'data': [{}] * 101}])
def test_message_trace_rejects_bad_shape(bad):
    from scripts.v2_wire_probe import Delegation, message_trace
    assert message_trace(bad, Delegation('tdd'), {})['shape_ok'] is False


@pytest.mark.parametrize('phase', ['tdd', 'code-review'])
@pytest.mark.parametrize('variant', ['ok', 'wrong-call', 'wrong-tool', 'wrong-child', 'wrong-prompt',
                                    'wrong-notification', 'wrong-notification-type', 'duplicate-notification',
                                    'wrong-child-author', 'wrong-child-provider', 'wrong-child-result',
                                    'wrong-parent-result', 'wrong-order', 'missing-idle', 'extra-tool', 'missing-page'])
def test_typed_session_chain(phase, variant):
    import copy

    from scripts.v2_wire_probe import Delegation, session_message_chain
    d = Delegation(phase)
    def model(mid):
        return {'id': mid, 'providerID': 'pipeline-budget'}
    root = {'id': 'root-fixture', 'agent': 'pipeline-orchestrator', 'model': model('orchestrator'),
            'projectID': 'p', 'location': {'directory': '/fixture'}}
    child = {**root, 'id': 'child-fixture', 'parentID': root['id'], 'agent': d.child, 'model': model(d.model)}
    def assistant(agent, mid, part):
        return {'type': 'assistant', 'agent': agent, 'model': model(mid), 'content': [part]}
    idle = {'type': 'idle', 'outcome': 'succeeded'}
    call = {'type': 'tool', 'id': d.call_id, 'name': 'subagent', 'state': {
        'input': {'agent': d.child, 'prompt': d.prompt, 'description': 'Synthetic delegation'},
        'metadata': {'sessionID': child['id']}}}
    note = {'type': 'synthetic', 'metadata': {'childID': child['id']}, 'text': child['id'] + ': ' + d.child_marker}
    par = [idle, assistant(root['agent'], 'orchestrator', {'type': 'text', 'text': d.parent_marker}),
           note, assistant(root['agent'], 'orchestrator', {'type': 'text', 'text': 'waiting'}),
           assistant(root['agent'], 'orchestrator', call), {'type': 'user', 'text': 'fixture'}]
    sub = [copy.deepcopy(idle), assistant(d.child, d.model, {'type': 'text', 'text': d.child_marker}),
           {'type': 'user', 'text': 'prefix ' + d.prompt}]
    pages = {root['id']: {'data': par}, child['id']: {'data': sub}}
    if variant == 'wrong-call':
        call['id'] = 'other'
    if variant == 'wrong-tool':
        call['name'] = 'read'
    if variant == 'wrong-child':
        call['state']['metadata']['sessionID'] = 'other'
    if variant == 'wrong-prompt':
        call['state']['input']['prompt'] = 'other'
    if variant == 'wrong-notification':
        note['metadata']['childID'] = 'other'
    if variant == 'wrong-notification-type':
        note['type'] = 'user'
    if variant == 'duplicate-notification':
        par.append(copy.deepcopy(note))
    if variant == 'wrong-child-author':
        sub[1]['agent'] = 'other'
    if variant == 'wrong-child-provider':
        sub[1]['model']['providerID'] = 'other'
    if variant == 'wrong-child-result':
        sub[1]['content'][0]['text'] = 'prefix ' + d.child_marker
    if variant == 'wrong-parent-result':
        par[1]['content'][0]['text'] = 'other'
    if variant == 'wrong-order':
        par[2], par[4] = par[4], par[2]
    if variant == 'missing-idle':
        sub.pop(0)
    if variant == 'extra-tool':
        par.append(copy.deepcopy(par[4]))
    if variant == 'missing-page':
        pages.pop(child['id'])
    listing = {'data': [root, child]}
    details = {r['id']: copy.deepcopy(r) for r in listing['data']}
    result = session_message_chain(listing, details, pages, d)
    assert result['ok'] is (variant == 'ok')
    for marker in (d.child_marker, d.parent_marker, d.prompt, d.call_id, child['id']):
        assert marker not in json.dumps(result)

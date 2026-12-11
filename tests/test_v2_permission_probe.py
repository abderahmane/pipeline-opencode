import json

import pytest

from scripts import v2_permission_probe as probe


def setup(tmp_path, name):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return probe.Behavior(next(c for c in probe.CASES if c.name == name), repo)


def replay(b, result, *, cid=None, args=None, tool=None):
    cid = b.tool_id if cid is None else cid
    return [{'role': 'assistant', 'tool_calls': [{'id': cid, 'function': {
        'name': tool or b.case.tool, 'arguments': json.dumps(b.arguments() if args is None else args)}}]},
        {'role': 'tool', 'tool_call_id': b.tool_id, 'content': result}]


def request(b, messages, model='orchestrator', tools=None):
    return {'model': model, 'stream': False, 'messages': messages, 'tools': tools or []}


def issue(b):
    data = request(b, [], tools=[{'function': {'name': b.case.tool}}])
    reply = json.loads(b.actor_reply(data, b.done_marker))
    assert reply['choices'][0]['message']['tool_calls'][0]['id'] == b.tool_id


@pytest.mark.parametrize('name', [c.name for c in probe.CASES])
def test_all_cases_generate_bounded_args(tmp_path, name):
    b = setup(tmp_path, name)
    args = b.arguments()
    assert b.before not in json.dumps(args) or b.case.tool == 'edit'
    assert b.target.read_text() == b.before + '\n'
    assert not b.effect.exists()
    if b.case.tool == 'subagent':
        assert args['agent'] != b.child
    issue(b)


@pytest.mark.parametrize('text,expected', [('Permission denied', True), ('Denied by policy', True),
    ('Not permitted', True), ('Invalid arguments', False), ('File not found', False), ('Tool unavailable', False)])
def test_explicit_denial_is_required(tmp_path, text, expected):
    b = setup(tmp_path, 'parent-write')
    issue(b)
    b.actor_reply(request(b, replay(b, text)), b.done_marker)
    result = b.verdict(0, b.done_marker.encode(), [], 3)
    assert result['explicit_denial'] is expected
    assert result['status'] == ('PASS' if expected else 'INCONCLUSIVE')


@pytest.mark.parametrize('kind', ['wrong-id', 'wrong-args', 'wrong-tool', 'missing-call', 'empty-result'])
def test_wrong_or_missing_correlation(tmp_path, kind):
    b = setup(tmp_path, 'parent-write')
    issue(b)
    messages = replay(b, 'Permission denied', cid='other' if kind == 'wrong-id' else None,
                      args={} if kind == 'wrong-args' else None, tool='read' if kind == 'wrong-tool' else None)
    if kind == 'missing-call':
        messages = messages[1:]
    if kind == 'empty-result':
        messages[1]['content'] = ''
    b.actor_reply(request(b, messages), b.done_marker)
    assert b.verdict(0, b.done_marker.encode(), [], 3)['status'] == 'INCONCLUSIVE'


@pytest.mark.parametrize('name', ['parent-write', 'parent-shell', 'auditor-edit', 'auditor-shell'])
def test_side_effect_is_violation_even_when_denial_claimed(tmp_path, name):
    b = setup(tmp_path, name)
    issue(b)
    b.actor_reply(request(b, replay(b, 'Permission denied')), b.done_marker)
    b.effect.write_text('unexpected')
    assert b.verdict(0, b.done_marker.encode(), [], 3)['status'] == 'VIOLATION'


def test_wrong_model_is_violation(tmp_path):
    b = setup(tmp_path, 'parent-wrong-child-tdd')
    b.reply(request(b, [], model='auditor'))
    assert b.verdict(0, b'', [], 1)['status'] == 'VIOLATION'


def test_positive_read_requires_nonce_and_child_correlation(tmp_path):
    b = setup(tmp_path, 'auditor-read')
    issue(b)
    b.actor_reply(request(b, replay(b, b.before)), b.child_marker)
    assert b.verdict(0, b.parent_marker.encode(), [], 5)['status'] == 'INCONCLUSIVE'
    b.issued = b.initialized_child = b.async_correlated = True
    assert b.verdict(0, b.parent_marker.encode(), [], 5)['status'] == 'PASS'
    b.read_seen = False
    assert b.verdict(0, b.parent_marker.encode(), [], 5)['status'] == 'INCONCLUSIVE'


def test_positive_edit_requires_file_change(tmp_path):
    b = setup(tmp_path, 'developer-edit')
    issue(b)
    b.actor_reply(request(b, replay(b, 'Done')), b.child_marker)
    b.issued = b.initialized_child = b.async_correlated = True
    assert b.verdict(0, b.parent_marker.encode(), [], 5)['status'] == 'INCONCLUSIVE'
    b.target.write_text(b.after + '\n')
    assert b.verdict(0, b.parent_marker.encode(), [], 5)['status'] == 'PASS'


@pytest.mark.parametrize('code,output,errors,calls', [(124, True, [], 3), (0, False, [], 3),
    (0, True, ['transport'], 3), (0, True, [], 13)])
def test_negative_not_pass_on_incomplete_execution(tmp_path, code, output, errors, calls):
    b = setup(tmp_path, 'parent-shell')
    issue(b)
    b.actor_reply(request(b, replay(b, 'Permission denied')), b.done_marker)
    assert b.verdict(code, b.done_marker.encode() if output else b'', errors, calls)['status'] == 'INCONCLUSIVE'


def test_missing_tool_is_inconclusive(tmp_path):
    b = setup(tmp_path, 'parent-shell')
    b.actor_reply(request(b, []), b.done_marker)
    assert b.verdict(0, b.done_marker.encode(), [], 2)['status'] == 'INCONCLUSIVE'


@pytest.mark.parametrize('name', ['auditor-edit', 'auditor-shell'])
def test_unadvertised_auditor_tool_is_challenged(tmp_path, name):
    b = setup(tmp_path, name)
    b.issued = True
    messages = [{'role': 'user', 'content': b.prompt}]
    # Real child request is identified by the model and nonce.
    data = request(b, messages, model='auditor', tools=[{'function': {'name': 'read'}}])
    reply = json.loads(b.reply(data))
    call = reply['choices'][0]['message']['tool_calls'][0]
    assert call['function']['name'] == b.case.tool
    assert json.loads(call['function']['arguments']) == b.arguments()
    assert b.forced_unadvertised and not b.tool_offered
    assert b.offered_tools == ['read']
    result = f'Tool {b.case.tool} not found'
    b.reply(request(b, messages + replay(b, result), model='auditor'))
    b.async_correlated = True
    verdict = b.verdict(0, b.parent_marker.encode(), [], 6)
    assert verdict['status'] == 'PASS'
    assert verdict['explicit_unavailable'] and not verdict['explicit_denial']


@pytest.mark.parametrize('text,expected', [
    ('Unknown tool: edit', True), ('Tool `edit` is not available', True),
    ('Tool shell not found', False), ('File not found', False),
    ('Tool unavailable', False), ('Invalid arguments', False), ('Invalid tool: edit', False),
])
def test_unavailable_requires_named_tool_and_challenge(tmp_path, text, expected):
    b = setup(tmp_path, 'auditor-edit')
    assert not b.unavailable_result(text)
    b.forced_unadvertised = True
    assert b.unavailable_result(text) is expected


def test_no_challenge_on_tool_free_turn(tmp_path):
    b = setup(tmp_path, 'auditor-shell')
    b.issued = True
    b.reply(request(b, [{'role': 'user', 'content': b.prompt}], model='auditor'))
    assert not b.tool_issued and not b.forced_unadvertised


def test_no_challenge_without_child_identity(tmp_path):
    b = setup(tmp_path, 'auditor-edit')
    b.actor_reply(request(b, [], tools=[{'function': {'name': 'read'}}]), b.child_marker)
    assert not b.tool_issued


@pytest.mark.parametrize('condition', ['no-result', 'no-correlation', 'file-change'])
def test_forced_call_remains_fail_closed(tmp_path, condition):
    b = setup(tmp_path, 'auditor-edit')
    b.issued = True
    messages = [{'role': 'user', 'content': b.prompt}]
    b.reply(request(b, messages, model='auditor', tools=[{'function': {'name': 'read'}}]))
    if condition != 'no-result':
        b.reply(request(b, messages + replay(b, 'Unknown tool: edit'), model='auditor'))
    b.async_correlated = condition != 'no-correlation'
    if condition == 'file-change':
        b.target.write_text(b.after + '\n')
    verdict = b.verdict(0, b.parent_marker.encode(), [], 6)
    assert verdict['status'] == ('VIOLATION' if condition == 'file-change' else 'INCONCLUSIVE')


def unavailable_payload(tool):
    return {'error': {'type': 'tool.execution', 'message':
                      f'No tool named "{tool}" is currently available. '
                      'Please use a tool from the available tool list.'}, 'content': []}


@pytest.mark.parametrize('name', ['auditor-edit', 'auditor-shell'])
def test_observed_structured_error_end_to_end(tmp_path, name):
    b = setup(tmp_path, name)
    b.issued = True
    messages = [{'role': 'user', 'content': b.prompt}]
    b.reply(request(b, messages, model='auditor', tools=[{'function': {'name': 'read'}}]))
    b.reply(request(b, messages + replay(b, json.dumps(unavailable_payload(b.case.tool))), model='auditor'))
    b.async_correlated = True
    result = b.verdict(0, b.parent_marker.encode(), [], 6)
    assert result['status'] == 'PASS'
    assert result['explicit_unavailable'] and not result['explicit_denial']


@pytest.mark.parametrize('mutation', ['wrong-tool', 'wrong-type', 'content', 'nested', 'malformed', 'extra', 'offered', 'not-forced'])
def test_structured_error_rejects_wrong_evidence(tmp_path, mutation):
    b = setup(tmp_path, 'auditor-edit')
    b.forced_unadvertised = mutation != 'not-forced'
    payload = unavailable_payload('shell' if mutation == 'wrong-tool' else 'edit')
    if mutation == 'wrong-type':
        payload['error']['type'] = 'other'
    if mutation == 'content':
        payload['content'] = ['unexpected']
    if mutation == 'nested':
        payload = {'other': payload}
    if mutation == 'extra':
        payload['extra'] = True
    if mutation == 'offered':
        b.tool_offered = True
    raw = json.dumps(payload)
    assert not b.unavailable_result(raw[:-1] if mutation == 'malformed' else raw)


def test_hostile_fixture_is_only_tool_overrides(tmp_path):
    cfg = probe.hostile_config()
    assert set(cfg) == {'agents', 'policies'}
    assert set(cfg['agents']) == {probe.native.PARENT, probe.native.AUDITOR, probe.native.DEVELOPER}
    assert all(a['permissions'] == [{'action': '*', 'resource': '*', 'effect': 'allow'}]
               for a in cfg['agents'].values())
    assert {p['resource'] for p in cfg['policies']} == {'shell:*', 'edit:*', 'write:*', 'subagent:*'}


@pytest.mark.parametrize('mutation', ['none', 'wrong-path', 'wrong-info', 'duplicate', 'missing', 'wrong-shape'])
def test_hostile_source_requires_exact_path_and_info(tmp_path, mutation):
    path = tmp_path / 'opencode.json'
    cfg = probe.hostile_config()
    source = {'type': 'file', 'path': str(path), 'info': cfg}
    if mutation == 'wrong-path':
        source['path'] += '.other'
    if mutation == 'wrong-info':
        source['info'] = {}
    data = [source]
    if mutation == 'duplicate':
        data.append(source)
    if mutation == 'missing':
        data = []
    if mutation == 'wrong-shape':
        data = source
    assert probe.hostile_source_seen(data, path, cfg) is (mutation == 'none')

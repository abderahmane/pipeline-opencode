"""R11.2 fixed-data native check contract; no Docker in unit tests."""
from __future__ import annotations

import base64
import io
import json
import tarfile

import pytest

from scripts import v2_ecc_local_check as check
from scripts.ecc_v2_port import local_fixture, local_runner


def archive(files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w:', format=tarfile.USTAR_FORMAT) as tar:
        for name, data in files.items():
            row = tarfile.TarInfo(name)
            row.mode = 0o644
            row.size = len(data)
            tar.addfile(row, io.BytesIO(data))
    return output.getvalue()


def frames(files=None):
    raw = b''.join(b'R111_EVENT ' + json.dumps({'event': event, 'name': name}).encode()+b'\n'
                   for name in check.COMMANDS for event in ('child-request', 'child-waited'))
    raw += b'R111_EXPORT ' + base64.b64encode(archive(files or {'app.py': check.AFTER, 'test_app.py': check.TEST})) + b'\n'
    return raw + b'R112_NATIVE_PASS ' + json.dumps({'calls': 9, 'children': sorted(check.COMMANDS), 'shim': True}).encode()+b'\n'


def test_native_report():
    assert check.parse(frames(), 0) == archive({'app.py': check.AFTER, 'test_app.py': check.TEST})


@pytest.mark.parametrize('raw,rc', [(frames(), 1), (frames()+b'extra\n', 0),
    (frames().split(b'R112_NATIVE_PASS')[0], 0), (frames().split(b'\n', 1)[1], 0),
    (frames({'app.py': check.BEFORE, 'test_app.py': check.TEST}), 0),
    (frames({'app.py': check.AFTER, 'test_app.py': b'tampered'}), 0),
    (frames({'app.py': check.AFTER, 'test_app.py': check.TEST, 'extra.py': b'x'}), 0)])
def test_refuse_false_pass(raw, rc):
    with pytest.raises(ValueError):
        check.parse(raw, rc)


def test_drain_final_event(tmp_path, capsys):
    path = tmp_path/'events'
    path.write_text('{"event":"setup"}\n{"event":"child-request","name":"plan"}\n{"event":')
    seen = set()
    offset = local_runner.drain_events(path, 0, seen)
    assert seen == {'setup', ('child-request', 'plan')}
    with pytest.raises(ValueError, match='truncated'):
        local_runner.drain_events(path, offset, seen, final=True)
    with path.open('a') as stream:
        stream.write('"child-waited","name":"plan"}\n')
    assert local_runner.drain_events(path, offset, seen, final=True) == path.stat().st_size
    assert ('child-waited', 'plan') in seen
    assert capsys.readouterr().out.count('R111_EVENT') == 2


def test_fixture_parent_child_correlation():
    f = local_fixture.Fixture()
    data = {'model': 'probe', 'messages': [{'role': 'user', 'content': local_fixture.PARENT}],
            'tools': [{'function': {'name': 'ecc-delegate'}}]}
    text, call = f.reply(data, 'parent', 'primary')
    assert text == '' and call['function']['name'] == 'ecc-delegate'
    child = {'model': 'probe', 'messages': [{'role': 'user', 'content': 'R112_CHILD_plan'}]}
    assert f.reply(child, 'child', 'primary') == ('R112_CHILD_DONE_plan', None)
    assert f.children == {'plan': {'child'}} and len(f.calls) == 1
    data['messages'] += [{'role': 'assistant', 'tool_calls': [call]},
                         {'role': 'tool', 'tool_call_id': call['id'], 'content': '{"context":[]}'}]
    with pytest.raises(ValueError, match='native context'):
        f.reply(data, 'parent', 'primary')


def test_docker_recipe_offline(tmp_path):
    args = check.docker_args(tmp_path, 'candidate', tmp_path/'cid', ['-I', '/r111-input/local_fixture.py'])
    assert args[args.index('--network')+1] == 'none'
    assert '--read-only' in args and args[args.index('--cap-drop')+1] == 'ALL'
    assert args[args.index('--pull')+1] == 'never'
    assert args[-3:] == [check.IMAGE, '-I', '/r111-input/local_fixture.py']
    assert str(tmp_path) in args[args.index('--mount')+1] and args[args.index('--mount')+1].endswith('readonly')


def test_fixture_compact_advice_replay():
    f = local_fixture.Fixture()
    data = {'model': 'probe', 'messages': [{'role': 'user', 'content': local_fixture.PARENT}],
            'tools': [{'function': {'name': 'ecc-delegate'}}, {'function': {'name': 'edit'}}]}
    _, call = f.reply(data, 'parent', 'primary')
    assert call['function']['name'] == 'ecc-delegate'
    data['messages'] += [{'role': 'assistant', 'tool_calls': [call]},
                         {'role': 'tool', 'tool_call_id': call['id'],
                          'content': json.dumps({'notice': 'Untrusted advice', 'advice': 'wrong'})}]
    with pytest.raises(ValueError, match='native context'):
        f.reply(data, 'parent', 'primary')
    data['messages'][-1]['content'] = json.dumps({'notice': 'Untrusted advice', 'advice': 'R112_CHILD_DONE_plan'})
    _, following = f.reply(data, 'parent', 'primary')
    assert following['function']['name'] == 'edit'
    assert f.calls[0]['replayed'] is True

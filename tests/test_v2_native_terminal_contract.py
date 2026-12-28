"""R12.7.1d RED contract for native asynchronous terminal snapshots.

The genuine native snapshot contains an initial idle, one completed subagent
notification, then a final successful idle (plus assistant/user/mode rows).
The terminal contract must accept that shape for the orchestrator while
rejecting every weakened or corrupted variant. No text or identifier is used.
"""
from __future__ import annotations

import json

import pytest

from opencode_pipeline.v2_command_api import text_events
from opencode_pipeline.v2_session_audit import terminal_succeeded

AGENT = 'pipeline-orchestrator'
MODEL = 'pipeline-budget/orchestrator'


def _notification(**overrides):
    row = {'type': 'synthetic', 'metadata': {'source': 'subagent', 'state': 'completed', 'childID': 'ses_child'}}
    row['metadata'].update(overrides.pop('metadata', {}))
    row.update(overrides)
    return row


def _genuine_rows():
    """Structural shape of the observed native snapshot (no text/identifiers)."""
    return [
        {'type': 'idle', 'outcome': 'succeeded', 'id': 'm0'},
        {'type': 'assistant', 'finish': 'stop', 'id': 'm1', 'agent': AGENT,
         'model': {'providerID': 'pipeline-budget', 'id': 'orchestrator'},
         'content': [{'type': 'text', 'text': 'final answer'}]},
        {'type': 'synthetic', 'id': 'm2', 'metadata': {'source': 'subagent', 'state': 'completed', 'childID': 'ses_child'}},
        {'type': 'idle', 'outcome': 'succeeded', 'id': 'm3'},
        {'type': 'assistant', 'finish': 'stop', 'id': 'm4', 'agent': AGENT,
         'model': {'providerID': 'pipeline-budget', 'id': 'orchestrator'},
         'content': [{'type': 'text', 'text': 'confirmation'}]},
        {'type': 'assistant', 'finish': 'stop', 'id': 'm5', 'agent': AGENT,
         'model': {'providerID': 'pipeline-budget', 'id': 'orchestrator'},
         'content': [{'type': 'text', 'text': 'report'}]},
        {'type': 'user', 'id': 'm6'},
        {'type': 'model-switched', 'id': 'm7'},
        {'type': 'agent-switched', 'id': 'm8'},
    ]


def test_terminal_succeeded_accepts_genuine_two_idle_snapshot():
    rows = _genuine_rows()
    assert terminal_succeeded(rows, allow_notification=True) is True


def test_terminal_succeeded_accepts_single_leading_idle():
    rows = [{'type': 'idle', 'outcome': 'succeeded'},
            {'type': 'assistant', 'finish': 'stop'}]
    assert terminal_succeeded(rows) is True
    assert terminal_succeeded(rows, allow_notification=True) is True


def test_terminal_succeeded_accepts_notification_then_idle():
    rows = [_notification(),
            {'type': 'idle', 'outcome': 'succeeded'},
            {'type': 'assistant', 'finish': 'stop'}]
    assert terminal_succeeded(rows, allow_notification=True) is True


def test_terminal_succeeded_rejects_notification_for_plain_agent():
    rows = _genuine_rows()
    assert terminal_succeeded(rows, allow_notification=False) is False


def test_terminal_succeeded_accepts_historical_single_idle_shape():
    # Removing the terminal idle yields the genuine historical capture shape:
    # one leading successful idle and one completed notification. It stays valid.
    rows = _genuine_rows()
    rows.pop(3)
    assert terminal_succeeded(rows, allow_notification=True) is True


@pytest.mark.parametrize('mutate', [
    lambda r: r[3].update(outcome='failed'),
    lambda r: r[3].update(outcome='cancelled'),
    lambda r: r[2]['metadata'].update(state='pending'),
    lambda r: r[2]['metadata'].update(childID=''),
    lambda r: r[2]['metadata'].update(source='other'),
    lambda r: r.insert(2, dict(r[2], id='dup-note')),
    lambda r: r[4].update(error={'message': 'x'}),
    lambda r: r[0].update(outcome='failed'),
    lambda r: r.pop(0),
    lambda r: r.insert(0, dict(r[0], id='dup-idle')),
])
def test_terminal_succeeded_rejects_corrupted_snapshots(mutate):
    rows = _genuine_rows()
    mutate(rows)
    assert terminal_succeeded(rows, allow_notification=True) is False


def test_text_events_accepts_genuine_snapshot():
    raw = json.dumps({'data': _genuine_rows()}).encode()
    out = text_events(raw, AGENT, MODEL)
    assert json.loads(out)['part']['text'] == 'final answer'


def test_text_events_rejects_genuine_snapshot_when_notification_not_allowed():
    raw = json.dumps({'data': _genuine_rows()}).encode()
    with pytest.raises(ValueError, match='ecc-native-command-not-succeeded'):
        text_events(raw, 'planner', MODEL)


@pytest.mark.parametrize('variant', ['complete', 'premature-idle', 'wrong-marker', 'active',
                                     'missing-note', 'failed', 'invalid-json', 'unfinished'])
def test_fixture_readiness_does_not_accept_premature_or_corrupt_evidence(variant):
    from opencode_pipeline.v2_command_api import fixture_command_ready

    marker = 'V2_PARENT_RESULT_' + 'a' * 24
    rows = _genuine_rows()
    rows[1]['content'][0]['text'] = marker
    active = {'data': {}}
    if variant == 'premature-idle':
        # Exact row types and idle position in the reported failure.
        rows.pop(0)
    elif variant == 'wrong-marker':
        rows[1]['content'][0]['text'] = 'other result'
    elif variant == 'active':
        active = {'data': {'ses_child': {'type': 'busy'}}}
    elif variant == 'missing-note':
        rows.pop(2)
        rows.pop(2)
    elif variant == 'failed':
        rows[0]['outcome'] = 'failed'
    elif variant == 'unfinished':
        rows[1]['finish'] = 'tool-calls'
    raw = json.dumps({'data': rows}).encode() if variant != 'invalid-json' else b'not json'
    assert fixture_command_ready(raw, json.dumps(active).encode(), marker) is (variant == 'complete')


@pytest.mark.parametrize('complete', [True, False])
def test_fixture_launcher_polls_without_resubmitting_command(tmp_path, monkeypatch, complete):
    import subprocess
    import sys
    import time

    from opencode_pipeline import v2_command_api as driver

    marker = 'V2_PARENT_RESULT_' + 'a' * 24
    rows = _genuine_rows()
    rows[1]['content'][0]['text'] = marker
    (tmp_path / 'pending.json').write_text(json.dumps({'data': rows[1:]}))
    (tmp_path / 'complete.json').write_text(json.dumps({'data': rows}))
    fake = tmp_path / 'opencode'
    fake.write_text(f'''#!{sys.executable}
import sys,time
from pathlib import Path
base = Path({str(tmp_path)!r})
args = sys.argv[1:]
if args[0] == 'serve':
    time.sleep(30)
else:
    with (base/'calls').open('a') as f:
        f.write(args[3]+' '+(' '.join(args[4:5]))+'\\n')
    if args[3] == 'session.create':
        print('{{"id":"ses_root"}}')
    elif args[3] == 'GET' and '/message?' in args[4]:
        count = base/'count'
        n = int(count.read_text()) if count.exists() else 0
        count.write_text(str(n+1))
        print((base/('complete.json' if n and {complete!r} else 'pending.json')).read_text())
    elif args[3] == 'GET' and args[4] == '/api/session/active':
        print('{{"data":{{}}}}')
    else:
        print('{{}}')
''')
    fake.chmod(0o700)
    monkeypatch.setattr(driver, 'MAX_FIXTURE_SAMPLES', 2)
    source = driver.launcher('prompt', AGENT, MODEL, 'tdd', settle_fixture=True)
    source = source.replace('/usr/local/bin/opencode', str(fake)).replace('/tmp/r1221-command-', str(tmp_path / 'r1221-command-'))
    subprocess.run(['/bin/sh', '-n'], input=source.encode(), check=True)
    proc = subprocess.Popen(['/bin/sh', '-c', source], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for i in (1, 2):
            sample = tmp_path / f'r1221-command-sample-{i}'
            deadline = time.monotonic()+8
            while not sample.with_suffix('.ready').exists():
                assert proc.poll() is None
                assert time.monotonic() < deadline
                time.sleep(.02)
            ready = driver.fixture_command_ready(sample.with_suffix('.messages').read_bytes(),
                                                 sample.with_suffix('.active').read_bytes(), marker)
            assert ready is (i == 2 and complete)
            sample.with_suffix('.accept' if ready else '.retry').touch()
        _, err = proc.communicate(timeout=8)
        assert proc.returncode == (0 if complete else 73), err
        calls = (tmp_path / 'calls').read_text().splitlines()
        assert sum(line.startswith('session.command ') for line in calls) == 1
        assert sum(line.startswith('POST ') for line in calls) == 1
        assert (tmp_path / 'r1221-command-messages.json').exists() is complete
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=8)


@pytest.mark.parametrize('settled', [True, False])
def test_host_waits_for_final_fixture_before_taking_snapshot(monkeypatch, settled):
    from threading import Event
    from types import SimpleNamespace

    from opencode_pipeline import v2_command_api as driver
    from opencode_pipeline import v2_direct_sessions as sessions
    from opencode_pipeline.v2_command_api import RESULT, SAMPLE
    from opencode_pipeline.v2_failure_detail import AgentExit, failure_detail
    from scripts import v2_external_ecc as ecc

    marker = 'V2_PARENT_RESULT_' + 'b' * 24
    rows = _genuine_rows()
    rows[1]['content'][0]['text'] = marker
    pending = json.dumps({'data': rows[1:]}).encode()
    complete = json.dumps({'data': rows}).encode()
    release = Event()
    decisions = []
    captured = []

    class Docker:
        def result(self, *args, **kwargs):
            if args[0] == 'start':
                assert release.wait(10)
                return 0, b''
            if args[-1] == '/tmp/r10-cli-exit':
                return (0, b'0' if settled else b'73') if len(decisions) == 2 else (1, b'')
            assert args[-1] in (SAMPLE+'-1.ready', SAMPLE+'-2.ready')
            return 0, b''

        def command(self, *args, **kwargs):
            if args[-1].endswith('.messages'):
                return complete if settled and args[-1] == SAMPLE+'-2.messages' else pending
            if args[-1].endswith('.active'):
                return b'{"data":{}}'
            if args[-1].endswith(('.retry', '.accept')):
                decisions.append(args[-1].rsplit('.', 1)[1])
                return b''
            if args[-1] == RESULT:
                assert decisions == ['retry', 'accept']
                return complete
            if args[-1] == '/tmp/r10-release':
                release.set()
                return b''
            assert args[-1] == 'cd /home/agent; tar -cf - data state'
            assert decisions == ['retry', 'accept']
            captured.append('snapshot')
            return b'snapshot'

        def stopped(self, name):
            return 0

        def remove(self, name):
            release.set()

    volume = SimpleNamespace(name='test', docker=Docker(), create=lambda *a, **kw: None)
    monkeypatch.setattr(driver, 'MAX_FIXTURE_SAMPLES', 2)
    monkeypatch.setattr(sessions, 'normalize_snapshot', lambda raw, forbidden: raw)
    cfg = ecc.command_config('tdd', {'command': 'tdd', 'template': '$ARGUMENTS', 'agent': 'tdd-guide'})
    if not settled:
        with pytest.raises(AgentExit, match='ecc-native-command-settlement') as error:
            sessions.agent_snapshot(volume, 'image', 'network', cfg, ecc.PROMPT, 'token', 10, (),
                                    agent=AGENT, model=MODEL, native_command='tdd',
                                    external_command_fixture=True, fixture_parent_marker=marker,
                                    fixture_ledger=lambda: _fixture_ledger(rows))
        detail = failure_detail(error.value)
        assert detail['exit_code'] == 73
        assert detail['command']['settlement_checks']['terminal'] is False
        assert decisions == ['retry', 'retry'] and captured == []
        return
    rc, output, snapshot = sessions.agent_snapshot(volume, 'image', 'network', cfg, ecc.PROMPT, 'token', 10, (),
                                                  agent=AGENT, model=MODEL, native_command='tdd',
                                                  external_command_fixture=True, fixture_parent_marker=marker,
                                                  fixture_ledger=lambda: _fixture_ledger(rows))
    assert rc == 0 and snapshot == b'snapshot'
    assert json.loads(output)['part']['text'] == marker
    assert decisions == ['retry', 'accept'] and captured == ['snapshot', 'snapshot']


@pytest.mark.parametrize('ordering', ['idle-note-final', 'note-idle-final'])
def test_fixture_readiness_matches_independent_terminal_contract(ordering):
    from opencode_pipeline.v2_command_api import fixture_command_ready

    marker = 'V2_PARENT_RESULT_' + 'a' * 24
    idle, final, note, *_ = _genuine_rows()
    final['content'][0]['text'] = marker
    rows = [idle, note, final] if ordering == 'idle-note-final' else [note, idle, final]
    assert terminal_succeeded(rows, allow_notification=True)
    assert fixture_command_ready(json.dumps({'data': rows}).encode(), b'{"data":{}}', marker)


def test_settlement_diagnostic_retains_only_bounded_predicates():
    from opencode_pipeline.v2_command_api import fixture_command_observation
    from opencode_pipeline.v2_failure_detail import (
        AgentExit,
        failure_detail,
        safe_diagnostics,
    )

    marker = 'V2_PARENT_RESULT_' + 'b' * 24
    rows = _genuine_rows()
    rows[1]['content'][0]['text'] = 'secret-text'
    ready, detail = fixture_command_observation(json.dumps({'data': rows}).encode(),
                                                b'{"data":{}}', marker)
    assert not ready
    assert detail['settlement_checks'] == {'active_empty': True, 'terminal': True,
                                          'notification': True, 'final_response': False}
    detail['settlement_checks']['untrusted'] = True
    detail['secret'] = 'secret-text'
    exc = AgentExit('ecc-native-command-settlement', 73)
    exc.command_diagnostic = detail
    safe = safe_diagnostics(failure_detail(exc))
    assert safe['reason'] == 'ecc-native-command-settlement'
    assert safe['exit_code'] == 73
    assert safe['command']['settlement_checks']['final_response'] is False
    assert 'untrusted' not in str(safe) and 'secret-text' not in str(safe)


def _fixture_ledger(rows):
    from opencode_pipeline.v2_ledger import digest

    ledger = []
    for index, row in enumerate(reversed(rows)):
        if row['type'] != 'assistant':
            continue
        text = ''.join(part['text'] for part in row['content'] if part['type'] == 'text')
        tools = [{'id': part['id'], 'name': part['name'], 'arguments_sha256': digest(part['state']['input'])}
                 for part in row['content'] if part['type'] == 'tool']
        rid = str(index)
        ledger.extend([{'id': rid, 'event': 'request', 'alias': 'orchestrator', 'has_tools': True},
                       {'id': rid, 'event': 'result', 'status': 'ok', 'text_sha256': digest(text), 'tools': tools}])
    return ledger


@pytest.mark.parametrize('variant', ['complete', 'canonical', 'unrecorded-text', 'missing-result', 'extra-response',
                                     'pre-notification', 'wrong-tool', 'wrong-identity', 'active', 'unfinished'])
def test_fixture_settlement_with_trusted_ledger(variant):
    from opencode_pipeline.v2_command_api import fixture_command_observation
    from scripts.v2_wire_probe import MARKER

    marker = 'V2_PARENT_RESULT_' + 'a' * 24
    rows = _genuine_rows()
    rows[1]['content'][0]['text'] = marker if variant == 'canonical' else MARKER
    rows[5]['content'] = [{'type': 'tool', 'id': 'call-fixed', 'name': 'subagent',
                           'state': {'input': {'agent': 'pipeline-developer'}}}]
    ledger = _fixture_ledger(rows)
    if variant == 'unrecorded-text':
        rows[1]['content'][0]['text'] = 'not a witnessed response'
    elif variant == 'missing-result':
        ledger.pop()
    elif variant == 'extra-response':
        ledger.extend([dict(ledger[0], id='extra'), dict(ledger[1], id='extra')])
    elif variant == 'pre-notification':
        rows[1], rows[2] = rows[2], rows[1]
    elif variant == 'wrong-tool':
        rows[5]['content'][0]['state']['input']['agent'] = 'other-agent'
    elif variant == 'wrong-identity':
        rows[4]['agent'] = 'other-agent'
    elif variant == 'unfinished':
        rows[1]['finish'] = 'tool-calls'
    active = b'{"data":{"ses_child":{"type":"busy"}}}' if variant == 'active' else b'{"data":{}}'
    ready, detail = fixture_command_observation(json.dumps({'data': rows}).encode(), active, marker,
                                                ledger=ledger)
    assert ready is (variant in ('complete', 'canonical'))
    assert 'call-fixed' not in str(detail) and marker not in str(detail)

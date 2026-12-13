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

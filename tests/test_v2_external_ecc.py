"""The command fixture cannot authorize LIVE or weaken parent permissions."""
import json

import pytest

from scripts import v2_external_ecc as ecc
from scripts.v2_r10_behavior import config_for


def recipe(name='tdd'):
    return {'command': name, 'template': 'Original ECC guidance\n\n$ARGUMENTS', 'agent': 'tdd-guide'}


def test_registration_preserves_every_existing_permission():
    original = config_for('tdd')
    cfg = json.loads(ecc.command_config('tdd', recipe()))
    command = cfg.pop('commands')['tdd']
    assert cfg == original
    assert command['agent'] == 'pipeline-orchestrator'
    assert ecc.expected_text('tdd', recipe()).startswith('Original ECC guidance')
    ecc.validate_profile(json.loads(ecc.command_config('tdd', recipe())), 'tdd', ecc.PROMPT, 'developer')


@pytest.mark.parametrize('bad', ['!`ls` $ARGUMENTS', '{file:/etc/passwd} $ARGUMENTS', 'no arguments'])
def test_rejects_unsafe_template(bad):
    with pytest.raises(ValueError):
        ecc.command_config('tdd', {**recipe(), 'template': bad})


def test_rejects_wrong_command_or_scope():
    with pytest.raises(ValueError):
        ecc.command_config('tdd', recipe('code-review'))
    cfg = json.loads(ecc.command_config('tdd', recipe()))
    cfg['permissions'].append({'action': '*', 'resource': '*', 'effect': 'allow'})
    with pytest.raises(ValueError):
        ecc.validate_profile(cfg, 'tdd', ecc.PROMPT, 'developer')


def test_command_witness_requires_exact_expansion():
    expected = ecc.expected_text('tdd', recipe())
    sessions = [{'id': 'parent'}, {'id': 'child', 'parentID': 'parent'}]
    messages = {'parent': [{'type': 'user', 'text': expected}], 'child': []}
    assert ecc.command_witness(sessions, messages, expected)['status'] == 'PASS'
    messages['parent'][0]['text'] = ecc.PROMPT
    with pytest.raises(ValueError):
        ecc.command_witness(sessions, messages, expected)


@pytest.mark.parametrize('code,output,stage', [(0, b'Ran 1 test\nOK', 'red'), (1, b'error during collection', 'red'),
    (2, b'FAIL: test_canary\nAssertionError: x\nRan 1 test\nFAILED (failures=1)', 'red'),
    (1, b'Ran 1 test\nOK', 'green')])
def test_rejects_false_red_or_green(code, output, stage):
    with pytest.raises(ValueError):
        ecc.test_result(code, output, stage)


def test_requires_observed_assertion_and_green():
    red = ecc.test_result(1, b'FAIL: test_canary\nAssertionError: x\nRan 1 test in 0.001s\nFAILED (failures=1)', 'red')
    green = ecc.test_result(0, b'Ran 1 test in 0.001s\nOK\n', 'green')
    assert red['status'] == 'RED_OBSERVED' and green['status'] == 'GREEN_OBSERVED'
    assert red['test_sha256'] == green['test_sha256']


def test_refuses_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv('V2_GATEWAY_API_KEY', 'fixture')
    with pytest.raises(ValueError, match='external-ecc-refuses-credentials'):
        ecc.run(tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_real_fixed_assertion_fails_then_passes(tmp_path):
    import subprocess
    import sys

    canary = tmp_path / 'canary.txt'
    # Only the path changes for the local no-Docker unit test.
    program = ecc.TEST.replace("'/work/canary.txt'", repr(str(canary)))
    canary.write_bytes(b'synthetic worktree\n')
    red = subprocess.run([sys.executable, '-I', '-c', program], capture_output=True, timeout=10, check=False)
    assert ecc.test_result(red.returncode, red.stderr, 'red')['status'] == 'RED_OBSERVED'
    canary.write_bytes(b'synthetic edited\n')
    green = subprocess.run([sys.executable, '-I', '-c', program], capture_output=True, timeout=10, check=False)
    assert ecc.test_result(green.returncode, green.stderr, 'green')['status'] == 'GREEN_OBSERVED'


def test_no_command_execution_without_explicit_fixture():
    from opencode_pipeline.v2_direct_sessions import agent_snapshot

    cfg = ecc.command_config('tdd', recipe())
    with pytest.raises(ValueError, match='ecc-native-command-not-registered'):
        agent_snapshot(None, '', '', cfg, ecc.PROMPT, '', 1, (), agent='pipeline-orchestrator',
                       model='pipeline-budget/orchestrator', native_command='tdd')
    with pytest.raises(ValueError, match='external-ecc-command-scope'):
        agent_snapshot(None, '', '', cfg, ecc.PROMPT, '', 1, (), agent='pipeline-orchestrator',
                       model='pipeline-budget/orchestrator', native_command='tdd', role='auditor',
                       external_command_fixture=True)


def test_report_requires_full_command_and_tdd_witness():
    result = {'status': 'PASS', 'delegation_proof': 'independent-session-and-ledger',
              'session': {'status': 'PASS', 'consistent': True, 'sessions': 2, 'independent_reader': True},
              'external_transport': {'status': 'PASS', 'real_inference_calls': 0}}
    assert ecc.checked_case(result, 'tdd')['status'] == 'BLOCKED'
    result['session']['ecc_command'] = {'status': 'PASS', 'scope': 'independent-root-user-message',
                                        'expanded_sha256': 'a' * 64}
    assert ecc.checked_case(result, 'tdd')['status'] == 'BLOCKED'
    result['red'] = ecc.test_result(1, b'FAIL: test_canary\nAssertionError: x\nRan 1 test in 0.001s\nFAILED (failures=1)', 'red')
    result['green'] = ecc.test_result(0, b'Ran 1 test in 0.001s\nOK\n', 'green')
    assert ecc.checked_case(result, 'tdd')['status'] == 'PASS'
    result['green']['test_sha256'] = 'not-frozen'
    assert ecc.checked_case(result, 'tdd')['status'] == 'BLOCKED'


@pytest.mark.parametrize('outcome,expected', [('failed', 'failed'), ('SECRET-MARKER', 'other'), (None, 'missing')])
def test_failed_command_diagnostic_is_bounded_and_stays_blocked(outcome, expected):
    from opencode_pipeline.v2_command_api import text_events
    from opencode_pipeline.v2_failure_detail import failure_detail, safe_diagnostics

    raw = json.dumps({'data': [{'type': 'idle', 'outcome': outcome, 'error': {'message': 'Too many requests SECRET-MARKER'}},
                              {'type': 'assistant', 'finish': 'tool-calls', 'text': 'SECRET-MARKER'}]}).encode()
    with pytest.raises(ValueError, match='ecc-native-command-not-succeeded') as exc:
        text_events(raw, 'planner', 'pipeline-budget/orchestrator')
    detail = safe_diagnostics(failure_detail(exc.value))
    assert detail['command']['first_type'] == 'idle'
    assert detail['command']['first_outcome'] == expected
    assert detail['command']['row_count'] == 2
    assert detail['command']['assistant_count'] == 1
    assert detail['command']['error_categories'] == ['provider-rate-limited']
    assert 'SECRET-MARKER' not in json.dumps(detail)


def test_command_missing_terminal_row_is_not_a_pass():
    from opencode_pipeline.v2_command_api import text_events
    from opencode_pipeline.v2_failure_detail import failure_detail

    with pytest.raises(ValueError, match='ecc-native-command-not-succeeded') as exc:
        text_events(b'{"data":[{"type":"assistant","finish":"stop"}]}', 'planner', 'pipeline-budget/orchestrator')
    assert failure_detail(exc.value)['command']['first_type'] == 'assistant'


def test_blocked_case_preserves_only_safe_failure_diagnostics():
    result = {
        'status': 'INCONCLUSIVE', 'failed_step': 'agent-snapshot',
        'reason': 'ecc-native-command-not-succeeded',
        'command': {'first_type': 'idle', 'first_outcome': 'failed',
                    'row_count': 2, 'raw': 'SECRET-MARKER'},
        'gateway': {'available': True, 'relay_http_statuses': [200, 429],
                    'raw': 'SECRET-MARKER'},
    }
    row = ecc.checked_case(result, 'tdd')
    assert row['status'] == 'BLOCKED'
    assert row['failure_diagnostic']['command']['first_outcome'] == 'failed'
    assert row['failure_diagnostic']['gateway']['relay_http_statuses'] == [200, 429]
    assert 'SECRET-MARKER' not in json.dumps(row)

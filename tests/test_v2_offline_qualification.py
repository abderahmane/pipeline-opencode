from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts import v2_offline_qualification as offline
from scripts.v2_campaign_resume import inventory


def junit(path: Path, body: str, *, total: int = 2, failed: int = 0, errors: int = 0, skipped: int = 0) -> None:
    path.write_text(f'<testsuites><testsuite tests="{total}" failures="{failed}" errors="{errors}" skipped="{skipped}">{body}</testsuite></testsuites>')


def event_file(path, *, classname='tests.x', name='test', outcome='passed'):
    path.write_text(json.dumps({'schema': 'v2-pytest-events/1', 'exit': int(outcome == 'failed'),
        'collection_finished': True, 'collection_errors': 0, 'deselected': 0,
        'collection': [['node', classname, name]],
        'events': [['node', 'setup', 'passed'], ['node', 'call', outcome], ['node', 'teardown', 'passed']]}))


def test_junit_counts(tmp_path):
    path = tmp_path/'suite.xml'
    junit(path, '<testcase classname="tests.x" name="ok"/><testcase classname="tests.x" name="bad"><failure/></testcase>', failed=1)
    result = offline.junit_counts(path)
    assert result['passed'] == 1 and result['failed'] == 1 and result['total'] == 2
    assert result['failing'] == ['tests.x::bad']
    assert result['sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize('raw', ['<testsuites/>', '<x/>', '<!DOCTYPE testsuite><testsuite/>', '<testsuite>'])
def test_bad_junit(tmp_path, raw):
    from xml.etree.ElementTree import ParseError

    path = tmp_path/'suite.xml'
    path.write_text(raw)
    with pytest.raises((ValueError, ParseError)):
        offline.junit_counts(path)


def test_inconsistent_counts(tmp_path):
    path = tmp_path/'suite.xml'
    junit(path, '<testcase name="ok"/>', total=2)
    with pytest.raises(ValueError, match='junit-counts'):
        offline.junit_counts(path)


@pytest.mark.parametrize('case', ['pass', 'ruff-error', 'wrong-tool-version', 'test-fail', 'missing-xml', 'all-skipped'])
def test_quality_gate(tmp_path, monkeypatch, case):
    def version(name):
        return '0.0.0' if case == 'wrong-tool-version' and name == 'ruff' else offline.PINNED[name]

    def run(module, args, log, timeout):
        log.write_text('synthetic')
        if module == 'pytest' and case != 'missing-xml':
            path = Path(next(x.split('=', 1)[1] for x in args if x.startswith('--junitxml=')))
            bad = '<failure/>' if case == 'test-fail' else '<skipped/>' if case == 'all-skipped' else ''
            junit(path, f'<testcase classname="tests.x" name="test">{bad}</testcase>', total=1,
                  failed=int(case == 'test-fail'), skipped=int(case == 'all-skipped'))
            event_file(path.with_name('pytest-events.json'), outcome=
                       'failed' if case == 'test-fail' else 'skipped' if case == 'all-skipped' else 'passed')
        failed = (case == 'ruff-error' and module == 'ruff') or (case == 'test-fail' and module == 'pytest')
        return {'exit': int(failed), 'status': 'INCONCLUSIVE' if failed else 'PASS'}

    monkeypatch.setattr(offline.importlib.metadata, 'version', version)
    monkeypatch.setattr(offline, 'run_module', run)
    result = offline.quality(tmp_path/'quality')
    assert result['status'] == ('PASS' if case == 'pass' else 'INCONCLUSIVE')
    assert result['qualified'] is result['production_ready'] is result['environment_failures_waived'] is False


def test_integration_rehearsals(tmp_path):
    out = tmp_path/'q8'
    result = offline.integrations(out)
    assert result['status'] == 'PASS' and result['parity_runs'] > 0 and result['audit_batches'] == 3
    assert result['qualified'] is result['production_ready'] is False
    assert json.loads((out/'L16-inventory.json').read_text())['decision'] == 'no-go'
    assert 'L10-parity.json' in inventory(out)


def test_static_only_never_passes_q0(tmp_path, monkeypatch):
    calls = []

    def run(module, args, log, timeout):
        calls.append(module)
        log.write_text('fixture')
        return {'exit': 0, 'status': 'PASS'}

    monkeypatch.setattr(offline.importlib.metadata, 'version', lambda name: offline.PINNED[name])
    monkeypatch.setattr(offline, 'run_module', run)
    report = offline.quality(tmp_path/'q0', static_only=True)
    assert calls == ['ruff', 'mypy']
    assert report['checks']['pytest'] == {'status': 'INCONCLUSIVE', 'reason': 'static-only-not-executed'}
    assert report['status'] == 'INCONCLUSIVE'
    assert not report['qualified'] and not report['production_ready']


def test_git_refusal_preserves_partial_evidence(tmp_path, monkeypatch):
    from scripts.safe_git import GitUnavailable

    def integrations(out):
        out.mkdir()
        (out/'partial.json').write_text('{}')
        raise GitUnavailable('Unsupported external or substitution Git metadata')

    monkeypatch.setattr(offline, 'integrations', integrations)
    out = tmp_path/'q8'
    report = offline.integration_result(out)
    assert report['status'] == 'INCONCLUSIVE'
    assert report['reason'] == 'git-inventory-refused'
    assert not report['qualified'] and not report['production_ready']
    assert (out/'partial.json').read_text() == '{}'
    assert json.loads((out/'report.json').read_text()) == report


def test_junit_inconsistency_keeps_reason(tmp_path, monkeypatch):
    def run(module, args, log, timeout):
        log.write_text('fixture')
        if module == 'pytest':
            path = Path(next(x.split('=', 1)[1] for x in args if x.startswith('--junitxml=')))
            junit(path, '<testcase name="ok"/>', total=2)
        return {'exit': 0, 'status': 'PASS'}

    monkeypatch.setattr(offline.importlib.metadata, 'version', lambda name: offline.PINNED[name])
    monkeypatch.setattr(offline, 'run_module', run)
    report = offline.quality(tmp_path/'q0')
    assert report['checks']['pytest']['junit_error'] == 'junit-events-file'
    assert report['status'] == 'INCONCLUSIVE'


@pytest.mark.parametrize('case', ['valid', 'inflated', 'deflated', 'wrong-outcome', 'missing-phase', 'duplicate-phase',
                                 'missing-node', 'extra-node', 'wrong-exit', 'deselected', 'bad-failure-counter',
                                 'inflated-missing-log', 'inflated-bad-log', 'inflated-bad-summary'])
def test_event_reconciliation(tmp_path, case):
    path = tmp_path/'suite.xml'
    events = tmp_path/'events.json'
    junit(path, '<testcase classname="tests.x" name="test"/>', total=38 if case.startswith('inflated') else 0 if case == 'deflated' else 1,
          failed=int(case == 'bad-failure-counter'))
    event_file(events)
    log = tmp_path/'pytest.log'
    if case != 'inflated-missing-log':
        log.write_text(f'collected {2 if case == "inflated-bad-log" else 1} items\n'
                       f'===== {2 if case == "inflated-bad-summary" else 1} passed in 0.10s =====\n')
    row = json.loads(events.read_text())
    if case == 'wrong-outcome':
        row['events'][1][2] = 'failed'
    elif case == 'missing-phase':
        row['events'].pop()
    elif case == 'duplicate-phase':
        row['events'].insert(1, row['events'][1])
    elif case == 'missing-node':
        row['collection'].clear()
    elif case == 'extra-node':
        row['collection'].append(['extra', 'tests.x', 'extra'])
    elif case == 'wrong-exit':
        row['exit'] = 1
    elif case == 'deselected':
        row['deselected'] = 1
    events.write_text(json.dumps(row))
    if case in ('valid', 'inflated'):
        result = offline.junit_counts(path, events=events, log=log)
        assert result['event_total'] == result['passed'] == 1
        assert result['event_reconciled'] is True
        assert result['junit_total_matches'] is (case == 'valid')
    else:
        with pytest.raises(ValueError, match='junit-'):
            offline.junit_counts(path, events=events, log=log)


def test_real_pytest_observer(tmp_path):
    import os
    import subprocess
    import sys

    fixture = tmp_path/'test_fixture.py'
    fixture.write_text('import pytest\n\ndef test_ok(): pass\n\ndef test_bad(): assert False\n\n'
                       '@pytest.mark.skip(reason="synthetic")\ndef test_skip(): pass\n')
    xml, events = tmp_path/'raw.xml', tmp_path/'events.json'
    env = {**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'}
    result = subprocess.run([sys.executable, '-m', 'pytest', '-p', 'scripts.v2_pytest_events',
                             '--v2-events='+str(events), '--junitxml='+str(xml), str(fixture)],
                            cwd=offline.ROOT, env=env, capture_output=True, timeout=30, check=False)
    assert result.returncode == 1, result.stdout + result.stderr
    observed = offline.junit_counts(xml, events=events)
    assert observed['event_reconciled'] is True
    assert (observed['passed'], observed['failed'], observed['skipped'], observed['event_exit']) == (1, 1, 1, 1)


@pytest.mark.parametrize('case', ['valid', 'missing-call', 'duplicate-call', 'failed-subtest', 'skipped-subtest',
                                  'late-subtest', 'wrong-total', 'missing-subtest', 'wrong-terminal',
                                  'terminal-subtests', 'wrong-terminal-subtests'])
def test_typed_subtests(tmp_path, case):
    path, events, log = tmp_path/'suite.xml', tmp_path/'events.json', tmp_path/'pytest.log'
    junit(path, '<testcase classname="tests.x" name="test"/>', total=4 if case == 'wrong-total' else 3)
    event_file(events)
    row = json.loads(events.read_text())
    row['schema'] = 'v2-pytest-events/2'
    row['events'][1:1] = [['node', 'subtest', 'passed'], ['node', 'subtest', 'passed']]
    if case == 'missing-call':
        row['events'].pop(3)
    elif case == 'duplicate-call':
        row['events'].insert(3, row['events'][3])
    elif case in ('failed-subtest', 'skipped-subtest'):
        row['events'][1][2] = case.split('-')[0]
    elif case == 'late-subtest':
        row['events'].insert(4, row['events'].pop(1))
    elif case == 'missing-subtest':
        row['events'].pop(1)
    events.write_text(json.dumps(row))
    suffix = ', 2 subtests passed' if case == 'terminal-subtests' else ', 3 subtests passed' if case == 'wrong-terminal-subtests' else ''
    log.write_text(f'collected 1 item\n===== {2 if case == "wrong-terminal" else 1} passed{suffix} in 0.10s =====\n')
    if case in ('valid', 'terminal-subtests'):
        result = offline.junit_counts(path, events=events, log=log)
        assert result['event_total'] == result['passed'] == 1
        assert result['event_subtests'] == 2 and result['junit_reported_total'] == 3
    else:
        with pytest.raises(ValueError, match='junit-'):
            offline.junit_counts(path, events=events, log=log)


def test_observer_real_subtests_and_mock_pid(tmp_path):
    import os
    import subprocess
    import sys

    fixture = tmp_path/'test_fixture.py'
    fixture.write_text('import os, unittest\n\n'
                       'class TestNested(unittest.TestCase):\n'
                       '    def test_nested(self):\n'
                       '        for n in range(3):\n'
                       '            with self.subTest(n=n):\n'
                       '                self.assertGreaterEqual(n, 0)\n\n'
                       'def test_mock_pid(monkeypatch):\n'
                       '    monkeypatch.setattr(os, "getpid", lambda: -1)\n'
                       '    assert os.getpid() == -1\n')
    xml, events, log = tmp_path/'raw.xml', tmp_path/'events.json', tmp_path/'pytest.log'
    env = {**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'}
    result = subprocess.run([sys.executable, '-m', 'pytest', '-c', str(offline.ROOT/'pytest.ini'), '-q', '-p', 'scripts.v2_pytest_events',
                             '--v2-events='+str(events), '--junitxml='+str(xml), str(fixture)],
                            cwd=offline.ROOT, env=env, capture_output=True, timeout=30, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    log.write_bytes(result.stdout + result.stderr)
    observed = offline.junit_counts(xml, events=events, log=log)
    assert observed['event_total'] == observed['passed'] == 2
    assert observed['event_subtests'] == 3 and observed['junit_reported_total'] == 5

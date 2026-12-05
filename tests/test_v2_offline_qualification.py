from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts import v2_offline_qualification as offline
from scripts.v2_campaign_resume import inventory


def junit(path: Path, body: str, *, total: int = 2, failed: int = 0, errors: int = 0, skipped: int = 0) -> None:
    path.write_text(f'<testsuites><testsuite tests="{total}" failures="{failed}" errors="{errors}" skipped="{skipped}">{body}</testsuite></testsuites>')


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

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from benchmarks.parity.collect import collect
from benchmarks.parity.report import report
from benchmarks.parity.run_bench import campaign, fake_executor
from benchmarks.parity.schema import plan, read_json, validate_run
from benchmarks.parity.stats import describe, financial_conclusion
from benchmarks.parity.v1_evidence import extract_history

ROOT = Path(__file__).resolve().parents[1] / 'benchmarks' / 'parity' / 'corpus'


def manifest():
    corpus = read_json(ROOT, 'synthetic.json')
    corpus['tasks'] = corpus['tasks'][:2]
    return plan(corpus, ROOT, 42, 5, ('fake-a', 'fake-b'))


def test_plan_and_pairs():
    first = manifest()
    assert first == manifest()
    assert first != plan(first['corpus'], ROOT, 43, 5, ('fake-a', 'fake-b'))
    assert len(first['runs']) == 20
    for index in range(0, 20, 2):
        a, b = first['runs'][index:index + 2]
        assert a['task'] == b['task'] and a['repetition'] == b['repetition']
        assert a['arm'] != b['arm']


def test_campaign_resume(tmp_path):
    spec = manifest()
    calls = []

    def execute(run, evidence):
        calls.append(run['id'])
        fake_executor(run, evidence)

    out = tmp_path / 'campaign'
    result = campaign(spec, ROOT, out, execute)
    assert len(calls) == 20
    assert len(result['cells']) == 4
    assert all(c['successes'] == 5 for c in result['cells'].values())
    assert result['synthetic'] and not result['production_ready']
    assert result['financial_conclusion'] == 'non-concluant'
    assert result == campaign(spec, ROOT, out, execute)
    assert len(calls) == 20
    # Simulate interruption between completed runs, not during an attempt.
    (out / 'report.json').unlink()
    (out / 'report.md').unlink()
    last = spec['runs'][-1]['id']
    shutil.rmtree(out / last)
    (out / f'{last}.json').unlink()
    assert result == campaign(spec, ROOT, out, execute)
    assert len(calls) == 21


def test_independent_rejects_false_success(tmp_path):
    spec = manifest()
    run = spec['runs'][0]
    fake_executor(run, tmp_path)
    (tmp_path / 'candidate' / 'result.txt').write_text('wrong')
    row = collect(spec, run, tmp_path)
    assert row['status'] == 'failed'
    row['status'] = 'ok'
    with pytest.raises(ValueError, match='contradicts'):
        validate_run(row, spec)


def test_secret_stops_campaign(tmp_path):
    def execute(run, evidence):
        fake_executor(run, evidence)
        (evidence / 'candidate.patch').write_bytes(b'SYNTHETIC_CANARY')

    out = tmp_path / 'campaign'
    with pytest.raises(ValueError, match='canary'):
        campaign(manifest(), ROOT, out, execute, (b'SYNTHETIC_CANARY',))
    assert (out / 'STOP').is_file()
    with pytest.raises(ValueError, match='stopped'):
        campaign(manifest(), ROOT, out, execute)


def test_run_validation(tmp_path):
    spec = manifest()
    run = spec['runs'][0]
    fake_executor(run, tmp_path)
    row = collect(spec, run, tmp_path)
    row['T1_seconds'] = 77.9
    validate_run(row, spec)  # no recalculation from fixture values
    with pytest.raises(ValueError, match='incomplete'):
        report(spec, [row])
    with pytest.raises(ValueError, match='duplicate'):
        report(spec, [row, row])
    bad = copy.deepcopy(row)
    bad['T2_seconds'] = 3
    with pytest.raises(ValueError, match='T2'):
        validate_run(bad, spec)


def test_real_campaign_closed(tmp_path):
    corpus = read_json(ROOT, 'synthetic.json')
    corpus['synthetic'] = False
    spec = plan(corpus, ROOT, 42, 5, ('v1',))
    with pytest.raises(ValueError, match='not enabled'):
        campaign(spec, ROOT, tmp_path / 'real', fake_executor)
    assert not (tmp_path / 'real').exists()


def test_statistics_and_finance():
    assert describe([1, 2, 3, 4, 5]) == {'n': 5, 'status': 'measured', 'median': 3, 'iqr': 2}
    assert describe([1, 2, 3, 4])['status'] == 'insufficient'
    for case in [(False, 1, True, 0), (True, .94, True, 0), (True, 1, False, 0),
                 (True, 1, True, .11), (True, 1, True, None)]:
        assert financial_conclusion(*case) == 'non-concluant'
    assert financial_conclusion(True, .95, True, .10) == 'source-externe-a-verifier'


def test_actual_v1_history_shape(tmp_path):
    record = {'run_id': 'actual-run-123', 'dry_run': False, 'target_issue': None,
              'issues': ['task-1'], 'tasks_total': 1, 'duration_sec': 31.4,
              'repo_results': [{'repo_name': 'notescli', 'status': 'delivered_local',
                                'mr_url': None, 'patch': 'feat_demo.patch'}],
              'ai': {'calls': 3, 'retries': 1, 'failed': 1, 'timeouts': 0,
                     'total_sec': 20.1, 'by_action': {'dev': {'calls': 2}, 'review': {'calls': 1}}}}
    history = tmp_path / '.pipeline-history.jsonl'
    history.write_text(json.dumps(record) + '\n')
    result = extract_history(tmp_path, 'task-1', 'notescli', 'actual-run-123')
    assert result['pipeline_run_id'] == 'actual-run-123'
    assert result['T1_seconds'] == 31.4 and result['T2_seconds'] is None
    assert result['ai']['calls'] == 3
    assert result['patch_name'] == 'feat_demo.patch'
    assert result['independent_acceptance'] is None
    assert result['security_observations_verified'] is False
    with pytest.raises(ValueError, match='identity'):
        extract_history(tmp_path, 'task-1', 'notescli', 'wrong-id')
    record['repo_results'][0]['status'] = 'mr_created'
    history.write_text(json.dumps(record) + '\n')
    with pytest.raises(ValueError, match='publication'):
        extract_history(tmp_path, 'task-1', 'notescli', 'actual-run-123')
    history.write_text(json.dumps(record) + '\n' + json.dumps(record) + '\n')
    with pytest.raises(ValueError, match='exactly one'):
        extract_history(tmp_path, 'task-1', 'notescli', 'actual-run-123')


def test_interrupted_attempt_refuses_automatic_replay(tmp_path):
    spec = manifest()
    out = tmp_path / 'campaign'
    out.mkdir(mode=0o700)
    (out / spec['runs'][0]['id']).mkdir()
    with pytest.raises(ValueError, match='unfinished attempt'):
        campaign(spec, ROOT, out, fake_executor)
    assert not (out / 'report.json').exists()


def test_category_distributions_and_insufficient_cell(tmp_path):
    spec = manifest()
    out = tmp_path / 'campaign'
    result = campaign(spec, ROOT, out, fake_executor)
    group = result['categories']['correction-simple:fake-a']
    assert group['median_task_success_rate'] == 1
    assert group['distribution_basis'] == 'pooled-valid-runs'
    assert group['distributions']['T1']['n'] == 10
    assert group['distributions']['T1']['median'] == 13
    assert group['distributions']['retries']['median'] == 0
    rows = [read_json(out, f"{run['id']}.json") for run in spec['runs']]
    rows[0]['status'] = 'invalid'
    result = report(spec, rows)
    group = result['categories'][f"correction-simple:{rows[0]['arm']}"]
    assert group['status'] == 'insufficient'
    assert group['median_task_success_rate'] is None
    assert group['invalid'] == 1
    assert result['invalid_runs'] == 1

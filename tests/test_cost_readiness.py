import copy
import json
from pathlib import Path

import pytest

from benchmarks.cost_readiness import load, reconcile


@pytest.fixture
def sample():
    return json.loads((Path(__file__).parents[1] / 'benchmarks/synthetic_cost_export.json').read_text())


def test_incomplete_cost_and_cumulative_root(sample):
    result = reconcile(sample)
    root = result['roots'][0]
    assert root['runs'] == 2 and root['attempts'] == 2
    assert root['internal_corrections'] == root['external_corrections'] == 1
    assert root['run_ms_sum'] == 3000
    assert root['known_usage_subtotal'] == '0.002010000000'
    assert root['declared_rows_estimate'] is None and root['billed_cost'] is None
    assert result['financial_conclusion'] == 'not_conclusive'
    assert result['production_ready'] is False and result['admission_authorized'] is False


def test_complete_declared_cost_not_billed(sample):
    sample['attempts'][1].update(status='failed', tokens={'input': 10, 'output': 0, 'cached_input': 0})
    row = reconcile(sample)['roots'][0]
    assert row['declared_rows_estimate'] == '0.002020000000'
    assert row['attempts'] == 2 and not row['coverage_verified'] and row['billed_cost'] is None


def test_root_scope_separates_forges(sample):
    sample['runs'][1]['root']['forge'] = 'another-forge'
    rows = reconcile(sample)['roots']
    assert len(rows) == 2
    assert all(row['runs'] == 1 for row in rows)


def test_multiple_corrections_in_one_run(sample):
    sample['corrections'].append({'run_id': 'run-1', 'correction_id': 'internal-2', 'kind': 'internal'})
    assert reconcile(sample)['roots'][0]['internal_corrections'] == 2


@pytest.mark.parametrize('key', ['runs', 'attempts', 'corrections', 'prices'])
def test_replay_rejected(sample, key):
    sample[key].append(copy.deepcopy(sample[key][0]))
    with pytest.raises(ValueError):
        reconcile(sample)


@pytest.mark.parametrize('bad', [-1, True, 1.5, '1', 10**12+1])
def test_bad_usage(sample, bad):
    sample['attempts'][0]['tokens']['input'] = bad
    with pytest.raises(ValueError):
        reconcile(sample)


@pytest.mark.parametrize('bad', ['-1', 1.0, 'NaN', '1e-3', '0.0000001'])
def test_bad_price(sample, bad):
    sample['prices'][0]['input'] = bad
    with pytest.raises(ValueError):
        reconcile(sample)


def test_unpriced_model_not_zero(sample):
    sample['attempts'][0]['model'] = 'unknown'
    row = reconcile(sample)['roots'][0]
    assert row['unpriced_or_unknown_attempts'] == 2
    assert row['declared_rows_estimate'] is None


def test_no_attempts_not_free(sample):
    sample['attempts'] = []
    assert reconcile(sample)['roots'][0]['declared_rows_estimate'] is None


def test_unknown_run(sample):
    sample['attempts'][0]['run_id'] = 'unknown'
    with pytest.raises(ValueError):
        reconcile(sample)


def test_exact_large_values(sample):
    sample['prices'][0]['input'] = '999999999.999999'
    sample['attempts'][0]['tokens'] = {'input': 10**12, 'output': 0, 'cached_input': 0}
    assert reconcile(sample)['roots'][0]['known_usage_subtotal'] == '999999999999999.000000000000'


def test_duplicate_json_key(tmp_path):
    path = tmp_path / 'bad.json'
    path.write_text('{"schema":1,"schema":1}')
    with pytest.raises(ValueError):
        load(path)

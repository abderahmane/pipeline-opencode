from __future__ import annotations

import json

import pytest

from opencode_pipeline.origin_budget import Limits, Origin, OriginError, Store
from opencode_pipeline.origin_history import reconcile_history
from tests.test_origin_budget import ROOT, Reader


def row(run='run-1', iid=1, **changes):
    return {'run_id': run, 'target_issue': iid, 'outcome': 'completed', 'dry_run': False,
            'ai': {'calls': 3, 'retries': 1, 'total_sec': 2.4}, **changes}


def write(path, rows):
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
    return path


def report(paths, members=(2, 3), reader=None):
    return reconcile_history(reader or Reader(), ROOT.instance, 'group/tasks', 1,
                             members, ('human', 'bot'), paths)


def test_reconcile_generations_and_duplicates(tmp_path):
    one = row()
    recovery = row(outcome='completed', interrupted={'reason': 'residual'}, ai=None)
    p = write(tmp_path / 'a', [one, recovery, row('run-2', 3), row('run-3', 4)])
    q = write(tmp_path / 'b', [one])
    old = p.read_bytes(), q.read_bytes()
    result = report([p, q, p])
    assert result['known_members'] == [1, 2, 3]
    assert result['known_external_corrections'] == 2
    assert result['observed_runs'] == 2
    assert result['observed_calls'] == 6
    assert result['observed_retries'] == 2
    assert result['observed_rounded_seconds'] == '4.8'
    assert result['interrupted_runs'] == 1
    assert len(result['source_sha256']) == 2
    assert result['enrollment_allowed'] is False
    assert (p.read_bytes(), q.read_bytes()) == old


def test_unknown_and_conflicting_records_never_create_baseline(tmp_path):
    p = write(tmp_path / 'a', [row(), row(ai={'calls': 8, 'retries': 1, 'total_sec': 2}),
                              row('other', 2, issues=[2, 99]), row('broken', 3, ai=None),
                              row('none', None), row('truncated', 2, ai={'truncated': True}),
                              row('crash', 1, outcome='interrupted'),
                              row('locked', 1, outcome='locked', ai={'calls': 0}),
                              row('dry', 1, dry_run=True, ai={'calls': 0})])
    result = report([p])
    assert result['observed_calls'] == 0
    assert result['ambiguous_runs'] == 1
    assert result['interrupted_runs'] == 1
    assert 'run_sans_final_ou_finals_contradictoires' in result['gaps']
    assert 'runs_sans_issue_identifiée' in result['gaps']
    assert 'agrégat_ia_manquant_ou_incomplet' in result['gaps']
    assert result['enrollment_allowed'] is False


def test_modern_observation_is_not_automatically_imported(tmp_path):
    p = write(tmp_path / 'a', [row(origin={'root': ROOT.encoded(), 'complete': True, 'observation_id': 'obs-1'}),
                              row('foreign', 2, origin={'root': 'wrong', 'complete': True})])
    result = report([p])
    assert result['modern_runs'] == 1
    assert result['observed_calls'] == 3
    assert 'observation_racine_incohérente' in result['gaps']
    assert result['enrollment_allowed'] is False


@pytest.mark.parametrize('raw', [b'{', b'{}\n{\n', b'{"run_id": "a", "run_id": "b"}\n'])
def test_malformed_files_refused(tmp_path, raw):
    p = tmp_path / 'bad'
    p.write_bytes(raw)
    with pytest.raises(OriginError):
        report([p])


def test_symlink_refused(tmp_path):
    p = write(tmp_path / 'a', [])
    link = tmp_path / 'link'
    link.symlink_to(p)
    with pytest.raises(OSError):
        report([link])


def test_empty_history_is_not_zero_baseline(tmp_path):
    result = report([write(tmp_path / 'empty', [])])
    assert result['observed_runs'] == 0
    assert result['enrollment_allowed'] is False
    assert 'couverture_historique_non_attestée' in result['gaps']


def test_untrusted_member_refused(tmp_path):
    reader = Reader()
    reader.issues[2]['author'] = {'username': 'stranger'}
    with pytest.raises(OriginError):
        report([write(tmp_path / 'a', [row()])], reader=reader)


@pytest.mark.parametrize('metrics', [
    {'calls': True, 'retries': 0, 'total_sec': 0},
    {'calls': 1, 'retries': 2, 'total_sec': 1},
    {'calls': 0, 'retries': 0, 'total_sec': 2},
    {'calls': 1, 'retries': 0, 'total_sec': float('nan')},
])
def test_incoherent_aggregates_are_not_counted(tmp_path, metrics):
    result = report([write(tmp_path / 'a', [row(ai=metrics)])])
    assert result['observed_runs'] == 0
    assert 'agrégat_ia_manquant_ou_incomplet' in result['gaps']


def test_reconcile_modern_with_existing_store_no_replay(tmp_path):
    directory = tmp_path / 'ledger'
    directory.mkdir(mode=0o700)
    store = Store(directory)
    store.initialize()
    store.enroll(ROOT, 'reviewed-baseline')
    store.reserve(Origin(ROOT, (1, 2)), 'obs-1:1', 'test', 100, Limits(8, 2, 6, 3000), mode='log')
    store.settle(ROOT, 'obs-1:1', 80)
    observation = {'root': ROOT.encoded(), 'observation_id': 'obs-1', 'attempts': 1,
                   'reserved': 1, 'settled': 1, 'complete': True}
    p = write(tmp_path / 'a', [row(origin=observation), row('duplicate', origin=observation)])
    before = store.path.read_bytes()
    result = reconcile_history(Reader(), ROOT.instance, 'group/tasks', 1, [2], ('human', 'bot'), [p], store=store)
    assert result['modern_store_counts_matched'] == 1
    assert 'observation_dupliquée_entre_runs' in result['gaps']
    assert result['observed_calls'] == 3
    assert store.path.read_bytes() == before
    assert store.usage(ROOT).calls == 1
    p = write(tmp_path / 'a', [row(origin={**observation, 'settled': 0})])
    result = reconcile_history(Reader(), ROOT.instance, 'group/tasks', 1, [2], ('human', 'bot'), [p], store=store)
    assert result['modern_store_counts_matched'] == 0
    assert 'observation_registre_divergente_ou_absente' in result['gaps']
    assert store.path.read_bytes() == before

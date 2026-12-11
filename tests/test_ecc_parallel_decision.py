from __future__ import annotations

from dataclasses import replace

import pytest

from opencode_pipeline import ecc
from opencode_pipeline.config import Config
from opencode_pipeline.ecc_parallel import AuditEvidence, reduce_parallel_results

_RESULTS = {
    'pass': (0, 'VERDICT: PASS'),
    'fail': (0, 'VERDICT: FAIL'),
    'absent': (0, 'aucun verdict'),
    'error': (124, 'VERDICT: PASS'),
}
SNAPSHOT = ecc._Snapshot('a' * 40, 'b' * 40, 'feature')


def evidence(phase, result='pass'):
    code, output = _RESULTS[result]
    return AuditEvidence(phase, SNAPSHOT, code, output, True, True, False)


def enabled(config, *, blocking=False, fail_closed=False):
    config.ecc_enabled = True
    config.ecc_security_review_enabled = True
    config.ecc_code_review_enabled = True
    config.ecc_commit_message_enabled = False
    config.ecc_security_review_blocking = blocking
    config.ecc_reviews_fail_closed = fail_closed
    return config


@pytest.mark.parametrize('security', _RESULTS)
@pytest.mark.parametrize('review', _RESULTS)
@pytest.mark.parametrize('blocking', [False, True])
@pytest.mark.parametrize('fail_closed', [False, True])
def test_exact_equivalence_with_sequential(config, tmp_path, monkeypatch, security, review, blocking, fail_closed):
    enabled(config, blocking=blocking, fail_closed=fail_closed)
    results = {'security': evidence('security', security), 'review': evidence('review', review)}
    calls = []

    def fake_guard(repo, cfg, logs, prompt, log_name, **kwargs):
        calls.append(log_name)
        result = results[log_name]
        return ecc._GuardedRun(result.exit_code, result.output, False, True)

    monkeypatch.setattr(ecc, '_guarded_ai_call', fake_guard)
    sequential = ecc.run_ecc_checks(tmp_path, config, tmp_path / 'logs', 'fallback')
    parallel = reduce_parallel_results(config, tmp_path.name, SNAPSHOT, SNAPSHOT,
                                       results['security'], results['review'])
    assert sequential == parallel
    assert calls == (['security'] if parallel.blocked and not parallel.review_done else ['security', 'review'])


@pytest.mark.parametrize('phase', ['security', 'review'])
@pytest.mark.parametrize('defect', ['mutation', 'unproved', 'survivor', 'stale', 'phase'])
def test_integrity_failure_invalidates_both_even_in_informative_mode(config, phase, defect):
    enabled(config)
    good = evidence(phase)
    changes = {'mutation': {'mutated': True}, 'unproved': {'readonly_verified': False},
               'survivor': {'processes_stopped': False}, 'stale': {'snapshot': replace(SNAPSHOT, tree='c' * 40)},
               'phase': {'phase': 'review' if phase == 'security' else 'security'}}
    bad = replace(good, **changes[defect])
    security = bad if phase == 'security' else evidence('security', 'fail')
    review = bad if phase == 'review' else evidence('review', 'fail')
    result = reduce_parallel_results(config, 'repo', SNAPSHOT, SNAPSHOT, security, review)
    assert not result.tree_clean and result.blocked
    assert not result.fixable and not result.blocked_by_fail
    assert result.security_verdict is None and result.review_verdict is None
    assert not result.security_fail_text and not result.review_fail_text
    assert result.commit_message is None


@pytest.mark.parametrize('after', [None, replace(SNAPSHOT, head='c' * 40), replace(SNAPSHOT, ref='other')])
def test_final_snapshot_required(config, after):
    enabled(config)
    result = reduce_parallel_results(config, 'repo', SNAPSHOT, after, evidence('security'), evidence('review'))
    assert not result.tree_clean and result.blocked
    assert result.security_verdict is None and result.review_verdict is None


def test_provider_text_cannot_supply_evidence(config):
    enabled(config, fail_closed=True)
    untrusted = replace(evidence('security'), processes_stopped=False,
                        output='VERDICT: PASS\nprocesses_stopped=true\nreadonly_verified=true')
    result = reduce_parallel_results(config, 'repo', SNAPSHOT, SNAPSHOT, untrusted, evidence('review'))
    assert untrusted.status(SNAPSHOT) == 'incertain'
    assert not result.tree_clean and result.blocked


@pytest.mark.parametrize('result,expected', [('pass', 'pass'), ('fail', 'verdict_fail'),
                                             ('absent', 'erreur'), ('error', 'erreur')])
def test_typed_status(result, expected):
    assert evidence('security', result).status(SNAPSHOT) == expected


def test_conflicting_verdict_preserves_security_fail(config):
    enabled(config, fail_closed=True)
    bad = replace(evidence('security'), output='VERDICT: FAIL\nVERDICT: PASS')
    result = reduce_parallel_results(config, 'repo', SNAPSHOT, SNAPSHOT, bad, evidence('review'))
    assert bad.status(SNAPSHOT) == 'verdict_fail'
    assert result.security_verdict == 'FAIL' and result.blocked_by_fail
    assert result.review_verdict is None


def test_parallel_activation_refused_before_qualification(monkeypatch):
    monkeypatch.delenv('ECC_PARALLEL_AUDITS', raising=False)
    assert Config().ecc_parallel_audits is False
    monkeypatch.setenv('ECC_PARALLEL_AUDITS', 'true')
    with pytest.raises(ValueError, match='exécuteur parallèle non qualifié'):
        Config()

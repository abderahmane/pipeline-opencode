"""Native public canary handoff, no Docker or network."""
import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from opencode_pipeline.v2_external_gateway import ProbeQuota, Route
from opencode_pipeline.v2_external_handoff import Handoff
from opencode_pipeline.v2_worktree_guard import pack_tree

CAMPAIGN = 'a' * 24
DEV = 'b' * 24
AUDIT = 'c' * 24
D = Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001, True)
A = Route('freellmapi', 'groq', 'openai/gpt-oss-120b', 'openai/gpt-oss-120b', 3001, True)


def setup(tmp_path):
    q = ProbeQuota(tmp_path / 'private', day=lambda: '2026-12-12')
    src = tmp_path / 'src'
    src.mkdir()
    (src / 'canary.txt').write_bytes(b'green')
    (src / 'canary.txt').chmod(0o644)
    return q, pack_tree(src)[0]


def sealed(q, rid, route, role, calls=3):
    q.start_native_run(rid, route, role)
    for _ in range(calls):
        slot = q.reserve(route, native=True, run_id=rid, role=role)
        q.finish(slot, {'status': 'SYNTHETIC_PASS', 'http': 200, 'usage': {'total_tokens': 4}}, native=True)
    q.seal_native_run(rid, route, role, calls)


def test_persistent_handoff_and_shared_ceiling(tmp_path):
    q, raw = setup(tmp_path)
    h = Handoff(q, CAMPAIGN)
    assert h.claim(DEV, D, 'developer') is None
    sealed(q, DEV, D, 'developer')
    assert h.complete(DEV, D, 'developer', raw)['status'] == 'DEVELOPER_VERIFIED'
    q = ProbeQuota(tmp_path / 'private', day=lambda: '2026-12-12')
    h = Handoff(q, CAMPAIGN)
    assert h.claim(AUDIT, A, 'auditor') == raw
    sealed(q, AUDIT, A, 'auditor')
    row = h.complete(AUDIT, A, 'auditor', raw, audit_input=raw)
    assert row['status'] == 'HANDOFF_VERIFIED'
    assert row['developer_export_sha256'] == hashlib.sha256(raw).hexdigest()
    assert row['audit_input_sha256'] == row['developer_export_sha256']
    assert row['audit_independence_proven'] is False
    assert q.summary(A)['attempts'] == 6
    # Six prior calls remain charged after reopening the persistent ledger.
    for remaining in range(993, -1, -1):
        assert q.reserve(A, native=True).remaining == remaining
    with pytest.raises(ValueError, match='exhausted'):
        q.reserve(A, native=True)
    with pytest.raises(ValueError, match='handoff'):
        h.claim('d' * 24, A, 'auditor')


def test_refuse_audit_without_developer(tmp_path):
    q, _ = setup(tmp_path)
    with pytest.raises(ValueError, match='handoff'):
        Handoff(q, CAMPAIGN).claim(AUDIT, A, 'auditor')


@pytest.mark.parametrize('route,role', [(D, 'auditor'), (A, 'developer'), (D, 'orchestrator')])
def test_distinct_pinned_models(tmp_path, route, role):
    q, _ = setup(tmp_path)
    with pytest.raises(ValueError, match='handoff'):
        Handoff(q, CAMPAIGN).claim(DEV, route, role)


def test_no_unsealed_result_or_replay(tmp_path):
    q, raw = setup(tmp_path)
    h = Handoff(q, CAMPAIGN)
    h.claim(DEV, D, 'developer')
    with pytest.raises(ValueError, match='handoff'):
        h.complete(DEV, D, 'developer', raw)
    with pytest.raises(ValueError, match='handoff'):
        h.claim(DEV, D, 'developer')


def test_refuse_mutated_handoff(tmp_path):
    q, raw = setup(tmp_path)
    h = Handoff(q, CAMPAIGN)
    h.claim(DEV, D, 'developer')
    sealed(q, DEV, D, 'developer')
    h.complete(DEV, D, 'developer', raw)
    with sqlite3.connect(q.path) as db:
        db.execute('UPDATE pilot_handoffs SET export_sha256=?', ('0' * 64,))
    with pytest.raises(ValueError, match='handoff'):
        h.claim(AUDIT, A, 'auditor')


def test_claim_is_atomic(tmp_path):
    q, _ = setup(tmp_path)
    h = Handoff(q, CAMPAIGN)

    def claim(i):
        try:
            h.claim(f'{i:024x}', D, 'developer')
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(claim, range(4))) == 1


def test_wrong_audit_input_cannot_seal(tmp_path):
    q, raw = setup(tmp_path)
    h = Handoff(q, CAMPAIGN)
    h.claim(DEV, D, 'developer')
    sealed(q, DEV, D, 'developer')
    h.complete(DEV, D, 'developer', raw)
    h.claim(AUDIT, A, 'auditor')
    sealed(q, AUDIT, A, 'auditor')
    for wrong in (None, b'other'):
        with pytest.raises(ValueError, match='handoff'):
            h.complete(AUDIT, A, 'auditor', raw, audit_input=wrong)
    assert h.complete(AUDIT, A, 'auditor', raw, audit_input=raw)['status'] == 'HANDOFF_VERIFIED'


@pytest.mark.parametrize('role', ['developer', 'auditor'])
def test_hosted_and_fixture_cannot_claim(tmp_path, monkeypatch, role):
    from scripts.v2_external_live import run

    for fixture in (False, True):
        monkeypatch.setenv('GITHUB_ACTIONS', 'true' if not fixture else 'false')
        with pytest.raises(ValueError, match='trusted-host'):
            run(D if role == 'developer' else A, 'fake', tmp_path / 'output', confirmed=True,
                fixture=fixture, pilot_role=role, campaign_id=CAMPAIGN)
    assert not (tmp_path / 'output').exists()


def test_actual_runner_stages_exact_developer_archive(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    from unittest.mock import Mock

    from scripts import v2_external_live as runner
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, runner)

    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    q = ProbeQuota(tmp_path / '.opencode-v2-gateway-probes')
    _, raw = setup(tmp_path)
    h = Handoff(q, CAMPAIGN)
    h.claim(DEV, D, 'developer')
    sealed(q, DEV, D, 'developer')
    h.complete(DEV, D, 'developer', raw)
    monkeypatch.setattr(runner, 'catalog', Mock(return_value={'status': 'LISTED'}))
    monkeypatch.setattr(runner, 'Docker', Mock())
    monkeypatch.setattr(runner.prep, 'historical', Mock(return_value=({'scanner_sha256': 'a' * 64}, {}, {})))
    monkeypatch.setattr(runner.prep, 'restore_pinned', Mock(return_value={'ecc': 'e', 'helper': 'h'}))
    monkeypatch.setattr(runner.prep, 'copy_scanner', Mock())
    scan = Mock(return_value={'status': 'PASS'})
    monkeypatch.setattr(runner, 'scan_archive', scan)
    journal = Mock(side_effect=ValueError('stop-before-Docker'))
    monkeypatch.setattr(runner, 'RunJournal', journal)
    old = os.umask(0o022)
    try:
        report = runner.run(A, 'fake', tmp_path / 'output', confirmed=True, pilot_role='auditor', campaign_id=CAMPAIGN)
    finally:
        os.umask(old)
    assert report['status'] == 'BLOCKED' and report['failed_stage'] == 'native-session'
    assert scan.call_args.args[0] == raw
    journal.assert_called_once()
    with pytest.raises(ValueError, match='handoff'):
        h.claim('d' * 24, A, 'auditor')


@pytest.mark.parametrize('args,hosted', [(['--trusted-local-host', '--campaign-id', CAMPAIGN], 'true'),
    (['--campaign-id', CAMPAIGN], 'true'), (['--trusted-local-host'], 'false'), ([], 'false')])
def test_sidecar_refuses_implicit_or_hosted_handoff(tmp_path, monkeypatch, args, hosted):
    import sys
    from unittest.mock import Mock

    from scripts import v2_gateway_sidecar as sidecar

    monkeypatch.setenv('GITHUB_ACTIONS', hosted)
    monkeypatch.setattr(sys, 'argv', ['sidecar', 'freellmapi', '--out', str(tmp_path / 'out'),
                                     '--confirm-isolated-free-account', *args])
    docker = Mock()
    monkeypatch.setattr(sidecar, 'Docker', docker)
    with pytest.raises(SystemExit) as err:
        sidecar.main()
    assert err.value.code == 2
    docker.assert_not_called()

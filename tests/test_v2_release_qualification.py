"""Final release qualification contracts; no Docker or model calls."""
import json
from unittest.mock import Mock

import pytest

from scripts import v2_release_qualification as q

TREE = 'b' * 40
SOURCE = {'commit': 'a' * 40, 'tree': TREE}
RUNTIME = {'summary_sha256': 'd' * 64, 'lock': 'e' * 64}


@pytest.fixture
def local(tmp_path, monkeypatch):
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, q)
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    monkeypatch.setattr(q.qualified, 'load', Mock(return_value=Mock(identity=RUNTIME)))
    monkeypatch.setattr(q, 'Docker', Mock())
    monkeypatch.setattr(q, 'source_identity', Mock(return_value=SOURCE.copy()))
    monkeypatch.setattr(q, 'verify_campaign', Mock(return_value={'status': 'PASS', 'stages': 7}))
    monkeypatch.setattr(q, 'live_run', Mock(return_value={'status': 'LIVE_STAGED_PUBLIC_CYCLE_PASS'}))
    return tmp_path / 'out'


def test_final_qualification_remains_pilot(local):
    result = q.run(local, TREE, confirmed=True, qualification=q.qualified.Qualification(local.parent, 'd' * 64))
    assert result['status'] == 'FINAL_PUBLIC_PILOT_PASS'
    assert result['source'] == SOURCE
    assert result['production_ready'] is False
    assert result['live_admission'] is False
    assert result['pilot_only'] is True
    assert result['gitlab_issue_qualified'] is False
    assert result['native_delegation_qualified'] is False
    assert result['audit_independence_proven'] is False
    assert result['cross_runner_proven'] is False
    q.live_run.assert_called_once_with(local / 'cycle', confirmed=True, native_ecc=True,
                                       qualification=q.qualified.Qualification(local.parent, 'd' * 64))
    assert json.loads((local / 'summary.json').read_text()) == result


@pytest.mark.parametrize(('reason', 'expected'), [
    ('authorization', 'release-preflight'),
    ('source', 'release-source-tree'),
    ('hosted-context', 'github-live-context'),
    ('hosted-missing-directory', 'github-live-permit-missing'),
    ('hosted-missing-receipt', 'github-live-permit-missing'),
])
def test_preflight_refuses_before_model(local, monkeypatch, reason, expected):
    if reason.startswith('hosted-'):
        # Reproduce a real manual dispatch, independently of the enclosing CI.
        # Never read or write the runner's actual permit directory.
        env = {
            'GITHUB_ACTIONS': 'true',
            'RUNNER_ENVIRONMENT': 'github-hosted',
            'GITHUB_EVENT_NAME': 'push' if reason == 'hosted-context' else 'workflow_dispatch',
            'GITHUB_REPOSITORY': 'owner/repo',
            'GITHUB_REF': q.hosted_live.BRANCH,
            'GITHUB_WORKFLOW_REF': 'owner/repo/.github/workflows/quality-v2-maintenance.yml@' + q.hosted_live.BRANCH,
            'GITHUB_SHA': SOURCE['commit'],
            'GITHUB_RUN_ID': '123',
            'GITHUB_RUN_ATTEMPT': '1',
            'RUNNER_TEMP': str(local.parent),
        }
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        permit = local.parent / 'v2-live-permit'
        if reason == 'hosted-missing-receipt':
            permit.mkdir(mode=0o700)
    with pytest.raises(ValueError, match=expected):
        q.run(local, 'c' * 40 if reason == 'source' else TREE, confirmed=reason != 'authorization')
    q.live_run.assert_not_called()
    q.qualified.load.assert_not_called()
    assert not local.exists()
    assert not (local.parent / 'v2-live-permit' / 'started').exists()


def test_blocked_cycle_cannot_pass(local):
    q.live_run.return_value = {'status': 'BLOCKED'}
    result = q.run(local, TREE, confirmed=True, qualification=q.qualified.Qualification(local.parent, 'd' * 64))
    assert result['status'] == 'BLOCKED'
    q.verify_campaign.assert_not_called()


def test_source_change_blocks(local):
    q.source_identity.side_effect = [SOURCE, {'commit': 'a' * 40, 'tree': 'c' * 40}]
    assert q.run(local, TREE, confirmed=True, qualification=q.qualified.Qualification(local.parent, 'd' * 64))['status'] == 'BLOCKED'


def test_missing_sealed_evidence_blocks_without_secret(local):
    q.verify_campaign.side_effect = ValueError('do not publish private contents')
    result = q.run(local, TREE, confirmed=True, qualification=q.qualified.Qualification(local.parent, 'd' * 64))
    assert result['status'] == 'BLOCKED'
    assert 'do not publish' not in (local / 'summary.json').read_text()


def test_refuse_existing_directory(local):
    local.mkdir()
    with pytest.raises(ValueError):
        q.run(local, TREE, confirmed=True, qualification=q.qualified.Qualification(local.parent, 'd' * 64))
    q.live_run.assert_not_called()


@pytest.fixture(params=['local', 'hosted'])
def sealed(tmp_path, monkeypatch, request):
    import hashlib

    from opencode_pipeline.v2_external_gateway import ProbeQuota, Route
    from opencode_pipeline.v2_ledger import digest
    from opencode_pipeline.v2_live_cycle import STAGES, Campaign, stage_spec
    from opencode_pipeline.v2_live_ecc import command_for, stage_evidence
    from opencode_pipeline.v2_worktree_guard import pack_tree

    monkeypatch.setenv('HOME', str(tmp_path))
    quota_dir = tmp_path / '.opencode-v2-gateway-probes'
    if request.param == 'hosted':
        monkeypatch.setenv('GITHUB_ACTIONS', 'true')
        permit = {'metadata': {'day': '2026-12-12', 'budget': 7,
                               'days': ['2026-12-12', '2026-12-13']}}
        monkeypatch.setattr(q.hosted_live, 'require', Mock(return_value=permit))
        quota = q.hosted_live.campaign_quota(quota_dir)
    else:
        monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
        quota = ProbeQuota(quota_dir)
    cid = 'a' * 24
    campaign = Campaign(quota, cid)
    out = tmp_path / 'cycle'
    src = tmp_path / 'src'
    src.mkdir()

    def archive(text):
        path = src / 'canary.txt'
        path.write_text(text)
        path.chmod(0o644)
        return pack_tree(src)[0]

    commands = {}
    previous = None
    for i, stage in enumerate(STAGES):
        spec = stage_spec(stage)
        route = Route('freellmapi', 'groq', spec.model, spec.model, 3001, True)
        rid = f'{i:024x}'
        raw = archive(spec.before) if previous is None else previous
        campaign.claim(stage, rid, route, raw)
        quota.start_native_run(rid, route, spec.role)
        slot = quota.reserve(route, native=True, run_id=rid, role=spec.role)
        quota.finish(slot, {'status': 'SYNTHETIC_PASS', 'http': 200,
                            'usage': {'total_tokens': 4}}, native=True)
        quota.seal_native_run(rid, route, spec.role, 1)
        output = archive(spec.after)
        session = {'status': 'PASS', 'independent_reader': True, 'sessions': 1, 'tools': 1,
                   'cycle_stage': stage, 'model_result_sha256': digest(spec.expected) if spec.expected else None}
        name = command_for(stage)
        if name:
            session['ecc_command'] = {'name': name, 'status': 'PASS', 'scope': 'independent-root-user-message',
                                      'expanded_sha256': 'f' * 64}
        row = {'status': 'SYNTHETIC_NATIVE_PASS', 'cycle_id': cid, 'cycle_stage': stage,
               'transport_mode': 'LIVE_SYNTHETIC', 'pilot_only': True, 'production_ready': False,
               'live_admission': False, 'published': False, 'route': route.identity,
               'export_sha256': hashlib.sha256(output).hexdigest(), 'native_session': session,
               'qualified_runtime': RUNTIME}
        evidence = json.dumps(row).encode()
        folder = out / stage / rid
        folder.mkdir(parents=True)
        (folder / 'evidence.json').write_bytes(evidence)
        campaign.complete(stage, rid, route, output, session=session,
                          evidence_sha256=hashlib.sha256(evidence).hexdigest())
        if name:
            commands[stage] = stage_evidence(out, stage, campaign.summary()['stages'][stage])
        previous = output
    report = campaign.summary()
    report.update(failed_stage=None, native_ecc_stage_commands=commands,
                  native_ecc_stage_commands_observed=True, qualified_runtime=RUNTIME)
    return out, report


def test_reconciles_real_local_database_and_all_seven_proof_files(sealed):
    out, report = sealed
    result = q.verify_campaign(out, report, RUNTIME)
    assert result['status'] == 'PASS'
    assert result['stages'] == result['local_attempts'] == 7
    assert result['native_command_witnesses'] == 6


@pytest.mark.parametrize(('mutation', 'reason'), [
    ('report', 'release-campaign-receipts'),
    ('plan-file', 'release-evidence-digest'),
    ('audit-file', 'release-evidence-digest'),
    ('commands', 'release-command-evidence'),
    ('missing-file', 'release-evidence-file'),
])
def test_rejects_tampered_proofs(sealed, mutation, reason):
    out, report = sealed
    if mutation == 'report':
        report['production_ready'] = True
    elif mutation == 'commands':
        report['native_ecc_stage_commands'].pop('audit')
    else:
        stage = 'plan' if mutation == 'plan-file' else 'audit'
        path = out / stage / report['stages'][stage]['run_id'] / 'evidence.json'
        if mutation == 'missing-file':
            path.unlink()
        else:
            path.write_text('{}')
    with pytest.raises(ValueError, match=reason):
        q.verify_campaign(out, report, RUNTIME)


def test_final_qualification_requires_current_resources(local):
    with pytest.raises(ValueError, match='release-qualified-resources-required'):
        q.run(local, TREE, confirmed=True)
    q.live_run.assert_not_called()


def test_final_verifier_rejects_other_qualification(sealed):
    out, report = sealed
    with pytest.raises(ValueError, match='release-campaign-receipts'):
        q.verify_campaign(out, report, {'lock': 'different'})


def test_public_delivery_uses_sealed_export(sealed):
    out, report = sealed
    target = out.parent / 'delivery'
    target.mkdir()
    proof = q.deliver_public_canary(target, report)
    assert proof['export_sha256'] == report['stages']['reaudit']['export_sha256']
    assert (target / 'canary.txt').read_text() == q.stage_spec('reaudit').after
    assert (target / 'canary.patch').read_text().startswith('--- a/canary.txt')


def test_hosted_release_binds_reservation_to_source(local, monkeypatch):
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    permit = {'metadata': {**SOURCE, 'budget': 50}}
    q.verify_campaign.return_value = {'status': 'PASS', 'stages': 7, 'local_attempts': 30}
    monkeypatch.setattr(q.hosted_live, 'begin', Mock(return_value=permit))
    monkeypatch.setattr(q.hosted_live, 'require', Mock(return_value=permit))
    monkeypatch.setattr(q, 'deliver_public_canary', Mock(return_value={'scope': 'public'}))
    report = q.run(local, TREE, confirmed=True, qualification=q.qualified.Qualification(local.parent, 'd' * 64))
    assert report['status'] == 'FINAL_PUBLIC_PILOT_PASS'
    assert report['github_reservation'] == permit
    assert report['pilot_only'] is True
    assert report['native_delegation_qualified'] is False
    assert report['cross_runner_proven'] is False


def test_hosted_release_refuses_over_budget(local, monkeypatch):
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    permit = {'metadata': {**SOURCE, 'budget': 50}}
    q.verify_campaign.return_value = {'status': 'PASS', 'stages': 7, 'local_attempts': 51}
    monkeypatch.setattr(q.hosted_live, 'begin', Mock(return_value=permit))
    monkeypatch.setattr(q.hosted_live, 'require', Mock(return_value=permit))
    deliver = Mock()
    monkeypatch.setattr(q, 'deliver_public_canary', deliver)
    report = q.run(local, TREE, confirmed=True, qualification=q.qualified.Qualification(local.parent, 'd' * 64))
    assert report['status'] == 'BLOCKED'
    assert report['failed_step'] == 'reconcile-evidence'
    deliver.assert_not_called()


def test_hosted_verifier_and_delivery_refuse_missing_permit(sealed, monkeypatch):
    out, report = sealed
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setattr(q.hosted_live, 'require', Mock(side_effect=ValueError('github-live-permit-started')))
    with pytest.raises(ValueError, match='github-live-permit-started'):
        q.verify_campaign(out, report, RUNTIME)
    with pytest.raises(ValueError, match='github-live-permit-started'):
        q.deliver_public_canary(out, report)
    assert not (out / 'canary.txt').exists()
    assert not (out / 'canary.patch').exists()

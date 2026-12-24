"""Current resource evidence must be bound to the actual LIVE image IDs."""
import json
import os
import shutil
from unittest.mock import Mock

import pytest

from opencode_pipeline.v2_confinement import seccomp_digest
from opencode_pipeline.v2_image_lock import digest, load_lock, sha
from scripts import v2_qualified_runtime as q
from scripts.v2_ecc_evidence import import_proof


def test_runtime_imports_validators_from_their_defining_modules():
    assert q.load_lock is load_lock
    assert q.import_proof is import_proof


@pytest.fixture
def qualified(tmp_path, monkeypatch):
    root = tmp_path / 'qualification'
    root.mkdir(mode=0o700)
    resources = root / 'resources'
    resources.mkdir(mode=0o700)
    ids = {role: 'sha256:' + str(i + 1) * 64 for i, role in enumerate(('agent', 'helper', 'test', 'gateway', 'proxy'))}
    scanner = resources / 'gitleaks'
    scanner.write_bytes(b'test scanner')
    scanner.chmod(0o500)
    pinned = sha(scanner)
    tree = 'a' * 40
    policy = q.policy_key()
    monkeypatch.setattr(q.install, 'clean_commit', lambda: 'c' * 40)
    monkeypatch.setattr(q.install, 'git', lambda *args: '' if args[0] == 'status' else tree)
    monkeypatch.setattr(q.prep, 'historical', lambda: ({'scanner_sha256': pinned}, {}, {}))
    monkeypatch.setattr(q, 'import_proof', Mock())
    monkeypatch.setattr(q.install, 'image_id', Mock(side_effect=lambda docker, ref: ref))

    def write(name, row):
        (resources / name).write_text(json.dumps(row))

    for role, image in ids.items():
        write(role + '-image.json', {'image': image, 'review': {'unresolved': 0}, 'smoke': {'status': 'PASS'}})
    write('registry.json', ids)
    write('build.json', {'schema': 'v2-actions-derived-build/1', 'source_policy': policy, 'images': ids})
    shutil.copyfile(q.prep.OLD / 'seccomp.json', resources / 'seccomp.json')
    for name in ('provider.json', 'ecc-joint-evidence.zip', 'ecc-source.zip'):
        (resources / name).write_text('fixture')
    lock = {'schema': 'r10-image-lock/1', 'status': 'QUALIFIED', 'policy_key': policy, 'scanner_sha256': pinned,
            'seccomp_sha256': seccomp_digest(json.loads((resources / 'seccomp.json').read_text())),
            'review_sha256': sha(q.prep.REVIEW),
            'build_sha256': sha(resources / 'build.json'),
            'images': {r: {'image_id': ids[r], 'report_sha256': sha(resources / (r + '-image.json')),
                           'status': 'PASS', 'unresolved': 0}
                       for r in ('agent', 'helper', 'test', 'gateway')}}
    lock['content_key'] = digest(lock)
    write('agent-image.lock.json', lock)
    write('prepared.json', {'status': 'PASS', 'lock': lock['content_key'], 'production_ready': False,
                            'provider_called': False, 'ecc_evidence_sha256': sha(resources / 'ecc-joint-evidence.zip'),
                            'proxy_report_sha256': sha(resources / 'proxy-image.json')})
    summary = {'schema': 'v2-final-resource-qualification/1', 'status': 'PASS_SYNTHETIC',
               'scope': 'synthetic-resource-qualification', 'profile': 'python-unittest',
               'production_ready': False, 'provider_called': False, 'published': False, 'pilot_only': True,
               'full_native_live_qualified': False, 'source': {'tree': tree, 'policy_key': policy},
               'lock': lock['content_key'], 'native_packaged_smoke': {'status': 'PASS_R105_PACKAGED_OFFLINE'},
               'ecc_catalog_tests': {'status': 'PASS', 'tests': 5,
                                     'source_sha256': sha(resources / 'ecc-source.zip')},
               'evidence_sha256': {name: sha(resources / name) for name in q.EVIDENCE_FILES}}

    def seal():
        path = root / 'summary.json'
        path.write_text(json.dumps(summary))
        return q.Qualification(root, sha(path))

    return root, resources, ids, summary, seal


def test_qualified_runtime_consumes_current_images_and_proof(qualified):
    root, resources, ids, summary, seal = qualified
    spec = seal()
    result = q.load(spec, Mock())
    assert result.images == ids
    assert result.seccomp == resources / 'seccomp.json'
    assert result.scanner == resources / 'gitleaks'
    assert result.ecc_source == resources / 'ecc-source.zip'
    assert result.identity == {'summary_sha256': spec.summary_sha256, 'lock': summary['lock'],
                               'policy_key': summary['source']['policy_key'], 'images': ids}
    q.import_proof.assert_called_once()
    assert q.install.image_id.call_count == 5
    assert root.is_dir()


@pytest.mark.parametrize('mutation', ['tree', 'policy', 'status', 'flags', 'missing', 'digest', 'symlink',
                                      'registry', 'image', 'summary-pin', 'directory-mode', 'scanner', 'proxy', 'lock-policy', 'dirty'])
def test_fail_closed(qualified, mutation, monkeypatch):
    root, resources, ids, summary, seal = qualified
    spec = seal()
    if mutation == 'tree':
        summary['source']['tree'] = 'd' * 40
    elif mutation == 'dirty':
        monkeypatch.setattr(q.install, 'git', lambda *args: '?? untracked' if args[0] == 'status' else 'a' * 40)
    elif mutation == 'policy':
        summary['source']['policy_key'] = 'd' * 64
    elif mutation == 'status':
        summary['status'] = 'BLOCKED'
    elif mutation == 'flags':
        summary['provider_called'] = True
    elif mutation == 'missing':
        (resources / 'helper-image.json').unlink()
    elif mutation == 'digest':
        (resources / 'agent-image.json').write_text('{}')
    elif mutation == 'symlink':
        original = resources / 'agent-image.json'
        moved = resources / 'moved.json'
        original.rename(moved)
        original.symlink_to(moved)
    elif mutation == 'registry':
        (resources / 'registry.json').write_text(json.dumps(ids | {'agent': ids['helper']}))
        summary['evidence_sha256']['registry.json'] = sha(resources / 'registry.json')
    elif mutation == 'image':
        q.install.image_id.side_effect = None
        q.install.image_id.return_value = 'sha256:' + '9' * 64
    elif mutation == 'summary-pin':
        (root / 'summary.json').write_text('{}')
    elif mutation == 'directory-mode':
        os.chmod(root, 0o755)
    elif mutation == 'scanner':
        (resources / 'gitleaks').chmod(0o700)
        (resources / 'gitleaks').write_bytes(b'wrong')
    elif mutation == 'lock-policy':
        path = resources / 'agent-image.lock.json'
        lock = json.loads(path.read_text())
        lock['policy_key'] = 'd' * 64
        lock['content_key'] = digest({k: v for k, v in lock.items() if k != 'content_key'})
        path.write_text(json.dumps(lock))
        summary['lock'] = lock['content_key']
        summary['evidence_sha256']['agent-image.lock.json'] = sha(path)
    elif mutation == 'proxy':
        (resources / 'proxy-image.json').write_text('{}')
        summary['evidence_sha256']['proxy-image.json'] = sha(resources / 'proxy-image.json')
    if mutation != 'summary-pin':
        spec = seal()
    with pytest.raises((ValueError, OSError)):
        q.load(spec, Mock())


def test_cycle_runtime_uses_qualified_helper_and_never_restores_historical(qualified, tmp_path, monkeypatch):
    from opencode_pipeline.v2_external_gateway import Route
    from scripts import v2_external_live as runner
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, runner)

    _, resources, ids, _, seal = qualified
    spec = seal()
    actual = q.load(spec, Mock())
    monkeypatch.setattr(runner.qualified, 'load', Mock(return_value=actual))
    monkeypatch.setattr(runner, 'Docker', Mock())
    monkeypatch.setattr(runner.prep, 'restore_pinned', Mock(side_effect=AssertionError('historical fallback')))
    monkeypatch.setattr(runner, 'catalog', Mock(return_value={'status': 'LISTED'}))
    # Keep the actual private host quota: the LIVE controller now also
    # initializes a rolling pacing ledger there, before mounting any source.
    campaign = Mock()
    campaign.claim.side_effect = lambda stage, rid, route, raw: raw
    monkeypatch.setattr(runner, 'Campaign', Mock(return_value=campaign))
    monkeypatch.setattr(runner, 'scan_archive', Mock(return_value={'status': 'PASS'}))
    journal = Mock()
    journal.return_value.__enter__ = Mock(return_value=Mock())
    journal.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(runner, 'RunJournal', journal)
    monkeypatch.setattr(runner, 'WorkVolume', Mock(side_effect=ValueError('stop-before-Docker')))
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    route = Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001, True)
    mask = os.umask(0o022)
    try:
        report = runner.run(route, 'fake', tmp_path / 'live', confirmed=True, pilot_role='orchestrator',
                            cycle_id='a' * 24, cycle_stage='plan', qualification=spec)
    finally:
        os.umask(mask)
    assert report['status'] == 'BLOCKED'
    assert report['qualified_runtime'] == actual.identity
    assert runner.WorkVolume.call_args.args[2:4] == (ids['helper'], resources / 'seccomp.json')
    assert (tmp_path / '.opencode-v2-gateway-probes' / 'gateway-quota.sqlite3').is_file()
    runner.prep.restore_pinned.assert_not_called()


def test_missing_qualification_prevents_native_catalog(tmp_path, monkeypatch):
    from opencode_pipeline.v2_external_gateway import Route
    from scripts import v2_external_live as runner

    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    monkeypatch.setattr(runner, 'catalog', Mock())
    route = Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001, True)
    with pytest.raises(ValueError, match='live-cycle-qualified-resources-required'):
        runner.run(route, 'fake', tmp_path / 'out', confirmed=True, pilot_role='orchestrator',
                   cycle_id='a' * 24, cycle_stage='plan')
    runner.catalog.assert_not_called()

"""Offline tests for cache identity, inventory and corruption handling."""
import json
from pathlib import Path

from opencode_pipeline.v2_image_lock import sha
from scripts import v2_actions_cache as cache


def test_identity_changes_only_with_relevant_inputs(monkeypatch, tmp_path):
    manifests = {'package.json': b'package', 'package-lock.json': b'lock'}
    monkeypatch.setattr(cache, 'git', lambda source, op, ref, **kw: manifests[ref.split(':', 1)[1]])
    files = dict.fromkeys(manifests)
    def key(commit='a'*40, url='https://example.org/v1', profile='node'):
        return cache.cache_key(profile, 'opencode', url, tmp_path, commit, files)
    first = key()
    assert first == key(commit='b'*40)
    assert first != key(url='https://other.org/v1')
    assert first != key(profile='node-native')
    monkeypatch.setenv('V2_NPM_METADATA_QUARANTINE', 'false')
    assert first != key()
    monkeypatch.delenv('V2_NPM_METADATA_QUARANTINE')
    monkeypatch.setenv('V2_PUBLIC_FINGERPRINT_REVIEW', 'false')
    assert first != key()
    monkeypatch.delenv('V2_PUBLIC_FINGERPRINT_REVIEW')
    assert first == key()
    manifests['package-lock.json'] += b'changed'
    assert first != key()


def test_copy_only_qualified_allowlist(tmp_path):
    src = tmp_path / 'resources'
    src.mkdir()
    for name in cache.FILES:
        p = src / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(name)
    (src / 'provider.key').write_text('never-cache')
    (src / 'build-contexts/target.tar').write_text('never-cache')
    dest = tmp_path / 'copy'
    cache.copy_resources(src, dest)
    assert {p.relative_to(dest).as_posix() for p in dest.rglob('*') if p.is_file()} == set(cache.FILES)
    assert (dest / 'gitleaks').stat().st_mode & 0o777 == 0o500


def test_corrupt_cache_falls_back_without_docker(monkeypatch, tmp_path):
    root = tmp_path / 'cache'
    entry = root / ('a'*64)
    entry.mkdir(parents=True)
    (entry / 'receipt.json').write_text(json.dumps({'key': 'a'*64, 'files': {}}))
    monkeypatch.setattr(cache, 'Docker', lambda: (_ for _ in ()).throw(AssertionError('no docker')))
    dest = tmp_path / 'resources'
    assert cache.restore(root, 'a'*64, dest) is None
    assert not dest.exists()


def test_save_restore_only_admitted_resources(monkeypatch, tmp_path):
    from scripts import v2_actions, v2_ecc_evidence
    from scripts.ecc_v2_port import real_guidance
    root = tmp_path / 'cache'
    resources = tmp_path / 'resources'
    resources.mkdir()
    refs = {role: 'sha256:' + str(i)*64 for i, role in enumerate((*cache.ROLES, 'proxy'), 1)}
    for name in cache.FILES:
        p = resources / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(name)
    marker = {'lock': 'b'*64, 'ecc_evidence_sha256': sha(resources/'ecc-joint-evidence.zip')}
    (resources / 'prepared.json').write_text(json.dumps(marker))
    commands = []
    class FakeDocker:
        def command(self, *args, **kw):
            commands.append(args[0])
            if args[0]=='save':
                Path(args[2]).write_bytes(b'fixture-image-archive')
        def image(self, image):
            assert image in refs.values()
    monkeypatch.setattr(cache, 'Docker', FakeDocker)
    monkeypatch.setattr(v2_actions, 'admitted_resources', lambda dest, **kw: ({'content_key': marker['lock']}, dest/'gitleaks', refs, {}))
    monkeypatch.setattr(v2_ecc_evidence, 'import_proof', lambda *a, **kw: None)
    monkeypatch.setattr(real_guidance, 'guidance', lambda *a: None)
    cache.save(root, 'a'*64, resources, refs)
    assert cache.restore(root, 'a'*64, tmp_path/'restored') == marker
    assert commands == ['save', 'load']
    (root / ('a'*64) / 'images.tar').write_bytes(b'changed')
    assert cache.restore(root, 'a'*64, tmp_path/'bad') is None
    assert commands == ['save', 'load']

import gzip
import hashlib
import io
import json
import subprocess
import tarfile

import pytest

from opencode_pipeline import v2_staging
from scripts import v2_image_scan


def tar_bytes(entries):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def make_image(path, layers, *, compress=False, corrupt=False, extra=()):
    raw_layers = [tar_bytes(entries) for entries in layers]
    config = json.dumps({'rootfs': {'type': 'layers', 'diff_ids': [
        'sha256:'+hashlib.sha256(raw).hexdigest() for raw in raw_layers]}}).encode()
    names = [f'layer{i}.tar' for i in range(len(layers))]
    manifest = json.dumps([{'Config': 'config.json', 'Layers': names}]).encode()
    stored = [gzip.compress(raw) if compress else raw for raw in raw_layers]
    if corrupt:
        stored[0] = tar_bytes([('different.txt', b'other')])
    path.write_bytes(tar_bytes([('manifest.json', manifest), ('config.json', config),
                                *zip(names, stored, strict=True), *extra]))
    return 'sha256:'+hashlib.sha256(config).hexdigest()


@pytest.fixture
def scanner(tmp_path, monkeypatch):
    path = tmp_path/'scanner'
    path.write_text('scanner fixture')
    path.chmod(0o700)
    seen = []

    def run(cmd, **kwargs):
        from pathlib import Path

        data = [p.read_bytes() for p in Path(cmd[-1]).iterdir()]
        seen.extend(data)
        findings = [{'Secret': 'NOT_FOR_REPORT'}] if any(b'SYNTHETIC_CANARY' in b for b in data) else []
        Path(cmd[cmd.index('--report-path')+1]).write_text(json.dumps(findings))
        assert '--max-target-megabytes' in cmd
        return subprocess.CompletedProcess(cmd, 3 if findings else 0)

    monkeypatch.setattr(v2_staging.subprocess, 'run', run)
    return path, hashlib.sha256(path.read_bytes()).hexdigest(), seen


@pytest.mark.parametrize('compress', [False, True])
def test_all_layers(tmp_path, scanner, compress):
    path = tmp_path/'image.tar'
    image = make_image(path, [[('data/old.txt', b'old')], [('data/.wh.old.txt', b''), ('data/new.txt', b'new')]], compress=compress)
    report = v2_image_scan.image_scan(path, image, *scanner[:2])
    assert report['status'] == 'PASS' and len(report['layers']) == 2
    assert b'old' in scanner[2] and b'new' in scanner[2]
    assert report['secret_absence_proved'] is False and report['qualified'] is False


def test_deleted_secret_detected(tmp_path, scanner):
    path = tmp_path/'image.tar'
    image = make_image(path, [[('file.txt', b'SYNTHETIC_CANARY')], [(' .wh.file.txt', b'')]])
    report = v2_image_scan.image_scan(path, image, *scanner[:2])
    assert report['status'] == 'VIOLATION'
    assert 'NOT_FOR_REPORT' not in json.dumps(report)


@pytest.mark.parametrize('case', ['wrong-id', 'wrong-layer', 'duplicate', 'traversal', 'sensitive-name', 'oversize'])
def test_refuse(tmp_path, scanner, monkeypatch, case):
    path = tmp_path/'image.tar'
    entries = [('ordinary.txt', b'ok')]
    extra = ()
    if case == 'traversal':
        entries = [('../bad', b'x')]
    if case == 'sensitive-name':
        entries = [('directory/.ENV', b'x')]
    if case == 'duplicate':
        extra = [('manifest.json', b'other')]
    if case == 'oversize':
        monkeypatch.setattr(v2_image_scan, 'MAX_FILE', 1)
    image = make_image(path, [entries], corrupt=case == 'wrong-layer', extra=extra)
    if case == 'wrong-id':
        image = 'sha256:'+'0'*64
    report = v2_image_scan.image_scan(path, image, *scanner[:2])
    assert report['status'] == 'INCONCLUSIVE'


def test_diagnostics_scan_all_layers_and_never_return_secret(tmp_path, scanner, monkeypatch):
    from pathlib import Path

    def run(cmd, **kwargs):
        blobs = Path(cmd[-1])
        rows = []
        for p in blobs.iterdir():
            if b'SYNTHETIC_CANARY' in p.read_bytes():
                rows.append({'File': str(p), 'RuleID': 'fixture', 'StartLine': 1,
                             'Secret': 'SYNTHETIC_CANARY'})
        Path(cmd[cmd.index('--report-path')+1]).write_text(json.dumps(rows))
        assert '--redact=0' in cmd
        return subprocess.CompletedProcess(cmd, 3 if rows else 0)

    monkeypatch.setattr(v2_staging.subprocess, 'run', run)
    path = tmp_path/'image.tar'
    image = make_image(path, [[('file.txt', b'SYNTHETIC_CANARY')], [('other.txt', b'SYNTHETIC_CANARY')]])
    report = v2_image_scan.image_scan(path, image, *scanner[:2], diagnostics=True)
    assert report['status'] == 'VIOLATION' and report['diagnostics_complete']
    assert len(report['layers']) == 2
    assert [row['scan']['fingerprints'][0]['path'] for row in report['layers']] == ['file.txt', 'other.txt']
    assert 'SYNTHETIC_CANARY' not in json.dumps(report)
    assert not report['qualified']


def test_qualified_layer_reuse_keeps_content_address_check(tmp_path, scanner):
    first = [('base.txt', b'old-reviewed-bytes')]
    p = tmp_path/'base.tar'
    identity = make_image(p, [first])
    base = v2_image_scan.image_scan(p, identity, *scanner[:2], diagnostics=True)
    assert base['diagnostics_complete']
    scanner[2].clear()
    p = tmp_path/'derived.tar'
    identity = make_image(p, [first, [('new.txt', b'new-package')]], compress=True)
    report = v2_image_scan.image_scan(p, identity, *scanner[:2], diagnostics=True, qualified_base=base)
    assert report['status'] == 'PASS' and report['reused_layer_count'] == 1
    assert report['layers'][0] == base['layers'][0]
    assert b'old-reviewed-bytes' not in scanner[2] and b'new-package' in scanner[2]
    p = tmp_path/'corrupt.tar'
    identity = make_image(p, [first, [('new.txt', b'new-package')]], corrupt=True)
    rejected = v2_image_scan.image_scan(p, identity, *scanner[:2], diagnostics=True, qualified_base=base)
    assert rejected['status'] == 'INCONCLUSIVE' and 'error' in rejected
    p = tmp_path/'changed.tar'
    identity = make_image(p, [[('base.txt', b'changed')]])
    rejected = v2_image_scan.image_scan(p, identity, *scanner[:2], diagnostics=True, qualified_base=base)
    assert rejected['status'] == 'INCONCLUSIVE' and 'error' in rejected


def repeated_reference_image(path, *, conflicting=False, corrupt=False):
    raw = tar_bytes([])
    diff_id = 'sha256:' + hashlib.sha256(raw).hexdigest()
    config = json.dumps({'rootfs': {'type': 'layers', 'diff_ids': [
        diff_id, 'sha256:' + '1'*64 if conflicting else diff_id]}}).encode()
    manifest = json.dumps([{'Config': 'config.json', 'Layers': ['blob.tar', 'blob.tar']}]).encode()
    stored = tar_bytes([('different.txt', b'bad')]) if corrupt else raw
    path.write_bytes(tar_bytes([('manifest.json', manifest), ('config.json', config), ('blob.tar', stored)]))
    return 'sha256:' + hashlib.sha256(config).hexdigest()


def test_repeated_content_addressed_reference_is_scanned_at_each_index(tmp_path, scanner):
    path = tmp_path/'image.tar'
    image = repeated_reference_image(path)
    report = v2_image_scan.image_scan(path, image, *scanner[:2], diagnostics=True)
    assert report['status'] == 'PASS' and report['diagnostics_complete']
    assert [r['index'] for r in report['layers']] == [0, 1]
    assert report['layers'][0]['diff_id'] == report['layers'][1]['diff_id']
    assert not report['qualified']


@pytest.mark.parametrize('kwargs,reason,phase', [
    ({'conflicting': True}, 'image-layer-reference-conflict', 'image-manifest'),
    ({'corrupt': True}, 'image-layer-diff-id-mismatch', 'layer-bytes'),
])
def test_repeated_reference_never_weakens_digest_checks(tmp_path, scanner, kwargs, reason, phase):
    path = tmp_path/'image.tar'
    image = repeated_reference_image(path, **kwargs)
    report = v2_image_scan.image_scan(path, image, *scanner[:2], diagnostics=True)
    assert report['status'] == 'INCONCLUSIVE' and not report['diagnostics_complete']
    assert report['error_reason'] == reason and report['error_phase'] == phase


def test_scan_diagnostics_never_expose_arbitrary_exception_text(tmp_path, scanner, monkeypatch):
    path = tmp_path/'image.tar'
    image = make_image(path, [[('ordinary.txt', b'ok')]])
    def fail(*args, **kwargs):
        raise ValueError('private-untrusted-value')
    monkeypatch.setattr(v2_image_scan, 'scan_blobs', fail)
    report = v2_image_scan.image_scan(path, image, *scanner[:2], diagnostics=True)
    assert report['error_reason'] == 'unclassified-scan-error'
    assert report['error_phase'] == 'config-scan'
    assert 'private-untrusted-value' not in json.dumps(report)
    assert not report['diagnostics_complete']

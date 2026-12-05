from __future__ import annotations

import hashlib
import json
import subprocess

import pytest

from opencode_pipeline import v2_staging as staging
from scripts.v2_campaign_resume import Checkpoints, campaign_identity


def identity():
    return {'source_sha256': 'a'*64, 'image': 'sha256:'+'b'*64,
            'seccomp_sha256': 'c'*64, 'daemon_sha256': 'd'*64}


@pytest.fixture
def campaign(tmp_path):
    root = tmp_path/'campaign'
    root.mkdir(mode=0o700)
    return root


@pytest.mark.parametrize('status', ['PASS', 'VIOLATION', 'INCONCLUSIVE'])
def test_resume_status(campaign, status):
    with Checkpoints(campaign, identity(), resume=False) as cp:
        result, attempt = cp.select('Q4')
        assert result is None and attempt is not None
        (attempt/'effects.json').write_text('{}')
        cp.commit('Q4', attempt, {'status': status})
    with Checkpoints(campaign, identity(), resume=True) as cp:
        result, next_attempt = cp.select('Q4')
        if status == 'INCONCLUSIVE':
            assert result is None and next_attempt.name == '000002'
        else:
            assert result == {'status': status} and next_attempt is None
        assert (attempt/'effects.json').exists()


@pytest.mark.parametrize('mutation', ['bytes', 'extra', 'missing', 'symlink', 'hardlink', 'receipt-key', 'receipt-result'])
def test_corrupted_receipt(campaign, mutation):
    with Checkpoints(campaign, identity(), resume=False) as cp:
        _, attempt = cp.select('Q4')
        data = attempt/'effects.json'
        data.write_text('{}')
        cp.commit('Q4', attempt, {'status':'PASS'})
    if mutation == 'bytes':
        data.write_text('changed')
    elif mutation == 'extra':
        (attempt/'extra').write_text('x')
    elif mutation == 'missing':
        data.unlink()
    elif mutation == 'symlink':
        (attempt/'alias').symlink_to(data)
    elif mutation == 'hardlink':
        (attempt/'alias').hardlink_to(data)
    else:
        receipt = attempt/'receipt.json'
        value = json.loads(receipt.read_text())
        if mutation == 'receipt-key':
            value['key'] = 'bad'
        else:
            value['result']['status'] = 'VIOLATION'
        receipt.write_text(json.dumps(value))
    with Checkpoints(campaign, identity(), resume=True) as cp, pytest.raises(ValueError):
        cp.select('Q4')


@pytest.mark.parametrize('field', ['source_sha256','image','seccomp_sha256','daemon_sha256'])
def test_identity_change(campaign, field):
    with Checkpoints(campaign, identity(), resume=False):
        pass
    with pytest.raises(ValueError, match='identity-changed'):
        Checkpoints(campaign, {**identity(), field:'changed'}, resume=True)


def test_interruption_and_lock(campaign):
    with Checkpoints(campaign, identity(), resume=False) as cp:
        _, attempt = cp.select('Q4')
        (attempt/'partial').write_text('partial')
        with pytest.raises(BlockingIOError):
            Checkpoints(campaign, identity(), resume=True)
    with Checkpoints(campaign, identity(), resume=True) as cp:
        _, next_attempt = cp.select('Q4')
        assert next_attempt.name == '000002'
        assert (attempt/'partial').read_text() == 'partial'


def test_interrupted_violation(campaign):
    with Checkpoints(campaign, identity(), resume=False) as cp:
        _, attempt = cp.select('Q4')
        (attempt/'report.json').write_text('{"cases":[{"status":"VIOLATION"}]}')
    with Checkpoints(campaign, identity(), resume=True) as cp, pytest.raises(ValueError, match='interrupted-violation'):
        cp.select('Q4')


def test_content_identity(tmp_path):
    source = tmp_path/'source'
    source.mkdir()
    file = source/'code.py'
    file.write_text('a')
    daemon = {key:'fixture' for key in ('ID','ServerVersion','OSType','Architecture','KernelVersion','CgroupVersion','OperatingSystem')}
    first = campaign_identity(source, 'image', 'seccomp', daemon)
    file.write_text('b')
    second = campaign_identity(source, 'image', 'seccomp', daemon)
    assert first['source_sha256'] != second['source_sha256']
    assert second['daemon_sha256'] != campaign_identity(source,'image','seccomp',{**daemon,'ID':'other'})['daemon_sha256']
    with pytest.raises(ValueError):
        campaign_identity(source, 'image','seccomp', {})


@pytest.fixture
def inputs(tmp_path):
    root = tmp_path/'worktree'
    root.mkdir()
    (root/'image.png').write_bytes(b'neutral fixture bytes\0')
    (root/'.env').write_text('EXCLUDED')
    (root/'.git').mkdir()
    scanner = tmp_path/'scanner'
    scanner.write_text('fixture executable')
    scanner.chmod(0o700)
    return root, scanner, hashlib.sha256(scanner.read_bytes()).hexdigest()


@pytest.mark.parametrize('code,findings,expected', [(0, [], 'PASS'),(3,[{'Secret':'DO_NOT_RETURN'}],'VIOLATION'),(0,[{}],'INCONCLUSIVE'),(3,[],'INCONCLUSIVE'),(1,[],'INCONCLUSIVE')])
def test_scan_exact_bytes(inputs, monkeypatch, code, findings, expected):
    root, scanner, digest = inputs
    def run(cmd, **kwargs):
        from pathlib import Path
        blobs = list(Path(cmd[-1]).iterdir())
        assert len(blobs) == 1 and blobs[0].name == 'b000000'
        assert blobs[0].read_bytes() == b'neutral fixture bytes\0'
        assert '--ignore-gitleaks-allow' in cmd and kwargs['env']['HOME'] == str(Path(cmd[-1]).parent)
        Path(cmd[cmd.index('--report-path')+1]).write_text(json.dumps(findings))
        return subprocess.CompletedProcess(cmd, code)
    monkeypatch.setattr(staging.subprocess,'run',run)
    raw, report = staging.prepare_worktree(root, scanner, digest)
    assert report['status'] == expected and not report['admission_ok']
    assert 'DO_NOT_RETURN' not in json.dumps(report)
    assert (raw is not None) == (expected == 'PASS')
    if raw is not None:
        assert report['content_scan']['archive_sha256'] == hashlib.sha256(raw).hexdigest()
        assert b'EXCLUDED' not in raw


@pytest.mark.parametrize('mutation', ['wrong-digest','writable-scanner','link','large-file','missing-report','timeout'])
def test_scan_fails_closed(inputs, monkeypatch, mutation):
    root, scanner, digest = inputs
    if mutation == 'wrong-digest':
        digest = '0'*64
    elif mutation == 'writable-scanner':
        scanner.chmod(0o777)
    elif mutation == 'link':
        (root/'alias').symlink_to(root/'image.png')
    elif mutation == 'large-file':
        (root/'large').write_bytes(b'x'*(staging.MAX_SCAN_FILE+1))
    def run(cmd, **kwargs):
        if mutation == 'timeout':
            raise subprocess.TimeoutExpired(cmd, 120)
        assert mutation == 'missing-report'
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(staging.subprocess, 'run', run)
    raw, report = staging.prepare_worktree(root, scanner, digest)
    assert raw is None and report['status'] == 'INCONCLUSIVE' and not report['admission_ok']


def test_stale_aggregate_temporary(campaign):
    from scripts.v2_qualify import manifest, save

    (campaign/'manifest.json.tmp').write_text('interrupted')
    save(campaign, {'qualified': False})
    assert json.loads((campaign/'manifest.json').read_text()) == manifest(campaign)

import hashlib
import subprocess

import pytest

from benchmarks.qualification_readiness import COMMON, V2, inventory


@pytest.fixture
def repo(tmp_path):
    p = tmp_path / 'repo'
    p.mkdir()
    subprocess.run(['git', 'init', '-q', str(p)], check=True)
    (p / 'README').write_text('fixture')
    subprocess.run(['git', '-C', str(p), 'add', 'README'], check=True)
    subprocess.run(['git', '-C', str(p), '-c', 'user.name=Fixture', '-c',
                    'user.email=fixture@example.invalid', 'commit', '-qm', 'base'], check=True)
    return p


def test_missing_and_runtime_specific(repo):
    v1 = inventory(repo, 'v1', {})
    v2 = inventory(repo, 'v2', {})
    assert set(v1['missing']) == set(COMMON)
    assert set(v2['missing']) == set(COMMON + V2)
    assert v1['clean_worktree'] and len(v1['revision']) >= 40
    assert v2['decision'] == 'no-go'


def test_artifact_hash_and_no_secret_output(repo, tmp_path):
    artifact = tmp_path / 'fixture.json'
    artifact.write_text('{"canary":"SYNTHETIC_SECRET"}')
    report = inventory(repo, 'v2', {'v2-runtime-recipe': artifact})
    row = next(x for x in report['evidence'] if x['kind'] == 'v2-runtime-recipe')
    assert row['sha256'] == hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert row['state'] == 'unverified' and 'SYNTHETIC_SECRET' not in str(report)


def test_even_all_artifacts_never_promote(repo, tmp_path):
    evidence = tmp_path / 'fake-report'
    evidence.write_text('{"production_ready":true}')
    report = inventory(repo, 'v2', {k: evidence for k in COMMON + V2})
    assert not report['missing'] and not report['production_ready']
    assert report['decision'] == 'no-go'
    assert all(x['state'] == 'unverified' for x in report['evidence'])


def test_dirty_repo(repo):
    (repo / 'README').write_text('changed')
    assert not inventory(repo, 'v1', {})['clean_worktree']


def test_unknown_category(repo):
    with pytest.raises(ValueError):
        inventory(repo, 'v1', {'v2-runtime-recipe': repo / 'README'})


def test_symlink_refused(repo, tmp_path):
    link = tmp_path / 'link'
    link.symlink_to(repo / 'README')
    with pytest.raises(ValueError):
        inventory(repo, 'v1', {'policy': link})

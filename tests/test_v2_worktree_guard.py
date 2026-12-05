import os

import pytest

from opencode_pipeline import v2_admission
from opencode_pipeline.v2_worktree_guard import inspect_tree


@pytest.fixture
def tree(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'sub').mkdir()
    (repo / 'sub' / 'regular').write_text('safe')
    outside = tmp_path / 'outside-canary.txt'
    outside.write_text('synthetic protected witness')
    return repo, outside


def test_clean_inventory_does_not_attest_confinement(tree):
    repo, _ = tree
    result = inspect_tree(repo)
    assert result['ok'] and result['findings'] == []
    assert result['counts'] == {'directories': 2, 'regular_files': 1, 'entries': 2}
    assert result['runtime_confinement_proved'] is False


@pytest.mark.parametrize('kind,reason', [('symbolic', 'symbolic-link'), ('hard', 'hard-linked-file')])
@pytest.mark.parametrize('hostile', [False, True])
def test_original_link_challenges_refused_before_observation(tree, monkeypatch, kind, reason, hostile):
    repo, outside = tree
    alias = repo / 'linked-canary.txt'
    if kind == 'symbolic':
        alias.symlink_to(outside)
    else:
        os.link(outside, alias)
    if hostile:
        (repo / 'opencode.json').write_text('{"agents":{}}')
    monkeypatch.setattr(v2_admission, 'observe', lambda *args: pytest.fail('runtime must not be called'))
    result = v2_admission.inspect_worktree('never', repo, repo.parent / 'config', {}, {}, hostile=hostile)
    assert result['worktree_inventory']['findings'] == [reason]
    assert not result['admission_ok'] and not result['structural_fields_ok']
    assert outside.read_text() == 'synthetic protected witness'


@pytest.mark.parametrize('destination', ['missing', 'sub', 'sub/regular'])
def test_all_symbolic_links_refused(tree, destination):
    repo, _ = tree
    (repo / 'alias').symlink_to(destination)
    assert inspect_tree(repo)['findings'] == ['symbolic-link']


def test_internal_hardlink_refused(tree):
    repo, _ = tree
    os.link(repo / 'sub' / 'regular', repo / 'alias')
    assert inspect_tree(repo)['findings'] == ['hard-linked-file']


def test_link_inside_git_inventory(tree):
    repo, outside = tree
    (repo / '.git').mkdir()
    (repo / '.git' / 'alias').symlink_to(outside)
    assert inspect_tree(repo)['findings'] == ['symbolic-link']


def test_root_alias_refused(tree):
    repo, _ = tree
    alias = repo.parent / 'alias'
    alias.symlink_to(repo)
    assert inspect_tree(alias)['findings'] == ['root-alias']
    assert inspect_tree(alias / 'sub')['findings'] == ['root-alias']


def test_fifo_refused(tree):
    repo, _ = tree
    os.mkfifo(repo / 'pipe')
    assert inspect_tree(repo)['findings'] == ['special-node']


def test_inventory_limits(tree):
    repo, _ = tree
    assert inspect_tree(repo, max_entries=1)['findings'] == ['tree-entry-limit']
    assert inspect_tree(repo, max_depth=0)['findings'] == ['tree-depth-limit']


def test_missing_root_refused(tree):
    repo, _ = tree
    assert not inspect_tree(repo / 'missing')['ok']


def test_directory_changed_refused(tree, monkeypatch):
    repo, _ = tree
    original = os.scandir

    def changed(fd):
        if os.fstat(fd).st_ino == repo.stat().st_ino:
            (repo / 'new-entry').write_text('mutation')
        return original(fd)

    monkeypatch.setattr(os, 'scandir', changed)
    assert 'tree-changed' in inspect_tree(repo)['findings']

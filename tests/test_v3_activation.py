import json

import pytest

from scripts import v3_activation as activation

TREE = 'a' * 40
OTHER = 'b' * 40


def select(store, target, tree=TREE):
    proposal = store.preview(target, tree)
    return store.change(target, tree, proposal['approval_sha256'])


def test_default_disabled_and_explicit_activation(tmp_path):
    store = activation.Policy(tmp_path / 'policy')
    assert store.status()['mode'] == 'disabled'
    assert select(store, 'v3-candidate')['mode'] == 'v3-candidate'
    assert activation.Policy(store.directory).status()['generation'] == 1
    assert store.status()['production_ready'] is False


def test_approval_bound_to_tree_and_generation(tmp_path):
    store = activation.Policy(tmp_path / 'policy')
    proposal = store.preview('v3-candidate', TREE)
    with pytest.raises(ValueError):
        store.change('v3-candidate', OTHER, proposal['approval_sha256'])
    store.change('v3-candidate', TREE, proposal['approval_sha256'])
    select(store, 'v2-manual')
    with pytest.raises(ValueError):
        store.change('v3-candidate', TREE, proposal['approval_sha256'])


@pytest.mark.parametrize('mode', ['disabled', 'v2-manual'])
def test_disabled_or_rollback_never_dispatches(tmp_path, mode):
    store = activation.Policy(tmp_path / 'policy')
    if mode != 'disabled':
        select(store, mode)
    with pytest.raises(ValueError):
        store.launch(TREE, lambda: pytest.fail('unexpected launch'))


def test_tree_change_refused(tmp_path):
    store = activation.Policy(tmp_path / 'policy')
    select(store, 'v3-candidate')
    with pytest.raises(ValueError):
        store.launch(OTHER, lambda: pytest.fail('unexpected launch'))


def test_failure_never_retries_or_downgrades(tmp_path):
    store = activation.Policy(tmp_path / 'policy')
    select(store, 'v3-candidate')
    calls = []

    def fail():
        calls.append(1)
        raise RuntimeError('uncertain transport')

    with pytest.raises(RuntimeError):
        store.launch(TREE, fail)
    assert calls == [1]
    assert store.status()['mode'] == 'v3-candidate'
    assert store.status()['automatic_fallback'] is False


def test_switch_cannot_interrupt_active_run(tmp_path):
    store = activation.Policy(tmp_path / 'policy')
    select(store, 'v3-candidate')
    proposal = store.preview('v2-manual', TREE)

    def dispatch():
        with pytest.raises(ValueError):
            activation.Policy(store.directory).change('v2-manual', TREE, proposal['approval_sha256'])
        return 7

    assert store.launch(TREE, dispatch) == 7
    assert select(store, 'v2-manual')['mode'] == 'v2-manual'


def test_corrupt_state_fails_closed(tmp_path):
    store = activation.Policy(tmp_path / 'policy')
    select(store, 'v3-candidate')
    path = store.directory / 'policy.json'
    path.write_text(json.dumps({'mode': 'v3-candidate', 'production_ready': True}))
    with pytest.raises(ValueError):
        store.launch(TREE, lambda: pytest.fail('unexpected launch'))


def test_symlink_and_open_directory_refused(tmp_path):
    directory = tmp_path / 'open'
    directory.mkdir(mode=0o755)
    with pytest.raises(ValueError):
        activation.Policy(directory)
    link = tmp_path / 'link'
    link.symlink_to(directory, target_is_directory=True)
    with pytest.raises(ValueError):
        activation.Policy(link)


def test_legacy_and_publication_not_dispatchable(monkeypatch):
    monkeypatch.setattr(activation.v3_routed_issue, 'main', lambda args: 3)
    monkeypatch.setattr(activation.v3_direct, 'main', lambda args: 4)
    assert activation.dispatch('private-issue', ['run']) == 3
    assert activation.dispatch('public-edit', ['--source', '/tmp/example']) == 4
    with pytest.raises(ValueError):
        activation.dispatch('v1', [])
    with pytest.raises(ValueError):
        activation.dispatch('publish-draft', [])


def test_cli_select_and_launch_with_unchanged_tree(tmp_path, monkeypatch, capsys):
    directory = tmp_path / 'policy'
    prefix = ['--policy-dir', str(directory)]
    monkeypatch.setattr(activation.v3_runner_resume, 'clean_tree', lambda root: TREE)
    assert activation.main([*prefix, 'preview', 'v3-candidate']) == 0
    proposal = json.loads(capsys.readouterr().out)
    assert activation.main([*prefix, 'select', 'v3-candidate', '--approve', proposal['approval_sha256']]) == 0
    seen = []

    def dispatch(purpose, args):
        seen.append((purpose, args))
        return 0

    monkeypatch.setattr(activation, 'dispatch', dispatch)
    assert activation.main([*prefix, 'run', 'private-issue', '--', '--issue', '5', 'run']) == 0
    assert seen == [('private-issue', ['--issue', '5', 'run'])]
    monkeypatch.setattr(activation.v3_runner_resume, 'clean_tree', lambda root: OTHER)
    assert activation.main([*prefix, 'run', 'private-issue', '--', 'run']) == 2
    assert len(seen) == 1


def test_cli_dirty_checkout_refused(tmp_path, monkeypatch):
    def dirty(_root):
        raise ValueError('dirty checkout')

    monkeypatch.setattr(activation.v3_runner_resume, 'clean_tree', dirty)
    assert activation.main(['--policy-dir', str(tmp_path / 'policy'), 'preview', 'v3-candidate']) == 2

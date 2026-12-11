"""R10.2-A regressions: all Docker operations are simulated here."""
from __future__ import annotations

import json
import shutil
import sys
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_recovery as recovery
from opencode_pipeline.v2_docker import DockerError, bounded
from opencode_pipeline.v2_image_lock import ROOT, policy_key
from opencode_pipeline.v2_run_state import RunJournal
from scripts import v2_r10_reap
from scripts.v2_prepare_agent import GATEWAY_SOURCES
from scripts.v2_validate import environment


def test_policy_build_key_does_not_depend_on_review_or_host_code(tmp_path):
    files = ['Dockerfile.agent-v2', 'docker/npm-tools-v2/package-lock.json', 'scripts/v2_prepare_agent.py']
    files += [f'{folder}/{name}' for folder, names in GATEWAY_SOURCES for name in names]
    for file in files + ['docs/v2/q1-review.json', 'main_v2.py', 'opencode_pipeline/v2_runner.py']:
        path = tmp_path / file
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / file, path)
    initial = policy_key(tmp_path)
    for file in ('docs/v2/q1-review.json', 'main_v2.py', 'opencode_pipeline/v2_runner.py'):
        (tmp_path / file).write_text('changed')
        assert policy_key(tmp_path) == initial
    for file in files:
        p = tmp_path / file
        old = p.read_bytes()
        p.write_bytes(old + b'\n# changed')
        assert policy_key(tmp_path) != initial
        p.write_bytes(old)
    assert policy_key(tmp_path) == initial


@pytest.mark.parametrize('code', [0, 1, 7])
def test_log_capture_drains_and_truncates_without_changing_exit(code):
    cap = 256 * 1024
    actual, raw = bounded([sys.executable, '-c', f'import sys; sys.stdout.buffer.write(b"x"*{cap * 5}); sys.exit({code})'],
                          limit=cap, truncate=True)
    assert actual == code
    assert len(raw) == cap and raw.endswith(b'\n[output truncated]\n')


def test_truncation_exact_limit_is_not_marked():
    assert bounded([sys.executable, '-c', 'print("abc",end="")'], limit=3, truncate=True) == (0, b'abc')


class FakeDocker:
    """Track only exact run-labelled resources; a keeper remains mounted."""
    def __init__(self, ids):
        self.containers = {f'pl2-{rid}-{role}': rid for rid in ids for role in ('keeper', 'agent')}
        self.volumes = {f'pl2-{rid}': rid for rid in ids}
        self.networks = {f'pl2-{rid}-net': rid for rid in ids}

    def command(self, *args, **kwargs):
        if args[0] == 'ps' or args[1] == 'ls':
            rows = self.containers if args[0] == 'ps' else self.volumes if args[0] == 'volume' else self.networks
            rid = next(a.split('=', 2)[-1] for a in args if a.startswith('label=pl2.run='))
            return '\n'.join(n for n, r in rows.items() if r == rid).encode()
        assert args[1] == 'rm'
        rows = self.volumes if args[0] == 'volume' else self.networks
        del rows[args[2]]
        return b''

    def inspect(self, *args):
        name = args[-1]
        if args[0] == 'inspect':
            rid = self.containers[name]
            return {'Config': {'Labels': {'pl2.run': rid}}, 'State': {'Running': True}}
        rows = self.volumes if args[0] == 'volume' else self.networks
        return {'Labels': {'pl2.run': rows[name]}, 'Containers': {}}

    def remove(self, name):
        del self.containers[name]


def journal_at(root, rid, state, *, checkpoint=False):
    order = ['CREATED', 'LOADED', 'RUNNING', 'EXITED', 'EXPORTING']
    with RunJournal(root / rid, rid) as j:
        for step in order[1:order.index(state) + 1]:
            j.transition(step)
        if checkpoint:
            j.record(checkpoint_sha256='a'*64)


def setup_recovery(tmp_path, monkeypatch, docker):
    (tmp_path / 'synthetic-repo').mkdir()
    monkeypatch.setattr(recovery, 'load_lock', lambda *a, **k: {'images': {'helper': {'image_id': 'fixture'}}, 'content_key': 'test'})
    monkeypatch.setattr(recovery, 'Docker', lambda: docker)
    monkeypatch.setattr(v2_r10_reap, 'Docker', lambda: docker)


def do_recover(tmp_path):
    return recovery.recover(tmp_path, tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64)


@pytest.mark.parametrize('state', ['CREATED', 'LOADED', 'RUNNING', 'EXITED', 'EXPORTING'])
@pytest.mark.parametrize('nested', [False, True])
def test_crash_recovery_and_terminal_cleanup(tmp_path, monkeypatch, state, nested):
    rid = 'a'*24
    parent = tmp_path
    if nested:
        parent = tmp_path / ('b'*24)
        parent.mkdir(mode=0o700)
    journal_at(parent, rid, state, checkpoint=nested and state == 'EXPORTING')
    docker = FakeDocker([rid])
    setup_recovery(tmp_path, monkeypatch, docker)
    if state == 'CREATED':
        def missing(*args):
            raise DockerError('volume-not-yet-loaded')
        monkeypatch.setattr(recovery.WorkVolume, 'attach', missing)
    else:
        monkeypatch.setattr(recovery.WorkVolume, 'attach', lambda *a: object())
    def forbidden(*args):
        pytest.fail('unverified or nested worktree must not be applied')
    monkeypatch.setattr(recovery, 'complete', forbidden)
    report = do_recover(tmp_path)
    expected = 'LOST' if state == 'CREATED' else 'ABORTED'
    assert report['runs'] == [{'run_id': rid, 'prior_state': state, 'state': expected}]
    assert set(docker.containers) == {f'pl2-{rid}-keeper'}
    # Keep evidence until TTL, then remove all three resource types.
    monkeypatch.setattr(v2_r10_reap.time, 'time', lambda: 10**12)
    assert v2_r10_reap.reap(tmp_path)['status'] == 'PASS'
    assert not docker.containers and not docker.volumes and not docker.networks


def test_checkpoint_recovery_removes_network_as_well(tmp_path, monkeypatch):
    rid = 'c'*24
    journal_at(tmp_path, rid, 'EXPORTING', checkpoint=True)
    docker = FakeDocker([rid])
    setup_recovery(tmp_path, monkeypatch, docker)
    monkeypatch.setattr(recovery.WorkVolume, 'attach', lambda *a: SimpleNamespace(export=lambda: b'verified'))
    monkeypatch.setattr(recovery, 'read_checkpoint', lambda *a: ({}, b'verified'))
    def complete(journal, *args):
        journal.transition('VERIFIED', evidence_sha256='a'*64)
    monkeypatch.setattr(recovery, 'complete', complete)
    assert do_recover(tmp_path)['status'] == 'PASS'
    assert not docker.containers and not docker.volumes and not docker.networks
    assert json.loads((tmp_path/rid/'run-state.json').read_text())['state'] == 'REMOVED'


def test_bridge_failure_preserves_report(tmp_path, monkeypatch):
    import main_v2
    from opencode_pipeline import (
        v2_docker,
        v2_image_lock,
        v2_pipeline_bridge,
        v2_test_sandbox,
    )
    from opencode_pipeline.git_ops import CmdResult

    monkeypatch.setattr(v2_image_lock, 'load_lock', lambda *a, **k: {'images': {}})
    monkeypatch.setattr(v2_docker, 'Docker', lambda: object())
    monkeypatch.setattr(v2_test_sandbox, 'run_tests_v2', lambda *a, **k: CmdResult(1, '', ''))
    def refused(*args):
        raise v2_pipeline_bridge.V1FallbackForbidden('v2-test-infrastructure-failure')
    monkeypatch.setattr(v2_pipeline_bridge, 'drive', refused)
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    out = tmp_path/'out'
    report = main_v2.pilot(out, tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64, authorize_synthetic=True)
    assert report['status'] == 'FAIL' and report['reason'] == 'v2-test-infrastructure-failure'
    assert report['commit_after'] is None and not report['qualified']
    assert json.loads((out/'report.json').read_text()) == report


@pytest.mark.parametrize('host,cgroup,expected', [('Linux', '2', True), ('Linux', '1', False), ('Darwin', '2', False)])
def test_environment_gate_requires_linux_cgroup2_not_version(monkeypatch, host, cgroup, expected):
    monkeypatch.setattr('scripts.v2_validate.platform.system', lambda: host)
    docker = SimpleNamespace(command=lambda *a, **k: json.dumps({'CgroupVersion': cgroup, 'OSType': 'linux', 'ServerVersion': '23.0.6'}).encode())
    assert environment(docker)['final_environment'] is expected


def test_invalid_checkpoint_becomes_reapable_without_application(tmp_path, monkeypatch):
    rid = 'd'*24
    journal_at(tmp_path, rid, 'EXPORTING', checkpoint=True)
    docker = FakeDocker([rid])
    setup_recovery(tmp_path, monkeypatch, docker)
    monkeypatch.setattr(recovery.WorkVolume, 'attach', lambda *a: object())
    def invalid(*args):
        raise ValueError('checkpoint-digest')
    monkeypatch.setattr(recovery, 'read_checkpoint', invalid)
    assert do_recover(tmp_path)['runs'][0]['state'] == 'FAILED_RETAINED'
    monkeypatch.setattr(v2_r10_reap.time, 'time', lambda: 10**12)
    assert v2_r10_reap.reap(tmp_path)['status'] == 'PASS'
    assert not docker.containers and not docker.volumes and not docker.networks


@pytest.mark.parametrize('stopped_code', [0, 1])
def test_volume_records_only_measured_quiescence(monkeypatch, stopped_code):
    from opencode_pipeline.v2_docker import WorkVolume
    removed = []
    vol = WorkVolume.__new__(WorkVolume)
    vol.name = 'fixture'
    vol.quiescent_runs = {}
    vol.docker = SimpleNamespace(result=lambda *a, **k: (0, b'ok'), stopped=lambda n: stopped_code,
                                 remove=removed.append)
    monkeypatch.setattr(vol, 'check_keeper', lambda: None)
    monkeypatch.setattr(vol, 'create', lambda *a, **k: None)
    if stopped_code:
        with pytest.raises(DockerError, match='exit-code-mismatch'):
            vol.run('probe', 'image', 'helper', 'none', 'python3', [])
        assert not vol.quiescent_runs
    else:
        assert vol.run('probe', 'image', 'helper', 'none', 'python3', []) == (0, b'ok')
        assert vol.quiescent_runs == {'probe': 0}
    assert removed == ['fixture-probe']

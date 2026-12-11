import json
import subprocess
from pathlib import Path

import pytest

from benchmarks.parity import cgroup_fixture as cg
from benchmarks.parity import sandbox, smoke_recipe

IMAGE = 'sha256:' + 'a' * 64
NAME = 'bench-' + 'a' * 32
PARENT = '/opencode-bench-' + 'a' * 32
SYSTEMD = '/opencodebench' + 'a' * 32 + '.slice'


def mount_line(root: str = '/', kind: str = 'cgroup2', options: str = 'rw') -> str:
    return f'42 41 0:1 {root} /sys/fs/cgroup {options},nosuid - {kind} cgroup {options}\n'


def test_mount_must_be_real_writable_and_unique() -> None:
    assert cg.mount_root(mount_line(PARENT), cg.ROOT) == PARENT
    for text in (mount_line(options='ro'), mount_line(kind='tmpfs'), '', mount_line() * 2):
        with pytest.raises(ValueError):
            cg.mount_root(text, cg.ROOT)


def test_parent_identity_refuses_root_and_production() -> None:
    assert cg.parent_identity(cg.ROOT / PARENT[1:]) == ('cgroupfs', PARENT)
    assert cg.parent_identity(cg.ROOT / SYSTEMD[1:]) == ('systemd', SYSTEMD)
    for path in (cg.ROOT, cg.ROOT / 'opencode-agent.slice', cg.ROOT / 'a' / PARENT[1:]):
        with pytest.raises(ValueError):
            cg.parent_identity(path)


def test_residence_exact_boundary() -> None:
    cg.verify_residence(PARENT, PARENT + '/docker-scope')
    for path in ('/', PARENT, PARENT + '-other/scope', PARENT + '/../other', '/system.slice/docker-scope'):
        with pytest.raises(ValueError, match='reside'):
            cg.verify_residence(PARENT, path)


def test_parent_resources_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    values = {'memory.max': '4294967296', 'memory.swap.max': '0', 'pids.max': '512', 'cpu.max': '200000 100000'}
    monkeypatch.setattr(cg, '_protected', lambda _root, name: values[name])
    (tmp_path / 'cgroup.subtree_control').write_text('cpu memory pids\n')
    cg.validate_limits(tmp_path)
    for key, bad in (('memory.max', 'max'), ('memory.max', '4294967297'), ('memory.swap.max', '1'),
                     ('pids.max', '513'), ('cpu.max', 'max 100000'), ('cpu.max', '300000 100000')):
        old = values[key]
        values[key] = bad
        with pytest.raises(ValueError):
            cg.validate_limits(tmp_path)
        values[key] = old
    (tmp_path / 'cgroup.subtree_control').write_text('cpu memory')
    with pytest.raises(ValueError, match='controllers'):
        cg.validate_limits(tmp_path)


def test_limit_writable_by_group_refused(tmp_path: Path) -> None:
    f = tmp_path / 'memory.max'
    f.write_text('1')
    f.chmod(0o666)
    with pytest.raises(ValueError, match='root-owned'):
        cg._protected(tmp_path, f.name)


def test_parent_empty_requires_no_residue(tmp_path: Path) -> None:
    events = tmp_path / 'cgroup.events'
    procs = tmp_path / 'cgroup.procs'
    events.write_text('populated 0\nfrozen 0\n')
    procs.write_text('')
    cg.validate_empty(tmp_path)
    events.write_text('populated 1\n')
    with pytest.raises(ValueError, match='not empty'):
        cg.validate_empty(tmp_path)
    events.write_text('populated 0\n')
    procs.write_text('1234\n')
    with pytest.raises(ValueError):
        cg.validate_empty(tmp_path)
    procs.write_text('')
    (tmp_path / 'leftover').mkdir()
    with pytest.raises(ValueError):
        cg.validate_empty(tmp_path)


def docker_double(monkeypatch: pytest.MonkeyPatch, driver: str = 'cgroupfs') -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr(sandbox.os, 'geteuid', lambda: 1000)
    monkeypatch.setattr(sandbox.shutil, 'which', lambda *_args, **_kwargs: '/usr/bin/docker')

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        args = argv[3:]
        calls.append(args)
        output = {'info': f'{driver} 2\n'.encode(), 'inspect': b'exited 0 false\n'}.get(args[0], b'')
        return subprocess.CompletedProcess(argv, 0, stdout=output)

    monkeypatch.setattr(sandbox.subprocess, 'run', run)
    return calls


def test_execution_refuses_missing_delegation_before_create(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = docker_double(monkeypatch)
    with pytest.raises(ValueError, match='exclusive'):
        sandbox._run_isolated(sandbox._base(IMAGE, NAME) + ['--env', 'PIPELINE_CGROUP_REQUIRED=true'], NAME, 10)
    assert calls == []


@pytest.mark.parametrize(('driver', 'path'), [('cgroupfs', PARENT), ('systemd', SYSTEMD)])
def test_docker_command_mounts_only_parent(monkeypatch: pytest.MonkeyPatch, driver: str, path: str) -> None:
    calls = docker_double(monkeypatch, driver)
    monkeypatch.setattr(cg, 'validate_host', lambda _: (driver, path))
    checked = []
    monkeypatch.setattr(cg, 'validate_empty', lambda p: checked.append(p))
    monkeypatch.setattr(cg, 'validate_limits', lambda _: None)
    delegate = cg.ROOT / path[1:]
    result = sandbox._run_isolated(sandbox._base(IMAGE, NAME) + ['--env', 'PIPELINE_CGROUP_REQUIRED=true'],
                                   NAME, 10, delegation=delegate)
    command = calls[1]
    assert command[0] == 'create'
    assert '--cgroupns=host' in command and '--cap-drop=ALL' in command
    assert command[command.index('--cgroup-parent') + 1] == (path if driver == 'cgroupfs' else path[1:])
    assert f'type=bind,src={delegate},dst=/sys/fs/cgroup' in command
    assert f'BENCH_CGROUP_PATH={path}' in command
    assert 'none' == command[command.index('--network') + 1]
    assert '--privileged' not in command and 'type=bind,src=/sys/fs/cgroup,dst=/sys/fs/cgroup' not in command
    assert [c[0] for c in calls] == ['info', 'create', 'start', 'inspect', 'rm']
    assert checked == [delegate] and result['campaign_admissible'] is False


def test_driver_mismatch_refuses_create(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = docker_double(monkeypatch)
    monkeypatch.setattr(cg, 'validate_host', lambda _: ('systemd', SYSTEMD))
    with pytest.raises(ValueError, match='driver'):
        sandbox._run_isolated(sandbox._base(IMAGE, NAME) + ['--env', 'PIPELINE_CGROUP_REQUIRED=true'],
                              NAME, 10, delegation=cg.ROOT / SYSTEMD[1:])
    assert [c[0] for c in calls] == ['info']


def test_residual_cgroup_refuses_success(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = docker_double(monkeypatch)
    monkeypatch.setattr(cg, 'validate_host', lambda _: ('cgroupfs', PARENT))
    monkeypatch.setattr(cg, 'validate_limits', lambda _: None)

    def residue(_: Path) -> None:
        raise ValueError('residue')

    monkeypatch.setattr(cg, 'validate_empty', residue)
    with pytest.raises(ValueError, match='residue'):
        sandbox._run_isolated(sandbox._base(IMAGE, NAME) + ['--env', 'PIPELINE_CGROUP_REQUIRED=true'],
                              NAME, 10, delegation=cg.ROOT / PARENT[1:])
    assert calls[-1][0] == 'rm'


def test_failed_probe_never_invokes_pipeline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from benchmarks.parity import fixture_forge

    monkeypatch.setattr(fixture_forge.sys, 'argv', ['fixture_forge.py', 'repo', 'a' * 40, 'demo.md'])

    def reject(_: str) -> dict:
        raise ValueError('placement refused')

    monkeypatch.setattr(fixture_forge, 'probe_inside', reject)
    real_open = fixture_forge.os.open
    monkeypatch.setattr(fixture_forge.os, 'open', lambda _path, flags, mode: real_open(tmp_path / 'probe.json', flags, mode))

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail('pipeline or repository setup called despite failed probe')

    monkeypatch.setattr(fixture_forge, 'unpack', forbidden)
    monkeypatch.setattr(fixture_forge.subprocess, 'run', forbidden)
    assert fixture_forge.main() == 1
    assert json.loads((tmp_path / 'probe.json').read_text())['campaign_admissible'] is False


def test_prepare_smoke_real_git(tmp_path: Path) -> None:
    root = tmp_path / 'smoke'
    result = smoke_recipe.prepare(root, IMAGE)
    assert result['manifest']['corpus']['synthetic'] is True
    assert result['launch']['campaign_admissible'] is False
    assert (root / 'source' / 'result.txt').read_text() == 'old\n'
    assert (root / 'run' / 'input' / 'source.bundle').is_file()
    assert (root / 'run' / 'input' / 'benchmarks' / 'parity' / 'cgroup_fixture.py').is_file()
    assert 'PIPELINE_CGROUP_KILL=true' in result['launch']['argv']
    assert 'REPOS=benchfixture:docs:main' in result['launch']['argv']
    with pytest.raises(FileExistsError):
        smoke_recipe.prepare(root, IMAGE)


def test_smoke_refuses_missing_diagnostic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / 'smoke'
    root.mkdir()
    monkeypatch.setattr(sandbox, 'run_v1_diagnostic', lambda *_args: {'offline_diagnostic_passed': False})
    result = smoke_recipe.execute(root, {'manifest': {}, 'launch': {}}, IMAGE, cg.ROOT / PARENT[1:], 5)
    assert result['smoke_passed'] is False and result['stage'] == 'v1'
    assert json.loads((root / 'smoke.json').read_text()) == result


def test_smoke_orchestrates_real_replay_before_functional(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / 'smoke'
    prepared = smoke_recipe.prepare(root, IMAGE)
    run = root / 'run'
    delivery = run / 'data' / 'results' / 'smoke'
    delivery.mkdir(parents=True)
    (delivery / 'actual.patch').write_text('diff --git a/result.txt b/result.txt\n--- a/result.txt\n'
                                          '+++ b/result.txt\n@@ -1 +1 @@\n-old\n+new\n')
    (delivery / 'report.md').write_text('synthetic local delivery')
    record = {'run_id': 'test-run', 'dry_run': False, 'target_issue': None,
              'issues': ['smoke'], 'tasks_total': 1, 'duration_sec': 12,
              'repo_results': [{'repo_name': 'benchfixture', 'status': 'delivered_local',
                                'mr_url': None, 'patch': 'actual.patch'}],
              'ai': {'calls': 2, 'retries': 0, 'failed': 0, 'timeouts': 0,
                     'total_sec': 8, 'by_action': {'dev': {'calls': 2}}}}
    (run / 'state' / '.pipeline-history.jsonl').write_text(json.dumps(record) + '\n')
    monkeypatch.setattr(sandbox, 'run_v1_diagnostic', lambda *_args: {'offline_diagnostic_passed': True})

    def fake_functional(command: list[str], name: str, timeout: int) -> dict:
        assert '--network' in command and 'none' in command
        assert all('readonly' in arg for arg in command if arg.startswith('type=bind'))
        assert (root / 'functional' / 'candidate' / 'result.txt').read_bytes() == b'new\n'
        return {'exit_code': 0, 'oom_killed': False, 'campaign_admissible': False}

    monkeypatch.setattr(sandbox, '_run_isolated', fake_functional)
    result = smoke_recipe.execute(root, prepared, IMAGE, cg.ROOT / PARENT[1:], 5)
    assert result['smoke_passed'] is True and result['campaign_admissible'] is False
    assert result['delivery']['content_replay']['criteria_passed'] is True
    assert (root / 'source' / 'result.txt').read_bytes() == b'old\n'
    # Both Docker invocations are doubles in this test, not qualification.

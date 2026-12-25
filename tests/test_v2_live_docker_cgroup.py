"""Politique cgroup v1/v2, hôtes multiplateformes et contrôleur LIVE Docker."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from opencode_pipeline import v2_platform_policy as policy
from scripts import v2_actions, v2_install, v2_local_issue

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / 'scripts/v2_docker_live.sh'
CAPABLE = {name: True for name in policy.V1_CAPABILITIES} | {
    'OSType': 'linux', 'Architecture': 'x86_64', 'CgroupVersion': '1',
    'SecurityOptions': ['name=seccomp,profile=builtin']}


def query(short: str, info: dict = CAPABLE):
    return lambda fmt: short if fmt == policy.DOCKER_INFO else json.dumps(info)


def test_default_is_v2_and_never_accepts_v1():
    assert policy.cgroup_version({}) == '2'
    assert policy.require_daemon({}, query('linux/x86_64/2')) == 2
    with pytest.raises(ValueError, match='linux-amd64-cgroup-v2-required'):
        policy.require_daemon({}, query('linux/x86_64/1'))


def test_v1_is_explicit_and_requires_every_limit():
    env = {policy.VERSION_ENV: '1'}
    assert policy.require_daemon(env, query('linux/x86_64/1')) == 1
    with pytest.raises(ValueError, match='linux-amd64-cgroup-v1-required'):
        policy.require_daemon(env, query('linux/x86_64/2'))
    for name in policy.V1_CAPABILITIES:
        with pytest.raises(ValueError, match='cgroup-v1-resource-limits-unavailable'):
            policy.require_daemon(env, query('linux/x86_64/1', CAPABLE | {name: False}))
    with pytest.raises(ValueError, match='cgroup-v1-seccomp-unavailable'):
        policy.require_daemon(env, query('linux/x86_64/1', CAPABLE | {'SecurityOptions': []}))


@pytest.mark.parametrize('env', [{policy.VERSION_ENV: '3'}, {policy.EMULATION_ENV: 'yes'}])
def test_invalid_settings_fail_closed(env):
    with pytest.raises(ValueError, match='invalid-'):
        policy.require_daemon(env, query('linux/x86_64/2'))


def test_arm64_daemon_requires_explicit_emulation():
    with pytest.raises(ValueError):
        policy.require_daemon({}, query('linux/aarch64/2'))
    assert policy.require_daemon({policy.EMULATION_ENV: 'true'}, query('linux/aarch64/2')) == 2


GOOD = {'memory': policy.PROBE_MEMORY, 'memory_swap': policy.PROBE_MEMORY,
        'pids': policy.PROBE_PIDS, 'cpu_quota': 100000, 'cpu_period': 100000}


def test_kernel_probe_is_confined_and_accepts_only_enforced_limits():
    seen: list[list[str]] = []

    def command(argv: list[str]) -> str:
        seen.append(argv)
        return json.dumps(GOOD)

    assert policy.probe_cgroup_v1(command, 'sha256:' + 'a' * 64, Path('/s.json')) == GOOD
    argv = seen[0]
    for flag in ('--read-only', 'ALL', 'no-new-privileges:true', 'seccomp=/s.json', 'none'):
        assert flag in argv
    assert '--privileged' not in argv and '-v' not in argv


@pytest.mark.parametrize('name,value', [('memory', 2**62), ('memory_swap', None), ('pids', None),
                                        ('cpu_quota', -1), ('cpu_period', None)])
def test_kernel_probe_refuses_unenforced_limit(name, value):
    with pytest.raises(ValueError, match='cgroup-v1-enforcement-unproven'):
        policy.probe_cgroup_v1(lambda argv: json.dumps(GOOD | {name: value}), 'img', Path('/s'))


class HostDocker:
    def __init__(self, info: dict):
        self.info = info

    def command(self, *args, **kwargs):
        return json.dumps(self.info).encode()


def test_installer_used_by_live_preparation_admits_selected_v1(monkeypatch):
    monkeypatch.setattr(v2_install.sys, 'platform', 'linux')
    monkeypatch.setattr(v2_install.platform, 'machine', lambda: 'x86_64')
    monkeypatch.delenv('PIPELINE_V2_INSTALLER_MODE', raising=False)
    monkeypatch.delenv('PIPELINE_CGROUP_REQUIRED', raising=False)
    monkeypatch.setenv(policy.VERSION_ENV, '1')
    assert v2_install.host(HostDocker(CAPABLE))['docker_cgroup_version'] == 1
    with pytest.raises(ValueError, match='resource-limits'):
        v2_install.host(HostDocker(CAPABLE | {'SwapLimit': False}))


def test_local_precheck_and_env_file_use_v1(monkeypatch, tmp_path):
    config = tmp_path / '.env'
    config.write_text('PIPELINE_CGROUP_VERSION=1\n')
    env = v2_local_issue.dispatch_env({}, config, '159', 'false', 'true')
    assert env[policy.VERSION_ENV] == '1'
    # L'environnement (ligne make) prime sur le fichier.
    assert v2_local_issue.dispatch_env(
        {policy.VERSION_ENV: '2'}, config, '159', 'false', 'true')[policy.VERSION_ENV] == '2'
    monkeypatch.setattr(v2_local_issue.sys, 'platform', 'linux')
    monkeypatch.setattr(v2_local_issue.platform, 'machine', lambda: 'x86_64')

    def docker(args, env):
        if args[0] == 'context':
            return 'unix:///local'
        return query('linux/x86_64/1')(args[-1]) if args[0] == 'info' else 'ok'

    monkeypatch.setattr(v2_local_issue, 'docker_query', docker)
    assert v2_local_issue.check_live_host(env)['docker_cgroup_version'] == 1


def test_actions_children_keep_platform_settings(monkeypatch):
    monkeypatch.setenv(policy.VERSION_ENV, '1')
    monkeypatch.setenv('GITLAB_TOKEN', 'secret')
    env = v2_actions.clean_env()
    assert env[policy.VERSION_ENV] == '1' and 'GITLAB_TOKEN' not in env


FAKE_DOCKER = r'''#!/bin/sh
echo "$*" >> "$FAKE_LOG"
case "$1 $2" in
  "info --format") echo "${FAKE_DRIVER:-[]}" ;;
  "container inspect") exit "${FAKE_EXISTS:-1}" ;;
  "volume inspect") echo /var/lib/docker/volumes/work/_data ;;
  "start -a") exit "${FAKE_STATUS:-0}" ;;
esac
'''


@pytest.fixture
def launcher(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'docker').write_text(FAKE_DOCKER)
    (bin_dir / 'docker').chmod(0o755)
    config = tmp_path / 'operator.env'
    config.write_text('GITLAB_TOKEN=file-secret\n')
    log = tmp_path / 'docker.log'

    def run(**extra):
        env = {'PATH': f'{bin_dir}:{os.defpath}', 'FAKE_LOG': str(log), 'V2_LOCAL_ISSUE': '159',
               'V2_LOCAL_DRY_RUN': 'false', 'V2_LOCAL_PUBLISH': 'true',
               'V2_LOCAL_ENV_FILE': str(config), 'GITLAB_TOKEN': 'shell-secret',
               'PIPELINE_CGROUP_VERSION': '1'} | extra
        result = subprocess.run(['sh', str(LAUNCHER)], env=env, capture_output=True, text=True,
                                check=False, timeout=30)
        return result, log.read_text() if log.exists() else ''

    return run


def test_launcher_is_hardened_keeps_secrets_off_argv_and_cleans_up(launcher):
    result, log = launcher(FAKE_STATUS='7')
    assert result.returncode == 7, result.stdout + result.stderr
    create = next(line for line in log.splitlines() if line.startswith('create '))
    for flag in ('--read-only', '--cap-drop ALL', 'no-new-privileges:true', '--platform linux/amd64',
                 '-e PIPELINE_CGROUP_VERSION', '-e GITLAB_TOKEN'):
        assert flag in create
    assert '--privileged' not in create and '--network host' not in create
    assert 'secret' not in log
    assert 'rm -f -v opencode-v2-live-controller' in log
    assert log.rstrip().endswith('volume rm opencode-v2-live-controller-work')


@pytest.mark.parametrize('extra,reason', [
    ({'V2_LOCAL_ISSUE': '1;id'}, 'invalid-issue-number'),
    ({'DOCKER_HOST': 'tcp://remote'}, 'explicit-remote-docker-context-refused'),
    ({'FAKE_DRIVER': '[["driver-type","io.containerd.snapshotter.v1"]]'},
     'docker-containerd-image-store-unsupported'),
    ({'FAKE_EXISTS': '0'}, 'live-controller-already-exists'),
    ({'V2_LOCAL_ENV_FILE': '/nonexistent'}, 'operator-env-file-missing'),
])
def test_launcher_refuses_before_creating_anything(launcher, extra, reason):
    result, log = launcher(**extra)
    assert result.returncode == 1 and json.loads(result.stdout)['reason'] == reason
    # Une exécution concurrente ne doit jamais être supprimée par la nouvelle.
    assert not any(line.startswith(('create ', 'rm ', 'volume rm')) for line in log.splitlines())


@pytest.mark.parametrize('host,dry,expected', [
    ('Darwin-x86_64', 'false', 'v2_docker_live.sh'),
    ('Darwin-arm64', 'false', 'v2_docker_live.sh'),
    ('Darwin-x86_64', 'true', 'scripts.v2_local_issue'),
    ('Linux-x86_64', 'false', 'scripts.v2_local_issue'),
])
def test_make_selects_controller_only_for_live_on_foreign_host(host, dry, expected):
    if shutil.which('make') is None:
        pytest.skip('make absent')
    out = subprocess.run(['make', '-n', 'run-agent', 'ISSUE=159', f'DRY_RUN={dry}',
                          f'V2_HOST_PLATFORM={host}'], cwd=ROOT, capture_output=True, text=True,
                         check=True, env={'PATH': os.environ['PATH']}).stdout
    assert expected in out


def test_controller_image_is_pinned_and_excludes_secrets():
    text = (ROOT / 'Dockerfile.v2-controller').read_text()
    pins = json.loads((ROOT / 'docker/base-images.json').read_text())
    assert pins['docker']['reference'] in text and '--require-hashes' in text
    ignore = (ROOT / 'Dockerfile.v2-controller.dockerignore').read_text().splitlines()
    assert ignore[1] == '*' and '**/.env*' in ignore and '**/*.key' in ignore

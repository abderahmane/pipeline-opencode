"""Qualification hors ligne du raccourci opérateur, sans vraie forge ni modèle."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import v2_local_issue as local


@pytest.mark.parametrize('issue', ['', '0', '-1', '1; echo bad', '1'*11, '01'])
def test_issue_explicit_and_validated(issue):
    with pytest.raises(ValueError, match='invalid-issue-number'):
        local.dispatch_env({}, None, issue, 'true', 'false')


@pytest.mark.parametrize('dry,publish,reason', [
    ('true', 'true', 'publication-incompatible-with-dry-run'),
    ('0', 'false', 'invalid-dispatch-boolean'),
    ('false', 'yes', 'invalid-dispatch-boolean'),
])
def test_invalid_modes(dry, publish, reason):
    with pytest.raises(ValueError, match=reason):
        local.dispatch_env({}, None, '123', dry, publish)


@pytest.mark.parametrize('dry,publish', [('true','false'), ('false','false'), ('false','true')])
def test_explicit_modes_override_ambient_dispatch(dry, publish, tmp_path):
    config = tmp_path / '.env'
    config.write_text('GITLAB_TOKEN=from-file\nMODEL_DEV=opencode/example\n'
                      'V2_AUTO_PREPARE=false\nPYTHONPATH=/untrusted\n'
                      'LD_PRELOAD=/untrusted\nDOCKER_HOST=tcp://untrusted\n'
                      'ISSUE_INPUT=999\nPUBLISH_INPUT=true\n')
    env = local.dispatch_env({
        'GITLAB_TOKEN': 'explicit', 'ISSUE_INPUT': '9', 'PUBLISH_INPUT': 'true',
        'CHECKPOINT_INPUT': 'true', 'RESUME_RUN_ID_INPUT': '123', 'BATCH_INPUT': 'true',
        'GITHUB_OUTPUT': 'old', 'GITHUB_SHA': 'old', 'RUNNER_TEMP': 'old',
    }, config, '123', dry, publish)
    assert env['GITLAB_TOKEN'] == 'explicit'
    assert env['MODEL_DEV'] == 'opencode/example'
    assert env['V2_AUTO_PREPARE'] == 'false'
    assert env['OPENCODE_RUNTIME'] == 'v2'
    assert env['ISSUE_INPUT'] == '123' and env['DRY_RUN_INPUT'] == dry
    assert env['PUBLISH_INPUT'] == publish and env['FEEDBACK_INPUT'] == publish
    assert env['CHECKPOINT_INPUT'] == env['BATCH_INPUT'] == 'false'
    assert env['RESUME_RUN_ID_INPUT'] == ''
    assert not {'PYTHONPATH','LD_PRELOAD','DOCKER_HOST','GITHUB_OUTPUT','GITHUB_SHA','RUNNER_TEMP'} & env.keys()


def test_default_auto_prepare_and_missing_config(tmp_path):
    assert local.dispatch_env({}, None, '1', 'true', 'false')['V2_AUTO_PREPARE'] == 'true'
    with pytest.raises(ValueError, match='operator-env-file-missing'):
        local.dispatch_env({}, tmp_path/'missing', '1', 'true', 'false')


@pytest.mark.parametrize('os_name,arch', [('darwin','x86_64'), ('darwin','arm64'),
                                         ('win32','AMD64'), ('linux','aarch64')])
def test_live_wrong_host_never_queries_docker(monkeypatch, os_name, arch):
    monkeypatch.setattr(local.sys, 'platform', os_name)
    monkeypatch.setattr(local.platform, 'machine', lambda: arch)
    monkeypatch.setattr(local, 'docker_query', lambda *a: pytest.fail('Docker queried'))
    with pytest.raises(ValueError, match='native-linux-amd64-required'):
        local.check_live_host({'PIPELINE_CGROUP_REQUIRED': 'false'})


@pytest.fixture
def linux_host(monkeypatch):
    monkeypatch.setattr(local.sys, 'platform', 'linux')
    monkeypatch.setattr(local.platform, 'machine', lambda: 'x86_64')


@pytest.mark.parametrize('info', ['linux/x86_64/1','linux/arm64/2','windows/x86_64/2'])
def test_live_cgroup_guard_even_with_offline_opt_out(linux_host, monkeypatch, info):
    monkeypatch.setattr(local, 'docker_query', lambda args, env: 'unix:///local' if args[0]=='context' else info)
    with pytest.raises(ValueError, match='linux-amd64-cgroup-v2-required'):
        local.check_live_host({'PIPELINE_CGROUP_REQUIRED':'false', 'PIPELINE_V2_INSTALLER_MODE':'offline-compatible'})


@pytest.mark.parametrize('name', ['DOCKER_HOST','DOCKER_CONTEXT'])
def test_remote_override_refused(linux_host, monkeypatch, name):
    monkeypatch.setattr(local, 'docker_query', lambda *a: pytest.fail('Docker queried'))
    with pytest.raises(ValueError, match='explicit-remote-docker-context-refused'):
        local.check_live_host({name: 'foreign'})


def test_nonlocal_context_refused(linux_host, monkeypatch):
    monkeypatch.setattr(local, 'docker_query', lambda *a: 'ssh://a')
    with pytest.raises(ValueError, match='docker-not-local'):
        local.check_live_host({})


def test_docker_precheck_without_credentials(linux_host, monkeypatch):
    seen = []
    def fake(args, **kwargs):
        seen.append(args)
        assert kwargs['env'] == {'PATH': '/bin'}
        result = {'context':'unix:///local','info':'linux/amd64/2','compose':'ok'}[args[1]]
        return subprocess.CompletedProcess(args, 0, result)
    monkeypatch.setattr(local.subprocess, 'run', fake)
    result = local.check_live_host({'PATH':'/bin','GITLAB_TOKEN':'secret','OPENROUTER_API_KEY':'secret'})
    assert result == {'docker_cgroup_version':2,'host_precheck':'CAPABILITIES_ONLY'}
    assert [x[1] for x in seen] == ['context','info','compose']


@pytest.mark.parametrize('dry,publish', [('true','false'), ('false','false'), ('false','true')])
def test_dispatch_uses_actions_same_motor_and_returncode(monkeypatch, tmp_path, dry, publish, capsys):
    seen = []
    def preflight(env):
        assert dry == 'false'
        seen.append('preflight')
    def run(args, **kwargs):
        seen.append('dispatch')
        assert args == [sys.executable,'-E','-m','scripts.v2_actions']
        assert kwargs['env']['ISSUE_INPUT'] == '123'
        assert kwargs['env']['DRY_RUN_INPUT'] == dry
        assert kwargs['env']['PUBLISH_INPUT'] == publish
        assert kwargs['env']['RUNNER_TEMP'] == str(tmp_path)
        assert kwargs['cwd'] == local.ROOT
        return subprocess.CompletedProcess(args, 7)
    monkeypatch.setattr(local, 'check_live_host', preflight)
    monkeypatch.setattr(local.tempfile, 'mkdtemp', lambda **kw: str(tmp_path))
    monkeypatch.setattr(local.subprocess, 'run', run)
    assert local.run('123', dry, publish, '') == 7
    assert seen == (['dispatch'] if dry == 'true' else ['preflight','dispatch'])
    assert str(tmp_path / 'pipeline-v2-summary.json') in capsys.readouterr().out


def test_blocked_live_writes_report_and_never_dispatches(monkeypatch, tmp_path):
    def refused(_env):
        raise local.LocalIssueError('linux-amd64-cgroup-v2-required')
    monkeypatch.setattr(local, 'check_live_host', refused)
    monkeypatch.setattr(local.tempfile, 'mkdtemp', lambda **kw: str(tmp_path))
    monkeypatch.setattr(local.subprocess, 'run', lambda *a,**kw: pytest.fail('Actions dispatched'))
    assert local.run('123','false','true','') == 1
    report = json.loads((tmp_path/'pipeline-v2-summary.json').read_text())
    assert report['status'] == 'BLOCKED'
    assert report['provider_called'] is report['published'] is report['production_ready'] is False


@pytest.mark.parametrize('target', ['run-agent', 'run-agent-v2'])
def test_make_launch_passes_values_without_shell_interpolation(tmp_path, target):
    shim = tmp_path/'python-shim'
    shim.write_text(f'#!{sys.executable}\nimport json, os, sys\n'
                    'print(json.dumps([sys.argv[1:], os.environ["V2_LOCAL_ISSUE"], '
                    'os.environ["V2_LOCAL_DRY_RUN"], os.environ["V2_LOCAL_PUBLISH"], '
                    'os.environ["V2_LOCAL_ENV_FILE"]]))\n')
    shim.chmod(0o700)
    env = {k:v for k,v in os.environ.items() if k not in ('MAKEFLAGS','MFLAGS','RUNTIME','V2_CONFIG')}
    result = subprocess.run(['make',target,'RUNTIME=v2','ISSUE=123',
                             'DRY_RUN=false','PUBLISH=false','V2_ENV_FILE=some file',
                             f'PYTHON={shim}'], cwd=local.ROOT, env=env,
                            capture_output=True, text=True, timeout=20, check=True)
    row = next(json.loads(line) for line in result.stdout.splitlines() if line.startswith('['))
    assert row == [['-m','scripts.v2_local_issue'],'123','false','false','some file']


def test_make_conflicting_issue_and_profile_exits_before_dispatch():
    result = subprocess.run(['make','run-agent-v2','ISSUE=123','V2_CONFIG=profile.json','PYTHON=false'],
                            cwd=Path(local.ROOT), capture_output=True, text=True, timeout=20)
    assert result.returncode and 'mutuellement exclusifs' in result.stderr


def test_make_never_inherits_live_authority_from_environment(tmp_path):
    shim = tmp_path/'python-shim'
    shim.write_text(f'#!{sys.executable}\nimport os\n'
                    'print("MODE=" + os.environ["V2_LOCAL_DRY_RUN"] + "/" + os.environ["V2_LOCAL_PUBLISH"])\n')
    shim.chmod(0o700)
    env = {k:v for k,v in os.environ.items() if k not in ('MAKEFLAGS','MFLAGS','RUNTIME','V2_CONFIG')}
    env.update(DRY_RUN='false', PUBLISH='true')
    result = subprocess.run(['make','run-agent-v2','ISSUE=123',f'PYTHON={shim}'],
                            cwd=local.ROOT, env=env, capture_output=True, text=True,
                            timeout=20, check=True)
    assert 'MODE=true/false' in result.stdout

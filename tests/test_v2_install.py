"""R12.0 local installer contract, no Docker daemon or Internet required."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from opencode_pipeline.v2_docker import DockerError
from scripts import v2_install as install


class FakeDocker:
    def __init__(self):
        self.expected = install.expected_images()
        self.images = set()
        self.refs = {}
        self.pulls = []
        self.commands = []
        self.raw = b'logs\n'+json.dumps({'status': install.SMOKE_STATUS,
            'production_ready': False, 'full_ecc_qualified': False}, indent=2).encode()+b'\n'
        self.rc = 0

    def image(self, image):
        if image not in self.images:
            raise DockerError('docker-command-failed:image')

    def inspect(self, *args):
        ref = args[-1]
        image = self.refs.get(ref, ref)
        self.image(image)
        return {'Id': image, 'Os': 'linux', 'Architecture': 'amd64',
                'RepoDigests': [ref] if ref in self.refs else [],
                'Config': {'User': '1000:1000', 'Entrypoint': ['/opt/ecc-port/boot-r105.sh']}}

    def command(self, *args, **kwargs):
        self.commands.append(args)
        if args[0] == 'pull':
            ref = args[-1]
            self.pulls.append(ref)
            self.images.add(self.refs[ref])
        return b''

    def result(self, *args, **kwargs):
        self.commands.append(args)
        if args[0] == 'inspect':
            return 1, b''
        return self.rc, self.raw


def refs(docker):
    row = {role: f'registry.example.invalid/team/{role}@sha256:'+'a'*64 for role in docker.expected}
    docker.refs = {ref: docker.expected[role] for role, ref in row.items()}
    return row


def test_registry_exact_only(tmp_path):
    docker = FakeDocker()
    mapping = refs(docker)
    p = tmp_path/'map.json'
    p.write_text(json.dumps(mapping))
    assert install.restore(docker, install.registry_map(p)) == install.LINUX_IMAGE
    assert set(docker.images) == set(docker.expected.values())
    assert len(docker.pulls) == 4  # helper and test share an exact ID
    docker.pulls.clear()
    install.restore(docker, mapping)
    assert not docker.pulls


@pytest.mark.parametrize('bad', ['registry.example.invalid/team/agent:latest', 'https://example.invalid/a',
                                 '-bad@sha256:'+'a'*64, 'registry.example.invalid/a@sha256:abcd'])
def test_registry_rejects_mutable_or_invalid(tmp_path, bad):
    mapping = refs(FakeDocker())
    mapping['agent'] = bad
    p = tmp_path/'map.json'
    p.write_text(json.dumps(mapping))
    with pytest.raises(ValueError, match='registry-map'):
        install.registry_map(p)


def test_registry_does_not_grant_new_identity():
    docker = FakeDocker()
    mapping = refs(docker)
    docker.refs[mapping['agent']] = 'sha256:'+'f'*64
    with pytest.raises(ValueError, match='registry-image-id-mismatch'):
        install.restore(docker, mapping)
    assert docker.expected['agent'] not in docker.images


def test_smoke_is_offline_and_checks_final_json():
    docker = FakeDocker()
    docker.images.add(install.LINUX_IMAGE)
    proof = install.smoke(docker, install.LINUX_IMAGE)
    assert proof['status'] == install.SMOKE_STATUS
    cmd = docker.commands[0]
    assert cmd[0]=='run' and '--pull=never' in cmd and '--read-only' in cmd
    assert cmd[cmd.index('--network')+1] == 'none'
    assert '--mount' not in cmd and '--entrypoint' not in cmd
    assert cmd[-1] == install.LINUX_IMAGE


@pytest.mark.parametrize('rc,raw', [(1, None), (0,b'PASS_R105_PACKAGED_OFFLINE'),
    (0,b'{"status":"PASS_R105_PACKAGED_OFFLINE","production_ready":true,"full_ecc_qualified":false}'),
    (0,b'{"status":"PASS_R105_PACKAGED_OFFLINE","production_ready":false,"full_ecc_qualified":false}\nextra')])
def test_smoke_refuses_incomplete(rc, raw):
    docker = FakeDocker()
    docker.images.add(install.LINUX_IMAGE)
    docker.rc = rc
    if raw is not None:
        docker.raw = raw
    with pytest.raises(ValueError, match='smoke-failed'):
        install.smoke(docker, install.LINUX_IMAGE)


def archive(path, payload, *, symlink=False):
    with tarfile.open(path,'w:gz') as tar:
        m = tarfile.TarInfo('package/bin/opencode')
        if symlink:
            m.type = tarfile.SYMTYPE
            m.linkname = '/etc/passwd'
            tar.addfile(m)
        else:
            m.size = len(payload)
            tar.addfile(m, io.BytesIO(payload))


def test_extract_exact_member(tmp_path):
    path = tmp_path/'a.tgz'
    payload = b'abc'
    archive(path, payload)
    target = tmp_path/'opencode'
    install.extract_member(path,'package/bin/opencode',target,hashlib.sha256(payload).hexdigest())
    assert target.read_bytes() == payload and target.stat().st_mode & 0o777 == 0o500


def test_extract_rejects_bad_digest_and_symlink(tmp_path):
    path = tmp_path/'a.tgz'
    target = tmp_path/'opencode'
    archive(path,b'abc')
    with pytest.raises(ValueError,match='digest'):
        install.extract_member(path,'package/bin/opencode',target,'a'*64)
    assert not target.exists()
    archive(path,b'',symlink=True)
    with pytest.raises(ValueError,match='member'):
        install.extract_member(path,'package/bin/opencode',target,'a'*64)
    assert not target.exists()


def test_npm_archive_and_binary_hashes(tmp_path, monkeypatch):
    data = b'\x7fELF\x02\x01' + bytes(12) + b'\x3e\x00' + b'test'
    source = tmp_path/'source.tgz'
    archive(source,data)
    lock = tmp_path/'lock.json'
    sha512 = 'sha512-'+base64.b64encode(hashlib.sha512(source.read_bytes()).digest()).decode()
    row = {'packages': {install.PLATFORM_PACKAGE: {'version':'2.3.0','resolved':install.PLATFORM_URL,'integrity':sha512}}}
    lock.write_text(json.dumps(row))
    monkeypatch.setattr(install,'LOCK',lock)
    monkeypatch.setattr(install,'BINARY_SHA',hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(install,'download',lambda url,target,maximum: target.write_bytes(source.read_bytes()))
    assert install.obtain_binary(tmp_path).read_bytes() == data
    assert not (tmp_path/'platform.tgz').exists()
    (tmp_path/'opencode').unlink()
    row['packages'][install.PLATFORM_PACKAGE]['integrity']='sha512-'+'A'*86+'=='
    lock.write_text(json.dumps(row))
    with pytest.raises(ValueError,match='npm-archive-integrity'):
        install.obtain_binary(tmp_path)
    assert not (tmp_path/'opencode').exists()


def make(*args):
    env = dict(os.environ)
    for key in ('MAKEFLAGS','MFLAGS','RUNTIME','V2_CONFIG','V2_AUTHORIZE'):
        env.pop(key,None)
    return subprocess.run(['make','-n',*args],cwd=install.ROOT,env=env,text=True,capture_output=True,timeout=20)


@pytest.mark.parametrize('target', ['build','build-v2','install-v2'])
def test_make_v2_build(target):
    proc = make(target)
    assert proc.returncode == 0 and 'scripts.v2_install build' in proc.stdout
    assert 'docker compose' not in proc.stdout and 'opencode-pipeline .' not in proc.stdout


@pytest.mark.parametrize('args', [('build-v1',),('build','RUNTIME=v1'),('build','RUNTIME=v1','ECC_SHIELD_BUILD=warn')])
def test_make_v1(args):
    proc = make(*args)
    assert proc.returncode == 0 and '-t opencode-pipeline .' in proc.stdout
    assert 'scripts.v2_install' not in proc.stdout
    if 'ECC_SHIELD_BUILD=warn' in args:
        assert '--build-arg ECC_SHIELD_BUILD=warn' in proc.stdout


def test_make_v2_no_model_without_explicit_authorization():
    assert 'scripts.v2_install smoke' in make('run-agent').stdout
    assert '--authorize-local-provider' not in make('run-agent','V2_CONFIG=/tmp/profile').stdout
    assert '--authorize-local-provider' in make('run-agent','V2_CONFIG=/tmp/profile','V2_AUTHORIZE=1').stdout
    assert 'pipeline-check' in make('agent-up','V2_CONFIG=/tmp/profile').stdout
    assert 'docker compose' not in make('agent-up').stdout


def test_make_legacy_options():
    result = make('agent-up-v1','FLUTTER=1','SCANNER=1')
    assert result.returncode == 0 and 'docker-compose.flutter.yml' in result.stdout and 'docker-compose.scanner.yml' in result.stdout
    assert make('build','RUNTIME=oops').returncode != 0
    assert make('build','RUNTIME=%').returncode != 0


def test_make_force_source():
    assert '--from-source' in make('build','V2_FROM_SOURCE=1').stdout
    assert '--registry-map "/tmp/registry.json"' in make('build','V2_REGISTRY_MAP=/tmp/registry.json').stdout


def test_build_source_keeps_v1_tag_and_offline_ecc(tmp_path, monkeypatch):
    base, candidate = 'sha256:'+'1'*64, 'sha256:'+'2'*64
    calls = []

    class Builder(FakeDocker):
        def __init__(self):
            super().__init__()
            self.images = {base,candidate}
            self.refs = {install.BASE_TAG:base}

        def command(self,*args,**kwargs):
            self.commands.append(args)
            if args[0] == 'tag':
                self.refs[args[2]] = args[1]
            return b''

        def inspect(self,*args):
            result = super().inspect(*args)
            result['RootFS'] = {'Layers':['sha256:'+'a'*64] + (['sha256:'+'b'*64] if result['Id']==candidate else [])}
            return result

    docker = Builder()
    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ['git','archive']:
            assert cmd[-1] == 'a'*40
            kw['stdout'].write(b'source tar')
        elif cmd[:2] == ['docker','build']:
            iid = Path(cmd[cmd.index('--iidfile')+1])
            if '--network' not in cmd:
                assert kw['stdin'].read() == b'source tar'
                assert cmd[cmd.index('-t')+1] == install.BASE_TAG
                assert '--build-arg' in cmd and 'ECC_SHIELD_BUILD=strict' in cmd
                iid.write_text(base)
            else:
                assert cmd[cmd.index('--network')+1]=='none'
                assert '--pull=false' in cmd
                assert 'org.opencode.r120.source='+'a'*40 in cmd
                assert Path(cmd[-1],'opencode').read_bytes() == b'binary'
                iid.write_text(candidate)
        else:
            pytest.fail('unexpected command')
        return subprocess.CompletedProcess(cmd,0)
    monkeypatch.setattr(install.subprocess,'run',run)
    monkeypatch.setattr(install,'host_env',lambda: {})
    monkeypatch.setattr(install,'build_context',lambda ctx: (ctx/'Dockerfile').write_text('recipe'))
    monkeypatch.setattr(install,'obtain_binary',lambda ctx: (ctx/'opencode').write_bytes(b'binary'))
    assert install.build_image(docker,'a'*40,tmp_path)==candidate
    assert len(calls)==3
    assert not any('opencode-pipeline:latest' in arg for cmd in calls for arg in cmd)
    assert docker.commands[-1][:2]==('image','rm')


@pytest.mark.parametrize('target', ['build', 'run-agent', 'agent-up', 'check-agent', 'run-agent-v2'])
@pytest.mark.parametrize('option', ['ARGS=--task-file /tmp/task', 'FLUTTER=1', 'SCANNER=1', 'OMNIROUTE=1'])
def test_v2_rejects_ignored_v1_options(target, option):
    result = make(target, option)
    assert result.returncode != 0
    assert 'RUNTIME=v1' in result.stderr
    assert 'scripts.v2_install' not in result.stdout


def test_v1_alias_accepts_legacy_options():
    result = make('run-agent-v1', 'ARGS=--task-file /tmp/task', 'FLUTTER=1', 'SCANNER=1')
    assert result.returncode == 0 and '--task-file /tmp/task' in result.stdout
    assert 'docker-compose.flutter.yml' in result.stdout and 'docker-compose.scanner.yml' in result.stdout


def test_historical_restore_never_admits_current_policy(monkeypatch, tmp_path):
    docker = FakeDocker()
    docker.images.update(docker.expected.values())
    lock = install.setup.read_historical_lock(install.setup.QUALIFIED / 'agent-image.lock.json', install.setup.QUALIFIED / 'seccomp.json')
    scanner = tmp_path / 'gitleaks'
    scanner.write_bytes(b'fixture')
    monkeypatch.setattr(install.setup, 'scanner_candidates', lambda *_: [scanner])
    monkeypatch.setattr(install, 'scanner_identity', lambda path, expected: None)
    monkeypatch.setattr(install.setup, 'executable_platform', lambda path: True)
    assert lock['policy_key'] != install.setup.policy_key()
    report = install.availability(docker)
    assert report['missing_admitted_images'] == []
    assert report['verified_scanner'] == str(scanner)
    assert report['historical_lock_matches_current_policy'] is False
    assert report['pipeline_resources_present'] is False
    assert report['production_ready'] is False


class HostDocker:
    def __init__(self, os_type='linux', architecture='x86_64', cgroup=2):
        self.info = {'OSType': os_type, 'Architecture': architecture, 'CgroupVersion': cgroup}

    def command(self, *args, **kwargs):
        assert args == ('info', '--format', '{{json .}}')
        return json.dumps(self.info).encode()


@pytest.mark.parametrize('host_platform,required,allowed', [
    ('linux', None, True), ('linux', 'false', True),
    ('darwin', None, False), ('darwin', '', False), ('darwin', 'true', False),
    ('darwin', 'false', True), ('win32', 'false', False),
])
def test_host_cgroup_switch(monkeypatch, host_platform, required, allowed):
    monkeypatch.setattr(install.sys, 'platform', host_platform)
    monkeypatch.setattr(install.platform, 'machine', lambda: 'x86_64')
    monkeypatch.delenv('PIPELINE_CGROUP_REQUIRED', raising=False)
    if required is not None:
        monkeypatch.setenv('PIPELINE_CGROUP_REQUIRED', required)
    if not allowed:
        with pytest.raises(ValueError, match='linux-amd64-python311-required'):
            install.host(HostDocker())
    else:
        row = install.host(HostDocker())
        assert row['docker_cgroup_version'] == 2
        assert row['native_linux_host'] is (host_platform == 'linux')
        assert row['host_cgroup_proven'] is False


@pytest.mark.parametrize('os_type,architecture,cgroup', [
    ('windows', 'x86_64', 2), ('linux', 'aarch64', 2), ('linux', 'x86_64', 1),
    ('linux', 'x86_64', None),
])
def test_mac_switch_never_bypasses_daemon_cgroup(monkeypatch, os_type, architecture, cgroup):
    monkeypatch.setenv('PIPELINE_V2_INSTALLER_MODE', 'strict')
    monkeypatch.setattr(install.sys, 'platform', 'darwin')
    monkeypatch.setattr(install.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setenv('PIPELINE_CGROUP_REQUIRED', 'false')
    with pytest.raises(ValueError, match='local-linux-amd64-cgroup-v2'):
        install.host(HostDocker(os_type, architecture, cgroup))


def test_cgroup_invalid_bool_fails(monkeypatch):
    monkeypatch.setenv('PIPELINE_CGROUP_REQUIRED', 'typo')
    with pytest.raises(ValueError, match='PIPELINE_CGROUP_REQUIRED'):
        install.host(HostDocker())


def test_make_cgroup_check_and_legacy_setup():
    assert 'scripts.v2_install cgroup-check' in make('cgroup-check', 'PIPELINE_CGROUP_REQUIRED=false').stdout
    assert 'sudo mkdir' in make('cgroup-setup', 'RUNTIME=v1').stdout


def test_mac_installer_check_never_claims_admission(monkeypatch, capsys):
    monkeypatch.setattr(install.sys, 'platform', 'darwin')
    monkeypatch.setattr(install.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setenv('PIPELINE_CGROUP_REQUIRED', 'false')
    monkeypatch.setattr(install, 'Docker', HostDocker)
    monkeypatch.setattr(install, 'image_id', lambda *args: install.LINUX_IMAGE)
    monkeypatch.setattr(install, 'verify_installed', lambda *args: None)
    monkeypatch.setattr(install, 'availability', lambda *args: {
        'pipeline_resources_present': True, 'historical_lock_matches_current_policy': True,
        'production_ready': False,
    })
    monkeypatch.setattr(install.sys, 'argv', ['v2_install', 'check'])
    assert install.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report['image_admitted_for_pipeline'] is False
    assert report['pipeline_resources_present'] is False
    assert report['host_cgroup_proven'] is False
    assert report['production_ready'] is False


@pytest.mark.parametrize('platform_name', ['linux', 'darwin'])
@pytest.mark.parametrize('mode,allowed', [('strict', False), ('offline-compatible', True)])
def test_cgroup_v1_offline_opt_in(monkeypatch, platform_name, mode, allowed):
    monkeypatch.setattr(install.sys, 'platform', platform_name)
    monkeypatch.setattr(install.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setenv('PIPELINE_CGROUP_REQUIRED', 'false')
    monkeypatch.setenv('PIPELINE_V2_INSTALLER_MODE', mode)
    if not allowed:
        with pytest.raises(ValueError, match='local-linux-amd64-cgroup-v2'):
            install.host(HostDocker(cgroup=1))
        return
    row = install.host(HostDocker(cgroup=1))
    assert row['docker_cgroup_version'] == 1
    assert row['docker_cgroup_v2_available'] is False
    assert row['host_cgroup_proven'] is False
    assert row['scope'] == 'cgroup-v1-offline-installer-only'


def test_cgroup_v1_never_admitted(monkeypatch, capsys):
    monkeypatch.setattr(install.sys, 'platform', 'linux')
    monkeypatch.setattr(install.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setenv('PIPELINE_V2_INSTALLER_MODE', 'offline-compatible')
    monkeypatch.setattr(install, 'Docker', lambda: HostDocker(cgroup=1))
    monkeypatch.setattr(install, 'image_id', lambda *args: install.LINUX_IMAGE)
    monkeypatch.setattr(install, 'verify_installed', lambda *args: None)
    monkeypatch.setattr(install, 'availability', lambda *args: {
        'pipeline_resources_present': True, 'historical_lock_matches_current_policy': True,
        'production_ready': False,
    })
    monkeypatch.setattr(install.sys, 'argv', ['v2_install', 'check'])
    assert install.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report['image_admitted_for_pipeline'] is False
    assert report['pipeline_resources_present'] is False
    assert report['production_ready'] is False
    monkeypatch.setattr(install.sys, 'argv', ['v2_install', 'cgroup-check'])
    assert install.main() == 1
    assert json.loads(capsys.readouterr().out)['status'] == 'DOCKER_CGROUP_V1_OFFLINE_ONLY'


def test_installer_mode_invalid(monkeypatch):
    monkeypatch.setenv('PIPELINE_V2_INSTALLER_MODE', 'typo')
    with pytest.raises(ValueError, match='PIPELINE_V2_INSTALLER_MODE'):
        install.host(HostDocker())


def test_make_configurable_python():
    result = make('build-v2', 'PYTHON=/fixture/python')
    assert result.returncode == 0
    assert '/fixture/python -m scripts.v2_install build' in result.stdout
    result = make('test-deps', 'PYTHON=/fixture/python')
    assert result.returncode == 0
    assert 'sys.prefix != sys.base_prefix' in result.stdout
    assert '/fixture/python -m pip install --require-hashes' in result.stdout

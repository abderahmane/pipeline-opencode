"""Backend VM local : tests sans réseau, sans VM réelle ni fournisseur."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import v2_local_issue as local
from scripts import v2_vm_issue as vm

ENV = {'V2_VM_USER': 'operator', 'V2_VM_REPO': '/home/operator/project'}
SHA = 'a' * 40


@pytest.mark.parametrize('patch,reason', [
    ({'V2_VM_USER': 'root'}, 'vm-user-required-non-root'),
    ({'V2_VM_USER': '-oProxyCommand=bad'}, 'vm-user-required-non-root'),
    ({'V2_VM_PORT': '65536'}, 'vm-port-invalid'),
    ({'V2_VM_PORT': '22;bad'}, 'vm-port-invalid'),
    ({'V2_VM_REPO': 'relative'}, 'vm-absolute-path-required'),
    ({'V2_VM_REPO': '/home/../project'}, 'vm-absolute-path-required'),
    ({'V2_VM_PYTHON': 'python3'}, 'vm-absolute-path-required'),
    ({'V2_VM_ENV_FILE': 'relative'}, 'vm-env-file-absolute-path-required'),
    ({'V2_VM_IDENTITY': '/nonexistent/key'}, 'vm-ssh-identity-invalid'),
])
def test_invalid_vm_config(patch, reason):
    with pytest.raises(vm.VmError, match=reason):
        vm.vm_config(ENV | patch)


def test_fixed_loopback_pinned_ssh_and_filtered_environment(tmp_path):
    key = tmp_path/'key'
    key.write_text('fake')
    config = vm.vm_config(ENV | {'V2_VM_PORT':'2200', 'V2_VM_IDENTITY':str(key)})
    args = vm.ssh_args(config)
    assert args[-2:] == ['operator@127.0.0.1', 'python3 -I -']
    assert args[:5] == ['ssh','-F',os.devnull,'-T','-p']
    assert '2200' in args and str(key) in args
    assert 'StrictHostKeyChecking=yes' in args and 'ForwardAgent=no' in args
    assert 'ClearAllForwardings=yes' in args and 'ProxyCommand=none' in args
    assert vm.ssh_env({'PATH':'/bin', 'GITLAB_TOKEN':'secret', 'OPENROUTER_API_KEY':'secret',
                       'DOCKER_HOST':'foreign', 'SSH_AUTH_SOCK':'agent'}) == {'PATH':'/bin','SSH_AUTH_SOCK':'agent'}


@pytest.mark.parametrize('dry,publish', [('true','false'), ('false','false'), ('false','true')])
def test_dispatch_exact_once_and_payload_without_secret(monkeypatch, dry, publish):
    monkeypatch.setattr(vm,'local_commit',lambda _env:SHA)
    seen = []
    def ssh(args, **kwargs):
        seen.append(args)
        assert args[-2:] == ['operator@127.0.0.1','python3 -I -']
        source = kwargs['input']
        assert 'token-confidentiel-8712' not in source and 'GITLAB_TOKEN' not in kwargs['env']
        assert "'issue'" not in source.splitlines()[1]  # JSON data, not shell interpolation.
        namespace = {}
        exec('\n'.join(source.splitlines()[:2]), namespace)
        assert namespace['payload'] == {'repo':'/home/operator/project','python':'','env_file':'',
                                        'issue':'159','dry_run':dry,'publish':publish,'commit':SHA}
        return subprocess.CompletedProcess(args, 255)
    monkeypatch.setattr(vm.subprocess,'run',ssh)
    assert vm.run('159',dry,publish,ENV | {'GITLAB_TOKEN':'token-confidentiel-8712'}) == 255
    assert len(seen) == 1


def test_invalid_mode_or_dirty_checkout_never_connects(monkeypatch):
    def dirty(_env):
        raise vm.VmError('local-checkout-dirty-commit-required')
    monkeypatch.setattr(vm,'local_commit',dirty)
    monkeypatch.setattr(vm.subprocess,'run',lambda *a,**kw:pytest.fail('SSH attempted'))
    assert vm.run('159','true','true',ENV) == 1
    assert vm.run('159','false','true',ENV) == 1


@pytest.mark.parametrize('backend,dry,system,configured,expected', [
    ('native','false','darwin',True,'native'),
    ('auto','true','darwin',True,'native'),
    ('auto','false','darwin',False,'native'),
    ('auto','false','darwin',True,'vm'),
    ('auto','false','linux',True,'native'),
    ('vm','true','darwin',True,'vm'),
])
def test_backend_selection(monkeypatch, backend, dry, system, configured, expected):
    monkeypatch.setattr(local.sys,'argv',['local','--backend',backend,'--dry-run',dry,'--issue','159'])
    monkeypatch.setattr(local.sys,'platform',system)
    monkeypatch.setattr(local.platform,'machine',lambda:'x86_64')
    monkeypatch.delenv('V2_VM_USER',raising=False)
    monkeypatch.delenv('V2_VM_REPO',raising=False)
    if configured:
        monkeypatch.setenv('V2_VM_USER','operator')
        monkeypatch.setenv('V2_VM_REPO','/home/operator/project')
    monkeypatch.setattr(local,'run',lambda *args:10)
    monkeypatch.setattr(vm,'run',lambda *args:20)
    assert local.main() == (10 if expected=='native' else 20)


@pytest.mark.skipif(sys.platform != 'linux', reason='bootstrap Linux exécuté en simulation Linux')
@pytest.mark.parametrize('failure,expected', [
    ('','0'), ('revision','vm-checkout-commit-mismatch'), ('dirty','vm-checkout-dirty'),
    ('mode','vm-env-file-not-private'), ('tracked','vm-env-file-tracked'),
    ('root','vm-non-root-user-required'), ('lock','vm-already-running-or-lock-unavailable'),
])
def test_remote_bootstrap_executes_native_only_after_guards(monkeypatch, tmp_path, capsys, failure, expected):
    import fcntl
    repo = tmp_path/'engine'
    repo.mkdir()
    env_file = repo/'.env'
    env_file.write_text('GITLAB_TOKEN=vm-secret')
    env_file.chmod(0o644 if failure=='mode' else 0o600)
    python = tmp_path/'python'
    python.touch()
    python.chmod(0o700)
    monkeypatch.setattr(Path,'home',lambda:tmp_path)
    monkeypatch.setattr(os,'geteuid',lambda:0 if failure=='root' else 1000)
    monkeypatch.setattr(vm.subprocess,'run',lambda *a,**kw:pytest.fail('unset mock'))
    if failure=='lock':
        def busy(*_args):
            raise BlockingIOError()
        monkeypatch.setattr(fcntl,'flock',busy)
    calls = []
    def execute(args, **kwargs):
        if args[0]=='git':
            cmd = args[3:]
            if cmd == ['rev-parse','--show-toplevel']:
                output = str(repo)
            elif cmd == ['rev-parse','HEAD']:
                output = 'b'*40 if failure=='revision' else SHA
            elif cmd[:1] == ['status']:
                output = ' M file' if failure=='dirty' else ''
            elif cmd[:1] == ['ls-files']:
                output = '.env' if failure=='tracked' else ''
            else:
                pytest.fail('unexpected git')
            return subprocess.CompletedProcess(args,0,output)
        if args[:3] in ([str(python),'-E','-c'], [str(python),'-E','-m']) and (
                args[2]=='-c' or args[3] in ('pip','scripts.v2_runtime_smoke')):
            assert 'GITLAB_TOKEN' not in kwargs['env'] and kwargs['cwd'] == repo
            return subprocess.CompletedProcess(args,0)
        calls.append(args)
        assert args == [str(python),'-E','-m','scripts.v2_local_issue','--backend','native',
                        '--issue','159','--dry-run','false','--publish','true','--env-file',str(env_file)]
        assert 'GITLAB_TOKEN' not in kwargs['env'] and kwargs['cwd'] == repo
        return subprocess.CompletedProcess(args,0)
    monkeypatch.setattr(vm.subprocess,'run',execute)
    payload = {'repo':str(repo),'python':str(python),'env_file':'','issue':'159',
               'dry_run':'false','publish':'true','commit':SHA}
    with pytest.raises(SystemExit) as ex:
        exec(compile(vm.payload_source(payload),'<vm-bootstrap>','exec'),{})
    assert ex.value.code == (0 if not failure else 1)
    assert len(calls) == (0 if failure else 1)
    if failure:
        assert expected in capsys.readouterr().out


@pytest.mark.parametrize('row,expected', [
    ({'status':'PASS','issue':159,'published':True,
      'mr_url':'https://gitlab.com/group/project/-/merge_requests/7'},0),
    ({'status':'PASS','issue':159,'published':False},1),
    ({'status':'PASS','issue':158,'published':True,
      'mr_url':'https://gitlab.com/group/project/-/merge_requests/7'},1),
    ({'status':'PASS','issue':159,'published':True,
      'mr_url':'https://foreign.invalid/group/project/-/merge_requests/7'},1),
    ({'status':'PASS','issue':159,'published':True,
      'mr_url':'https://gitlab.com/group/project'},1),
    (None,1),
])
def test_publish_requires_actual_verified_mr_report(monkeypatch,tmp_path,row,expected):
    monkeypatch.setattr(local,'check_live_host',lambda _env:{})
    monkeypatch.setattr(local.tempfile,'mkdtemp',lambda **_kw:str(tmp_path))
    monkeypatch.setenv('GITLAB_URL','https://gitlab.com')
    def execute(args, **kwargs):
        if row is not None:
            (tmp_path/'pipeline-v2-summary.json').write_text(json.dumps(row))
        return subprocess.CompletedProcess(args,0)
    monkeypatch.setattr(local.subprocess,'run',execute)
    assert local.run('159','false','true','') == expected


def test_make_vm_backend_explicit(tmp_path):
    shim = tmp_path/'python-shim'
    shim.write_text(f'#!{sys.executable}\nimport os\nprint("BACKEND="+os.environ["V2_LOCAL_BACKEND"])\n')
    shim.chmod(0o700)
    env = {k:v for k,v in os.environ.items() if k not in ('MAKEFLAGS','MFLAGS','RUNTIME','V2_CONFIG')}
    result = subprocess.run(['make','run-agent-v2','ISSUE=159','V2_BACKEND=vm',
                             f'PYTHON={shim}'],cwd=local.ROOT,env=env,capture_output=True,text=True,
                            timeout=20,check=True)
    assert 'BACKEND=vm' in result.stdout


@pytest.mark.skipif(sys.platform != 'linux' or sys.prefix == sys.base_prefix
                    or (hasattr(os, 'geteuid') and os.geteuid() == 0),
                    reason='recette subprocess locale avec venv Linux non-root')
def test_private_bundle_and_real_bootstrap_subprocess(tmp_path):
    """Vrai Git, bundle, clone, venv et subprocess; faux moteur sans réseau."""
    import importlib.metadata

    # La CI de régression peut utiliser un autre jeu de dépendances. La recette
    # du lock réel exige les mêmes versions épinglées que le moteur.
    lock = local.ROOT/'requirements.lock'
    pins = [line.split()[0] for line in lock.read_text().splitlines()
            if line and not line[0].isspace() and not line.startswith('#')]
    try:
        if not all(importlib.metadata.version(pin.split('==')[0])==pin.split('==')[1]
                   for pin in pins):
            pytest.skip('dépendances runtime non verrouillées dans cet environnement')
    except importlib.metadata.PackageNotFoundError:
        pytest.skip('dépendances runtime non installées')
    home = tmp_path/'home'
    home.mkdir()
    source = tmp_path/'source'
    source.mkdir()
    (source/'scripts').mkdir()
    (source/'scripts'/'v2_local_issue.py').write_text(
        'import sys\nassert "--backend" in sys.argv and "native" in sys.argv\n'
        'assert "159" in sys.argv and "--publish" in sys.argv\n'
        'print("OFFLINE_FIXTURE_DISPATCHED")\n')
    (source/'scripts'/'v2_runtime_smoke.py').write_text('print("OFFLINE_IMPORT_FIXTURE")\n')
    (source/'requirements.lock').write_bytes(lock.read_bytes())
    (source/'.gitignore').write_text('.env\n__pycache__/\n')
    env = vm.ssh_env(dict(os.environ)) | {'HOME':str(home), 'GIT_CONFIG_NOSYSTEM':'1',
         'GIT_CONFIG_GLOBAL':os.devnull, 'GIT_CONFIG_SYSTEM':os.devnull}
    def git(cwd,*args):
        return subprocess.check_output(['git',*args],cwd=cwd,env=env,
                                       text=True,stderr=subprocess.DEVNULL,timeout=20).strip()
    git(source,'init')
    git(source,'add','.')
    git(source,'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-m','fixture')
    commit=git(source,'rev-parse','HEAD')
    bundle=tmp_path/'engine.bundle'
    git(source,'bundle','create',str(bundle),'HEAD')
    repo=tmp_path/'vm-checkout'
    git(tmp_path,'clone',str(bundle),str(repo))
    assert git(repo,'rev-parse','HEAD')==commit
    (repo/'.env').write_text('GITLAB_TOKEN=offline-fixture\n')
    (repo/'.env').chmod(0o600)
    payload={'repo':str(repo),'python':sys.executable,'env_file':'','issue':'159',
             'dry_run':'false','publish':'true','commit':commit}
    result=subprocess.run([sys.executable,'-I','-'],input=vm.payload_source(payload),
                          env=env,text=True,capture_output=True,timeout=60,check=False)
    assert result.returncode==0,(result.stdout,result.stderr)
    assert 'OFFLINE_FIXTURE_DISPATCHED' in result.stdout
    assert 'OFFLINE_IMPORT_FIXTURE' in result.stdout
    assert 'No broken requirements found' in result.stdout
    assert 'offline-fixture' not in result.stdout

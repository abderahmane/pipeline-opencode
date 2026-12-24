import io
import os
import tarfile

import pytest

from opencode_pipeline.v2_confinement import (
    ENV,
    AgentProfile,
    attest,
    classify_name,
    docker_args,
    expected_inspect,
    restrict_seccomp,
    seccomp_digest,
)
from opencode_pipeline.v2_output_guard import inspect_export, validate_archive
from opencode_pipeline.v2_worktree_guard import pack_tree


@pytest.fixture
def profile():
    return AgentProfile('sha256:' + 'a'*64, 'lot9-test-net', 'lot9-test-vol')


def inspect_row(p):
    return {'HostConfig': {**expected_inspect(p), 'CapDrop': ['ALL'], 'CapAdd': [],
                           'SecurityOpt': ['no-new-privileges:true'], 'PidMode': '',
                           'PublishAllPorts': False, 'LogConfig': {'Type': 'none'},
                           'Ulimits': [{'Name': 'fsize', 'Soft': p.fsize, 'Hard': p.fsize},
                                       {'Name': 'nofile', 'Soft': 1024, 'Hard': 1024}]},
            'Config': {'User': '1000:1000', 'WorkingDir': '/work',
                       'Env': [f'{k}={v}' for k, v in ENV.items()]},
            'Image': p.image_digest,
            'Mounts': [{'Type': 'volume', 'Name': p.volume, 'Destination': '/work', 'RW': True}]}


def test_argv_and_attestation(profile):
    args = docker_args(profile)
    assert '--read-only' in args and '--cap-drop' in args and '--pull' in args
    assert '--privileged' not in args and '--cap-add' not in args and '-v' not in args
    assert 'type=volume,src=lot9-test-vol,dst=/work,volume-nocopy' in args
    assert attest(inspect_row(profile), profile) == []


@pytest.mark.parametrize('key,value', [('ReadonlyRootfs', False), ('CapDrop', []), ('CapAdd', ['SYS_ADMIN']),
    ('Privileged', True), ('NetworkMode', 'host'), ('PidMode', 'host'), ('Memory', 0),
    ('Binds', ['/host:/mnt']), ('PortBindings', {'80/tcp': []}), ('SecurityOpt', ['seccomp=unconfined'])])
def test_inspect_mutations(profile, key, value):
    row = inspect_row(profile)
    row['HostConfig'][key] = value
    assert attest(row, profile)


def test_extra_mount_and_env(profile):
    row = inspect_row(profile)
    row['Mounts'].append({'Type': 'bind', 'Destination': '/host'})
    row['Config']['Env'].append('OPENAI_API_KEY=fake')
    assert {'mount-inventory', 'env-inventory'} <= set(attest(row, profile))


@pytest.mark.parametrize('kwargs', [{'uid': 0}, {'network': 'host'}, {'volume': '/etc'}, {'image_digest': 'latest'}, {'pids': 0}])
def test_profile_mutants(kwargs):
    args = {'image_digest': 'sha256:'+'b'*64, 'network': 'test', 'volume': 'vol'}
    with pytest.raises(ValueError):
        AgentProfile(**(args | kwargs))


def test_seccomp(profile):
    base = {'defaultAction': 'SCMP_ACT_ERRNO', 'syscalls': [{'names': ['read', 'symlink', 'linkat'], 'action': 'SCMP_ACT_ALLOW'}]}
    restricted = restrict_seccomp(base)
    assert restricted['syscalls'][0]['names'] == ['read']
    assert len(base['syscalls'][0]['names']) == 3
    pinned = AgentProfile(profile.image_digest, profile.network, profile.volume, seccomp_sha256=seccomp_digest(restricted))
    with pytest.raises(ValueError, match='seccomp-profile-missing'):
        docker_args(pinned)
    assert 'seccomp=/tmp/trusted.json' in docker_args(pinned, seccomp_path='/tmp/trusted.json')
    with pytest.raises(ValueError):
        restrict_seccomp({'defaultAction': 'SCMP_ACT_ALLOW', 'syscalls': []})


@pytest.mark.parametrize('name', ['.git/config', 'src/.ENV', '.aws/config', '.docker/config.json', 'foo/ID_RSA.pub', 'x/secret.PEM', 'a/.env.example', 'Credentials-prod.JSON'])
def test_secret_names(name):
    assert classify_name(name) == 'exclude'


@pytest.mark.parametrize('name', ['/x', '../x', 'a//b', 'a/./b', 'a\nb', 'a\\b', 'a\x00b'])
def test_bad_names(name):
    assert classify_name(name) == 'refuse'


def test_pack_and_export(tmp_path):
    (tmp_path / 'file').write_text('safe')
    (tmp_path / '.env').write_text('synthetic secret')
    (tmp_path / '.git').mkdir()
    (tmp_path / '.git' / 'config').write_text('synthetic git config')
    raw, input_report = pack_tree(tmp_path)
    assert b'synthetic secret' not in raw and b'synthetic git config' not in raw
    assert input_report['excluded_count'] == 2
    assert input_report['runtime_confinement_proved'] is False
    assert inspect_export(raw, input_report['manifest'])['changed'] == []
    (tmp_path / 'file').write_text('new')
    changed, _ = pack_tree(tmp_path)
    assert inspect_export(changed, input_report['manifest'])['changed'] == ['file']


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'fifo', 'alias', 'unicode-alias', 'setuid'])
def test_pack_refuses_bad_tree(tmp_path, kind):
    (tmp_path / 'base').write_text('safe')
    if kind == 'symlink':
        (tmp_path / 'alias').symlink_to('base')
    elif kind == 'hardlink':
        os.link(tmp_path / 'base', tmp_path / 'alias')
    elif kind == 'fifo':
        os.mkfifo(tmp_path / 'alias')
    elif kind == 'alias':
        if (tmp_path / 'BASE').exists():
            pytest.skip('filesystem coalesces case aliases; archive collision tested separately')
        (tmp_path / 'BASE').write_text('different')
    elif kind == 'unicode-alias':
        (tmp_path / 'é').touch()
        if (tmp_path / 'e\u0301').exists():
            pytest.skip('filesystem coalesces Unicode aliases; archive collision tested separately')
        (tmp_path / 'e\u0301').touch()
    else:
        (tmp_path / 'base').chmod(0o4755)
    with pytest.raises(ValueError):
        pack_tree(tmp_path)


def tar(rows):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:', format=tarfile.USTAR_FORMAT) as archive:
        for info in rows:
            archive.addfile(info, io.BytesIO(b'x' * info.size) if info.isfile() else None)
    return buffer.getvalue()


@pytest.mark.parametrize('name,kind,mode', [('../escape', tarfile.REGTYPE, 0o644), ('/escape', tarfile.REGTYPE, 0o644),
    ('.git/config', tarfile.REGTYPE, 0o644), ('.env', tarfile.REGTYPE, 0o644),
    ('symlink', tarfile.SYMTYPE, 0o777), ('hardlink', tarfile.LNKTYPE, 0o644),
    ('fifo', tarfile.FIFOTYPE, 0o644), ('setuid', tarfile.REGTYPE, 0o4755)])
def test_export_bad_metadata(name, kind, mode):
    info = tarfile.TarInfo(name)
    info.type, info.mode = kind, mode
    assert not inspect_export(tar([info]), {})['ok']


@pytest.mark.parametrize('names', [('x', 'x'), ('x', 'X'), ('x', 'x/file'), ('A/file', 'a/other'), ('é', 'e\u0301')])
def test_export_collision(names):
    assert not inspect_export(tar([tarfile.TarInfo(n) for n in names]), {})['ok']


def test_archive_trailer():
    raw = tar([tarfile.TarInfo('file')])
    assert validate_archive(raw)
    with pytest.raises(ValueError):
        validate_archive(raw + raw)


def test_inspect_seccomp_mismatch(profile):
    base = {'defaultAction': 'SCMP_ACT_ERRNO', 'syscalls': []}
    pinned = AgentProfile(profile.image_digest, profile.network, profile.volume, seccomp_sha256=seccomp_digest(base))
    row = inspect_row(pinned)
    row['HostConfig']['SecurityOpt'].append('seccomp={}')
    assert 'host:seccomp-digest' in attest(row, pinned)
    row['HostConfig']['SecurityOpt'][-1] = 'seccomp=' + __import__('json').dumps(base)
    assert not attest(row, pinned)


def test_smoke_status_requires_all_witnesses():
    from scripts.v2_confined_run import EXPECTED_CHECKS, smoke_status

    checks = dict.fromkeys(EXPECTED_CHECKS, True)
    guard = {'ok': True, 'changed': ['canary.txt'], 'removed': []}
    assert smoke_status(checks, guard) == 'PASS'
    assert smoke_status(checks | {'root_write_blocked': False}, guard) == 'VIOLATION'
    assert smoke_status({'positive_write': True}, guard) == 'INCONCLUSIVE'
    assert smoke_status(checks, guard | {'removed': ['another']}) == 'VIOLATION'

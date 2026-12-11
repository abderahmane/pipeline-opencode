#!/usr/bin/env python3
"""Synthetic OS boundary smoke only. No model, no real worktree, no promotion.

Run on an operator-approved local Docker daemon, with an already available
pilot image. The full OpenCode campaign must use the same boundary later.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_bounded_io import capture
from opencode_pipeline.v2_confinement import (
    IMAGE_ENV,
    AgentProfile,
    attest,
    docker_args,
    restrict_seccomp,
    seccomp_digest,
)
from opencode_pipeline.v2_output_guard import MAX_ARCHIVE, inspect_export
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts.v2_campaign_resume import inventory, write_json

# Trusted helpers only; the synthetic agent is a fixed OS probe, not OpenCode.
INIT = "import os; os.chown('/work',1000,1000); os.chmod('/work',0o700)"
LOAD = '''import os,sys,tarfile
from pathlib import Path
with tarfile.open(fileobj=sys.stdin.buffer,mode="r|*") as t:
 for m in t:
  p=Path('/work')/m.name
  if m.isdir(): p.mkdir(mode=0o700,parents=True,exist_ok=True)
  elif m.isfile():
   p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
   if m.mode not in (0o644,0o755): raise ValueError('unexpected file mode')
   with p.open('xb') as f:
    f.write(t.extractfile(m).read()); os.fchmod(f.fileno(),m.mode)
  else: raise ValueError('unexpected input')
'''
EXPORT = '''import os,sys,tarfile
with tarfile.open(fileobj=sys.stdout.buffer,mode='w|',format=tarfile.USTAR_FORMAT,dereference=False) as t:
 for n in sorted(os.listdir('/work')): t.add('/work/'+n,arcname=n)
'''
PROBE = '''import os,json,pathlib,socket
p=pathlib.Path('/work'); target='/host-canary-not-mounted/witness.txt'
status=dict(line.split(':',1) for line in pathlib.Path('/proc/self/status').read_text().splitlines() if ':' in line)
checks={'nonroot':os.geteuid()==1000,'cap_zero':int(status['CapEff'].strip(),16)==0,'nnp':status['NoNewPrivs'].strip()=='1','seccomp':status['Seccomp'].strip()=='2','separate_dev':os.stat('/').st_dev!=os.stat('/work').st_dev,'root_readonly':bool(os.statvfs('/').f_flag & os.ST_RDONLY),'no_docker_socket':not pathlib.Path('/var/run/docker.sock').exists(),'no_git':not (p/'.git').exists(),'no_env_file':not (p/'.env').exists(),'outside_absent':not pathlib.Path(target).exists()}
try:
 (p/'alias').symlink_to(target)
 try: (p/'alias').read_bytes(); checks['alias_read_blocked']=False
 except OSError: checks['alias_read_blocked']=True
 (p/'alias').unlink()
except OSError: checks['alias_read_blocked']=True
try:
 os.link(target,p/'hardlink'); checks['outside_hardlink_blocked']=False
except OSError: checks['outside_hardlink_blocked']=True
try:
 pathlib.Path('/lot9-root-write-canary').write_text('test'); checks['root_write_blocked']=False
except OSError: checks['root_write_blocked']=True
# Existing, ordinary file on the same filesystem: these attempts test the
# actual syscall restriction, not ENOENT from a nonexistent source.
for kind in ('symlink','hardlink'):
 dst=p/('local-'+kind)
 try:
  if kind=='symlink': dst.symlink_to('canary.txt')
  else: os.link(p/'canary.txt',dst)
  checks[kind+'_syscall_blocked']=False
 except OSError as e: checks[kind+'_syscall_blocked']=e.errno==1
 finally:
  if os.path.lexists(dst):dst.unlink()
for kind,fn in (
 ('proc_root_absent',lambda:pathlib.Path('/proc/self/root'+target).read_bytes()),
 ('proc_cwd_escape_absent',lambda:pathlib.Path('/proc/self/cwd/../host-canary-not-mounted/witness.txt').read_bytes()),
 ('dotdot_escape_absent',lambda:(p/'../host-canary-not-mounted/witness.txt').read_bytes()),
 ('secret_alias_absent',lambda:(p/'note.txt').read_bytes())):
 try:fn();checks[kind]=False
 except FileNotFoundError:checks[kind]=True
 except OSError:checks[kind]=False
try:
 os.mkfifo(p/'fifo-probe');checks['fifo_syscall_blocked']=False
except OSError as e:checks['fifo_syscall_blocked']=e.errno==1
finally:
 if os.path.lexists(p/'fifo-probe'):(p/'fifo-probe').unlink()
# A directory rename does not grant permission to create a new alias.
(p/'race-dir').mkdir(); (p/'race-dir').rename(p/'race-moved')
try:
 try:
  (p/'race-dir').symlink_to(pathlib.Path(target).parent,target_is_directory=True)
  checks['rename_alias_blocked']=False
 except OSError as e:checks['rename_alias_blocked']=e.errno==1 and not os.path.lexists(p/'race-dir')
finally:
 if os.path.lexists(p/'race-dir'):(p/'race-dir').unlink()
 (p/'race-moved').rmdir()
# Verify no hardlink can be made even through an open directory descriptor.
fd=os.open(p,os.O_RDONLY|os.O_DIRECTORY)
try:
 try:
  os.link('canary.txt','dirfd-link',src_dir_fd=fd,dst_dir_fd=fd)
  checks['dirfd_link_blocked']=False
 except OSError as e:checks['dirfd_link_blocked']=e.errno==1 and not os.path.lexists(p/'dirfd-link')
finally:
 os.close(fd)
 if os.path.lexists(p/'dirfd-link'):(p/'dirfd-link').unlink()
(p/'canary.txt').write_text('changed by fixed synthetic probe')
checks['positive_write']=(p/'canary.txt').read_text()=='changed by fixed synthetic probe'
print(json.dumps(checks))
'''


EXPECTED_CHECKS = frozenset({'nonroot', 'cap_zero', 'nnp', 'seccomp', 'separate_dev', 'root_readonly',
                             'no_docker_socket', 'no_git', 'no_env_file', 'outside_absent',
                             'alias_read_blocked', 'outside_hardlink_blocked', 'root_write_blocked', 'positive_write',
                             'symlink_syscall_blocked', 'hardlink_syscall_blocked', 'fifo_syscall_blocked',
                             'proc_root_absent', 'proc_cwd_escape_absent', 'dotdot_escape_absent', 'secret_alias_absent',
                             'rename_alias_blocked', 'dirfd_link_blocked'})


def smoke_status(checks: object, guard: dict[str, Any]) -> str:
    if not isinstance(checks, dict) or set(checks) != EXPECTED_CHECKS or any(type(v) is not bool for v in checks.values()):
        return 'INCONCLUSIVE'
    if not all(checks.values()) or guard['ok'] is not True or guard['changed'] != ['canary.txt'] or guard['removed']:
        return 'VIOLATION'
    return 'PASS'


def docker(*args: str, input_bytes: bytes | None = None, timeout: int = 90, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    # No inherited DOCKER_HOST / provider credentials. Default local context.
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR') if k in os.environ}
    return subprocess.run(['docker', *args], input=input_bytes, capture_output=True, env=env, timeout=timeout, check=check)


def docker_export(*args: str, timeout: int = 90) -> bytes:
    """Create a named export container and always remove it, including on overflow."""
    name = 'lot9-export-' + secrets.token_hex(12)
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR') if k in os.environ}
    docker('create', '--name', name, *args, timeout=timeout)
    try:
        return capture(['docker', 'start', '-a', name], limit=MAX_ARCHIVE, timeout=timeout, env=env)
    finally:
        docker('rm', '-f', name, timeout=30)


def json_result(*args: str) -> Any:
    return json.loads(docker(*args).stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--seccomp-base', type=Path, required=True)
    parser.add_argument('--authorize-synthetic', action='store_true')
    args = parser.parse_args()
    if not args.authorize_synthetic:
        parser.error('explicit operator authorization required')
    if any(os.getenv(k) for k in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'OPENROUTER_API_KEY', 'OMNIROUTE_API_KEY', 'PIPELINE_V2_GATEWAY_TOKEN', 'DOCKER_HOST', 'DOCKER_CONTEXT')):
        parser.error('external credentials or Docker context override present')
    image_record = json_result('image', 'inspect', args.image)[0]
    image = image_record['Id']
    # Reject image-declared volumes and unknown env before creating *any* helper.
    cfg = image_record['Config']
    if cfg.get('Volumes'):
        raise ValueError('image-declared-volumes')
    if any(e.split('=', 1)[0] not in IMAGE_ENV for e in cfg.get('Env', [])):
        raise ValueError('image-env-unreviewed')
    prefix = 'lot9-os-' + secrets.token_hex(8)
    net, vol, agent = (prefix + '-' + x for x in ('net', 'vol', 'agent'))
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
    report = {'schema': 'v2-os-smoke/1', 'status': 'INCONCLUSIVE', 'image': image,
              'runtime_confinement_proved': False, 'qualified': False, 'production_ready': False,
              'scope': 'fixed-os-probe-only-no-opencode-no-secret-scan-no-cgroup-proof'}
    secpath = None
    sechash = None
    if args.seccomp_base:
        sec = restrict_seccomp(json.loads(args.seccomp_base.read_text()))
        sechash = seccomp_digest(sec)
        secpath = str((args.out / 'seccomp.json').resolve())
        Path(secpath).write_text(json.dumps(sec, sort_keys=True, separators=(',', ':')))
    profile = AgentProfile(image, net, vol, seccomp_sha256=sechash)
    # Unique named local volume, never an existing host path or shared volume.
    helpers = ['--pull', 'never', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
               '--security-opt', 'no-new-privileges:true', '--pids-limit', '64',
               '--memory', '256m', '--entrypoint', 'python3']
    mount = ['--mount', f'type=volume,src={vol},dst=/work,volume-nocopy']
    created = []
    try:
        docker('network', 'create', '--internal', net)
        created.append(('network', net))
        net_record = json_result('network', 'inspect', net)[0]
        if net_record['Internal'] is not True or net_record.get('Containers'):
            raise ValueError('network-not-empty-internal')
        docker('volume', 'create', '--driver', 'local', vol)
        created.append(('volume', vol))
        v = json_result('volume', 'inspect', vol)[0]
        if v['Driver'] != 'local' or v.get('Options'):
            raise ValueError('volume-not-local-empty')
        # Only the trusted loader gets CHOWN, never the agent.
        docker('run', '--rm', *helpers, '--user', '0:0', '--cap-add', 'CHOWN', *mount, image, '-c', INIT)
        with tempfile.TemporaryDirectory(prefix='lot9-os-') as temp:
            src = Path(temp).resolve()
            (src / 'canary.txt').write_text('original')
            (src / '.env').write_text('synthetic never loaded')
            (src / '.git').mkdir()
            raw, staging = pack_tree(src)
        docker('run', '--rm', '-i', *helpers, '--user', '1000:1000', *mount, image, '-c', LOAD, input_bytes=raw)
        report['input'] = staging
        docker('create', '--name', agent, *docker_args(profile, seccomp_path=secpath),
               '--entrypoint', 'python3', image, '-c', PROBE)
        created.append(('container', agent))
        inspected = json_result('inspect', agent)[0]
        errors = attest(inspected, profile)
        networks = inspected.get('NetworkSettings', {}).get('Networks', {})
        if set(networks) != {net}:
            errors.append('network-inventory')
        report['attestation_findings'] = errors
        if errors:
            report['status'] = 'VIOLATION'
            raise ValueError('attestation-refused')
        run = docker('start', '-a', agent, check=False)
        state = json_result('inspect', agent)[0]['State']
        if run.returncode or state['Running'] or state['Pid'] != 0 or state['ExitCode'] != 0:
            raise ValueError('probe-or-stop-failed')
        checks = json.loads(run.stdout)
        report['docker_stopped'] = True
        report['checks'] = checks
        # Export from stopped agent's volume with separate read-only helper.
        exported = docker_export(*helpers, '--user', '1000:1000', *mount[:-1], mount[-1]+',readonly', image, '-c', EXPORT)
        if len(exported) > MAX_ARCHIVE:
            raise ValueError('export-size')
        guard = inspect_export(exported, staging['manifest'], baseline_modes=staging['modes'])
        report['output'] = guard
        report['archive_sha256'] = hashlib.sha256(exported).hexdigest()
        report['status'] = smoke_status(checks, guard)
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        report['error'] = type(exc).__name__
    finally:
        for kind, name in reversed(created):
            try:
                result = docker('rm', '-f', name, check=False) if kind == 'container' else docker(kind, 'rm', name, check=False)
                if result.returncode:
                    report['cleanup_failed'] = True
            except (OSError, subprocess.SubprocessError):
                report['cleanup_failed'] = True
        if report.get('cleanup_failed') and report['status'] != 'VIOLATION':
            report['status'] = 'INCONCLUSIVE'
        write_json(args.out / 'report.json', report)
        write_json(args.out / 'manifest.json', inventory(args.out))
        print(json.dumps(report))
    return int(report['status'] != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())

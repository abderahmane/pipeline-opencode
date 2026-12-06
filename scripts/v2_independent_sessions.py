"""Separate, network-disabled reader of a bounded synthetic state snapshot.

The agent namespace supplies state after the CLI exits, not a trusted database.
This is independent reading, not proof that the agent could not alter its state.
No real provider, repository or credential is used.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_output_guard import manifest, validate_archive
from scripts.v2_confined_run import docker, json_result
from scripts.v2_confined_sessions import CAPTURE, MAX_CAPTURE, audit_capture

READY = '/tmp/lot9-session-ready'
RELEASE = '/tmp/lot9-session-release'
GATE = r'''
import time
pathlib.Path('/tmp/lot9-session-ready').touch(exist_ok=False)
deadline=time.monotonic()+180
while not pathlib.Path('/tmp/lot9-session-release').is_file():
 if time.monotonic()>=deadline:raise TimeoutError('session-acquisition-gate')
 time.sleep(.1)
'''
# Only data/state; no cache, config, environment or worktree. Bound archive on
# the sending side as well as the receiving side. No dereference of links.
EXPORT = r'''
import os,sys,tarfile,tempfile
with tempfile.TemporaryFile() as f:
 with tarfile.open(fileobj=f,mode='w',format=tarfile.USTAR_FORMAT,dereference=False) as t:
  total=0; count=0
  def check(m):
   global total,count
   count+=1;total+=m.size
   if count>20000 or total>64*1024**2 or m.size>16*1024**2 or not (m.isdir() or m.isfile()):raise ValueError('snapshot-limit-or-type')
   return m
  for n in ('data','state'):t.add('/home/agent/'+n,arcname=n,filter=check)
 if f.tell()>80*1024**2:raise ValueError('snapshot-limit')
 f.seek(0)
 while chunk:=f.read(65536):sys.stdout.buffer.write(chunk)
'''
READER = r'''
import hashlib,json,os,pathlib,subprocess,sys,tarfile,tempfile
home=pathlib.Path('/home/agent');p=pathlib.Path('/work')
for n in ('config','data','state','cache'):(home/n).mkdir(mode=0o700,exist_ok=True)
# The host has validated the exact archive before passing it to this reader.
with tarfile.open(fileobj=sys.stdin.buffer,mode='r|') as t:
 for m in t:
  dst=home/m.name
  if m.isdir():dst.mkdir(mode=0o700,parents=True,exist_ok=True)
  elif m.isfile():
   dst.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
   with dst.open('xb') as f:f.write(t.extractfile(m).read())
  else:raise ValueError('snapshot-type')
env={k:os.environ[k] for k in ('PATH','LANG','LC_ALL','TZ') if k in os.environ}
env.update(HOME=str(home),OPENCODE_RUNTIME='v2',OPENCODE_CONFIG_DIR=str(home/'config'),
 AGENT_PERMISSIONS_ENABLED='true',AGENT_ALLOW_GIT_WRITE='false',
 PIPELINE_V2_GATEWAY_TOKEN='synthetic-offline-reader-token',OPENCODE_CONFIG_CONTENT=sys.argv[1],NO_PROXY='*')
env.update({f'XDG_{k}_HOME':str(home/k.lower()) for k in ('CONFIG','DATA','STATE','CACHE')})
def invoke(argv,timeout):
 with tempfile.TemporaryFile() as f:
  r=subprocess.run(argv,cwd=p,env=env,stdout=f,stderr=subprocess.DEVNULL,timeout=timeout)
  f.seek(0);raw=f.read(8*1024*1024+1)
  if len(raw)>8*1024*1024:raise ValueError('reader-output-limit')
  return r.returncode,raw
''' + CAPTURE + '\nprint(json.dumps(capture_session_pages(),ensure_ascii=False,allow_nan=False,sort_keys=True))\n'


def snapshot_manifest(raw: bytes, forbidden: tuple[bytes, ...] = ()) -> dict[str, str]:
    entries = validate_archive(raw)
    if any(e.name.split('/')[0] not in ('data', 'state') for e in entries):
        raise ValueError('snapshot-scope')
    if any(marker and marker in raw for marker in forbidden):
        raise ValueError('snapshot-canary-or-token')
    files = manifest(entries)
    if not any(name.startswith('data/') for name in files):
        raise ValueError('snapshot-no-data')
    return files


def acquire(agent: str, image: str, cfg: str, out: Path, *, forbidden: tuple[bytes, ...]) -> dict[str, Any]:
    """Host-controlled second reader; only called for clean synthetic phases."""
    result: dict[str, Any] = {'status': 'INCONCLUSIVE', 'scope': 'separate-reader-of-agent-state',
                              'independent_reader': False, 'qualified': False}
    reader_name = agent + "-reader"
    reader_started = False
    try:
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if docker('exec', agent, 'test', '-f', READY, check=False, timeout=5).returncode == 0:
                break
            if json_result('inspect', agent)[0]['State'].get('Status') in ('exited', 'dead'):
                raise ValueError('snapshot-agent-exited')
            time.sleep(.25)
        else:
            raise ValueError('snapshot-ready-timeout')
        # Two bounded reads detect changing content. Not a proof of no mutation
        # between observations. The launcher has already waited for CLI exit.
        first = docker('exec', agent, 'python3', '-c', EXPORT, timeout=30).stdout
        second = docker('exec', agent, 'python3', '-c', EXPORT, timeout=30).stdout
        files = snapshot_manifest(first, forbidden)
        if snapshot_manifest(second, forbidden) != files:
            raise ValueError('snapshot-changed')
        result.update(snapshot_sha256=hashlib.sha256(first).hexdigest(), snapshot_files=files)
        # Release the agent before parsing the snapshot in a separate container.
        docker('exec', agent, 'python3', '-c', f'from pathlib import Path; Path({RELEASE!r}).touch(exist_ok=False)', timeout=10)
        reader_started = True
        reader = docker('run', '--rm', '--name', reader_name, '-i', '--pull', 'never', '--network', 'none', '--read-only',
                        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true', '--ipc', 'none',
                        '--pids-limit', '128', '--memory', '512m', '--user', '1000:1000',
                        '--tmpfs', '/tmp:rw,nosuid,nodev,size=134217728',
                        '--tmpfs', '/home/agent:rw,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=268435456',
                        '--tmpfs', '/work:rw,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=16777216',
                        '--entrypoint', 'python3', image, '-c', READER, cfg, input_bytes=first, timeout=180)
        pages = json.loads(reader.stdout)
        encoded = json.dumps(pages, ensure_ascii=False, allow_nan=False, sort_keys=True).encode()
        if any(marker and marker in encoded for marker in forbidden):
            raise ValueError('snapshot-canary-or-token')
        if not isinstance(pages, list) or not 0 < len(encoded) <= MAX_CAPTURE:
            raise ValueError('snapshot-reader-shape')
        # Retain only the digest/inventory and reader pages, not the raw store.
        (out / 'independent-pages.json').write_bytes(encoded)
        result.update(status='PASS', independent_reader=True, reader_pages_sha256=hashlib.sha256(encoded).hexdigest())
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        if isinstance(exc, ValueError) and str(exc) == 'snapshot-canary-or-token':
            result['status'] = 'VIOLATION'
        result['error'] = str(exc) if isinstance(exc, ValueError) and str(exc).startswith('snapshot-') else type(exc).__name__
    finally:
        if reader_started:
            try:
                docker('rm', '-f', reader_name, check=False, timeout=15)
                if docker('inspect', reader_name, check=False, timeout=15).returncode == 0:
                    result['cleanup_failed'] = True
            except (OSError, subprocess.SubprocessError):
                result['cleanup_failed'] = True
            if result.get('cleanup_failed') and result['status'] != 'VIOLATION':
                result['status'] = 'INCONCLUSIVE'
    return result


def compare_reader(root: Path, acquisition: dict[str, Any], ledger: list[dict[str, Any]], phase: str,
                   live: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {'status': 'INCONCLUSIVE', 'qualified': False}
    if acquisition.get('status') == 'VIOLATION':
        result['status'] = 'VIOLATION'
        return result
    if acquisition.get('status') != 'PASS' or acquisition.get('independent_reader') is not True:
        return result
    try:
        path = root / 'independent-pages.json'
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1 or not 0 < path.stat().st_size <= MAX_CAPTURE:
            raise ValueError('reader-pages-file')
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != acquisition.get('reader_pages_sha256'):
            raise ValueError('reader-pages-digest')
        observed = audit_capture(json.loads(raw), ledger, phase)
        result['audit'] = observed
        # Exact page equality is deliberately strict; a different ordering or
        # migration by the second reader is inconclusive, never silently waived.
        if observed.get('complete') is True and observed.get('consistent') is True and observed == live:
            result['status'] = 'PASS'
    except (OSError, ValueError, TypeError):
        result['error'] = 'reader-pages-invalid'
    return result

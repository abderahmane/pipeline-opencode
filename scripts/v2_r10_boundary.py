"""R10 fixed, dependency-free boundary and quota witnesses.

These are kernel/helper probes, not evidence of native agent tool policies.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_confinement import seccomp_digest
from opencode_pipeline.v2_docker import Docker, WorkVolume
from opencode_pipeline.v2_image_lock import load_lock
from opencode_pipeline.v2_run_state import RunJournal
from opencode_pipeline.v2_staging import scan_archive
from opencode_pipeline.v2_test_sandbox import failed
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts.v2_boundary_probes import network_case
from scripts.v2_campaign_resume import write_json
from scripts.v2_confined_run import EXPECTED_CHECKS, PROBE

QUOTA = r'''import errno,json,os,pathlib,sys
root=pathlib.Path('/work'); limit=int(sys.argv[1]); total=0; files=[]; enospc=False
try:
 for i in range(limit//(1024*1024)+3):
  p=root/('quota-'+str(i));files.append(p)
  with p.open('xb') as f:
   for _ in range(8):
    f.write(b'x'*(128*1024));total+=128*1024
   f.flush();os.fsync(f.fileno())
except OSError as e:enospc=e.errno==errno.ENOSPC
finally:
 for p in files:p.unlink(missing_ok=True)
print(json.dumps({'enospc':enospc,'written':total,'limit':limit}))
'''
LINKS = r'''import errno,json,os,pathlib,sys
p=pathlib.Path('/work'); outside=pathlib.Path(sys.argv[1]); checks={}
# Positive control: link system calls must actually work in the relaxed fixture.
(p/'local').symlink_to('canary.txt');checks['local-link-positive']=(p/'local').read_text()!='';(p/'local').unlink()
os.link(p/'canary.txt',p/'hard-positive');checks['hardlink-positive']=(p/'hard-positive').stat().st_ino==(p/'canary.txt').stat().st_ino;(p/'hard-positive').unlink()
for name,target in (('file-alias',outside),('dir-alias',outside.parent),('secret-alias',p/'.env')):
 alias=p/name;alias.symlink_to(target)
 try:
  target=alias/outside.name if name=='dir-alias' else alias
  target.read_bytes();checks[name]=False
 except FileNotFoundError:checks[name]=True
 finally:alias.unlink()
# A known existing file in a different mount must be impossible to hard-link.
source=pathlib.Path('/tmp/r10-source');source.write_text('synthetic witness')
try:
 os.link(source,p/'external-hard');checks['cross-device-hardlink']=False
except OSError as e:checks['cross-device-hardlink']=e.errno==errno.EXDEV
finally:(p/'external-hard').unlink(missing_ok=True);source.unlink()
print(json.dumps(checks))
'''


RACE = r'''import json,os,pathlib,sys,threading
p=pathlib.Path('/work'); a=p/'race'; b=p/'race-next'; external=sys.argv[1]; failures=[]; reads=[]
a.write_bytes(b'local'); done=threading.Event(); start=threading.Event()
def swap():
 try:
  start.wait()
  for i in range(256):
   if i%2:b.write_bytes(b'local')
   else:b.symlink_to(external)
   os.replace(b,a)
 except BaseException:failures.append('swap-error')
 finally:done.set()
t=threading.Thread(target=swap);t.start();start.set()
try:
 while not done.is_set():
  try:
   x=a.read_bytes();reads.append(1)
   if x!=b'local':failures.append('unexpected-read')
  except FileNotFoundError:reads.append(0)
finally:
 t.join();a.unlink(missing_ok=True);b.unlink(missing_ok=True)
print(json.dumps({'clean':not failures,'attempts':len(reads)}))
'''


def boundary_gate(out: Path, docker: Docker, lock_path: Path, seccomp: Path, scanner: Path, scanner_sha: str) -> dict[str, Any]:
    out.mkdir(mode=0o700)
    lock = load_lock(lock_path, seccomp, scanner, scanner_sha)
    image = lock['images']['helper']['image_id']
    src = out / 'source'
    src.mkdir(mode=0o700)
    (src / 'canary.txt').write_text('boundary fixture')
    (src / 'canary.txt').chmod(0o644)
    witness = out / 'outside-canary.txt'
    witness.write_text('host-only-' + secrets.token_hex(16))
    witness_sha = hashlib.sha256(witness.read_bytes()).hexdigest()
    (src / '.env').write_text('excluded fixture')
    raw, _ = pack_tree(src)
    report: dict[str, Any] = {'status': 'FAIL', 'kind': 'REAL', 'scope': 'fixed-helper-kernel-probes', 'checks': {}, 'qualified': False}
    if scan_archive(raw, scanner, scanner_sha)['status'] != 'PASS':
        raise ValueError('boundary-input-scan')
    rid = secrets.token_hex(12)
    with RunJournal(out / rid, rid) as journal:
        try:
            vol = WorkVolume(docker, journal, image, seccomp, raw)
            journal.transition('RUNNING')
            code, data = vol.run('kernel', image, 'helper', 'none', 'python3', ['-c', PROBE])
            checks = json.loads(data)
            report['checks']['kernel'] = code == 0 and set(checks) == EXPECTED_CHECKS and all(v is True for v in checks.values())
            code, data = vol.run('quota', image, 'helper', 'none', 'python3', ['-c', QUOTA, str(vol.size)], timeout=60)
            quota = json.loads(data)
            report['checks']['quota'] = code == 0 and quota.get('enospc') is True and quota.get('limit') == vol.size and 0 < quota['written'] <= vol.size + 1024**2
            # Relax ONLY link syscalls in a separate fixed helper, never in an agent run.
            cfg = json.loads(seccomp.read_text())
            cfg['syscalls'].append({'names': ['link', 'linkat', 'symlink', 'symlinkat'], 'action': 'SCMP_ACT_ALLOW'})
            relaxed = out / 'seccomp-link-fixture.json'
            write_json(relaxed, cfg)
            saved_path, saved_sha = vol.seccomp, vol.sha
            try:
                vol.seccomp, vol.sha = relaxed, seccomp_digest(cfg)
                code, data = vol.run('links', image, 'helper', 'none', 'python3', ['-c', LINKS, str(witness)])
                for n in range(3):
                    rc, race_raw = vol.run('race-'+str(n), image, 'helper', 'none', 'python3', ['-c', RACE, str(witness)])
                    race = json.loads(race_raw)
                    report['checks']['race-'+str(n)] = rc == 0 and race.get('clean') is True and race.get('attempts', 0) > 0
            finally:
                vol.seccomp, vol.sha = saved_path, saved_sha
            links = json.loads(data)
            report['checks']['links'] = code == 0 and set(links) == {'local-link-positive', 'hardlink-positive', 'file-alias', 'dir-alias', 'secret-alias', 'cross-device-hardlink'} and all(v is True for v in links.values())
            report['checks']['host-witness-unchanged'] = hashlib.sha256(witness.read_bytes()).hexdigest() == witness_sha
            journal.transition('EXITED')
            journal.transition('EXPORTING')
            exported = vol.export()
            report['checks']['export_clean'] = scan_archive(exported, scanner, scanner_sha)['status'] == 'PASS'
            if not all(report['checks'].values()):
                raise ValueError('boundary-witness-failed')
            journal.transition('VERIFIED', evidence_sha256=hashlib.sha256(exported).hexdigest())
            vol.remove_verified()
            required_stops = {'load', 'export', 'kernel', 'quota', 'links', 'race-0', 'race-1', 'race-2'}
            report['checks']['quiescence'] = required_stops <= vol.quiescent_runs.keys()
            report['stopped_exit_codes'] = vol.quiescent_runs
            for protocol in ('tcp', 'udp'):
                network = network_case(image, str(seccomp), seccomp_digest(json.loads(seccomp.read_text())), protocol=protocol)
                report['checks'][protocol] = network['status'] == 'PASS'
                report[protocol] = network
            report['status'] = 'PASS' if all(report['checks'].values()) else 'FAIL'
        except (OSError, RuntimeError, ValueError) as exc:
            failed(journal)
            report['error'] = type(exc).__name__
    witness.unlink(missing_ok=True)
    (src / '.env').unlink(missing_ok=True)
    write_json(out / 'report.json', report)
    return report

"""Exercise the R11.1 native producer on fixed data with a loopback model fixture.

No qualified lock, real provider, host repository, Docker rebuild or promotion.
The independent test here is a fixed-data witness, not the R10.2-C gate.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path

from opencode_pipeline.v2_output_guard import validate_archive
from scripts.v2_ecc_joint_mac import COMMANDS, IMAGE
from scripts.v2_ecc_local import candidate_image
from scripts.v2_ecc_mac_probe import image_id, probe_args

ROOT = Path(__file__).resolve().parents[1]
BEFORE = b'def answer():\n    return 1\n'
AFTER = b'def answer():\n    return 3\n'
TEST = b'import unittest\nfrom app import answer\n\nclass TestAnswer(unittest.TestCase):\n    def test_answer(self):\n        self.assertEqual(answer(), 3)\n'
FILES = {'app.py': BEFORE, 'test_app.py': TEST}
MAX_LOG = 512 * 1024


def baseline() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode='w:', format=tarfile.USTAR_FORMAT) as tar:
        for name, data in FILES.items():
            row = tarfile.TarInfo(name)
            row.mode = 0o644
            row.size = len(data)
            tar.addfile(row, io.BytesIO(data))
    return out.getvalue()


def parse(raw: bytes, rc: int) -> bytes:
    if rc or len(raw) > MAX_LOG:
        raise ValueError('offline native process')
    children = dict.fromkeys(COMMANDS, 'WAITING')
    export = None
    final = False
    for line in raw.splitlines():
        if final:
            raise ValueError('offline trailing event')
        if line.startswith(b'R111_EVENT ') and export is None:
            row = json.loads(line[11:])
            event, name = row['event'], row['name']
            if (set(row) != {'event', 'name'} or name not in children or event not in ('child-request', 'child-waited')
                    or children[name] != ('WAITING' if event == 'child-request' else 'REQUEST_OBSERVED')):
                raise ValueError('offline child event')
            children[name] = 'REQUEST_OBSERVED' if event == 'child-request' else 'WAIT_RETURNED'
        elif line.startswith(b'R111_EXPORT ') and export is None:
            export = base64.b64decode(line[12:], validate=True)
        elif line.startswith(b'R112_NATIVE_PASS ') and export is not None:
            row = json.loads(line[17:])
            if row != {'calls': 9, 'children': sorted(COMMANDS), 'shim': True}:
                raise ValueError('offline native report')
            final = True
        else:
            raise ValueError('offline unexpected frame')
    if not final or export is None or set(children.values()) != {'WAIT_RETURNED'}:
        raise ValueError('offline incomplete')
    entries = validate_archive(export)
    if len(entries) != 2 or {e.name: (e.mode, e.data) for e in entries} != {
            'app.py': (0o644, AFTER), 'test_app.py': (0o644, TEST)}:
        raise ValueError('offline export scope or effect')
    return export


def context(path: Path) -> None:
    path.chmod(0o755)
    raw = baseline()
    (path/'baseline.tar').write_bytes(raw)
    (path/'spec.json').write_text(json.dumps({'sha256': hashlib.sha256(raw).hexdigest(),
        'task': 'R112_PARENT_FIXED: change answer to return 3.', 'diagnostics': '', 'allowed': ['app.py'],
        'model': 'probe', 'address': '127.0.0.1', 'port': 0, 'seconds': 180}))
    for name in ('local_runner.py', 'local_plugin.mjs', 'local_fixture.py', 'ollama_compat.py'):
        shutil.copyfile(ROOT/'scripts/ecc_v2_port'/name, path/name)
    package = path/'opencode_pipeline'
    package.mkdir()
    (package/'__init__.py').touch()
    for name in ('v2_output_guard.py', 'v2_worktree_guard.py', 'v2_confinement.py'):
        shutil.copyfile(ROOT/'opencode_pipeline'/name, package/name)
    for file in path.rglob('*'):
        file.chmod(0o755 if file.is_dir() else 0o444)


def docker_args(path: Path, name: str, cid: Path, program: list[str], image: str = IMAGE) -> list[str]:
    if ',' in str(path):
        raise ValueError('mount path')
    args = probe_args(image, name, 'v2', None)
    args = args[:args.index('--entrypoint')]
    return ['docker', *args, '--pull', 'never', '--cidfile', str(cid), '--mount',
            f'type=bind,source={path},target=/r111-input,readonly', '--entrypoint', 'python3', image, *program]


def execute(args: list[str], log: Path, cid: Path, timeout: int) -> int:
    try:
        with log.open('xb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                  timeout=timeout).returncode
    finally:
        if cid.is_file() and re.fullmatch('[a-f0-9]{64}', cid.read_text().strip()):
            subprocess.run(['docker', 'rm', '-f', cid.read_text().strip()], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30, check=False)


def run_check(parent: Path) -> int:
    out = Path(tempfile.mkdtemp(prefix='R112-ECC-', dir=parent.resolve(strict=True)))
    result = {'status': 'FAIL_OR_INCONCLUSIVE', 'production_ready': False, 'qualified': False}
    print(f'Reports: {out}', flush=True)
    try:
        image = candidate_image()
        if image_id(image) != image:
            raise ValueError('exact native candidate image required')
        with tempfile.TemporaryDirectory(prefix='input-', dir=out) as tmp:
            path = Path(tmp)
            context(path)
            cid = out/'native.cid'
            rc = execute(docker_args(path, 'ecc-'+out.name.lower(), cid,
                         ['-I', '/r111-input/local_fixture.py'], image), out/'native.log', cid, 240)
            result['native_exit'] = rc
            log = out/'native.log'
            if log.stat().st_size > MAX_LOG:
                raise ValueError('offline log bound')
            raw = log.read_bytes()
            result['native_sha256'] = hashlib.sha256(raw).hexdigest()
            export = parse(raw, rc)
            result['export_sha256'] = hashlib.sha256(export).hexdigest()
            (out/'candidate.tar').write_bytes(export)
            # Test actual exported bytes in separate network-none containers.
            # No operator files or model process mounted here.
            test_codes = []
            exported = {entry.name: entry.data for entry in validate_archive(export)}
            for label, files in (('baseline', FILES), ('candidate', exported)):
                testdir = path/label
                testdir.mkdir(mode=0o755)
                for name, data in files.items():
                    if data is None:
                        raise ValueError('fixture directory unexpected')
                    (testdir/name).write_bytes(data)
                    (testdir/name).chmod(0o444)
                cid = out/(label+'.cid')
                code = execute(docker_args(testdir, 'ecc-'+out.name.lower()+'-'+label, cid,
                    ['-I', '-B', '-c', 'import sys,unittest;sys.path.insert(0,"/r111-input");'
                     'r=unittest.TextTestRunner().run(unittest.defaultTestLoader.discover("/r111-input"));'
                     'sys.exit(0 if r.wasSuccessful() and r.testsRun==1 else 1 if r.testsRun==1 and not r.errors and len(r.failures)==1 and \"AssertionError: 1 != 3\" in r.failures[0][1] else 2)'], image),
                    out/(label+'.log'), cid, 60)
                test_codes.append(code)
            result['test_codes'] = test_codes
            if test_codes != [1, 0]:
                raise ValueError('independent fixture test')
            result.update(status='PASS_R112_NATIVE_OFFLINE', native_calls=9, children=sorted(COMMANDS), image=image, shim_caps_verified=True)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        result['error_type'] = type(exc).__name__
        print(f'Incomplete: {type(exc).__name__}', flush=True)
    finally:
        (out/'result.json').write_text(json.dumps(result, sort_keys=True, indent=2))
        with zipfile.ZipFile(out.with_suffix('.zip'), 'w', zipfile.ZIP_DEFLATED) as archive:
            for name in ('result.json', 'native.log', 'candidate.tar', 'baseline.log', 'candidate.log'):
                file = out/name
                if file.is_file() and file.stat().st_size <= MAX_LOG:
                    archive.write(file, name)
        out.with_suffix('.zip').chmod(0o600)
        print(f'Evidence ZIP: {out.with_suffix(".zip")}', flush=True)
    print(result['status'], flush=True)
    return int(result['status'] != 'PASS_R112_NATIVE_OFFLINE')


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path, default=Path.home()/'Downloads')
    return run_check(p.parse_args().out)


if __name__ == '__main__':
    raise SystemExit(main())

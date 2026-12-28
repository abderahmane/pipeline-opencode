"""V2 single-campaign native ECC qualification on pinned public fixtures only."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import Docker, DockerError, host_env
from scripts import v2_ext_direct, v2_ext_ecc_catalog, v2_ext_ecc_native, v2_install
from scripts.v2_actions_prepare import historical
from scripts.v2_ecc_local import LINUX_IMAGE
from scripts.v2_ext_runner_resume import clean_tree
from scripts.v2_final_qualification import FORBIDDEN

ROOT = Path(__file__).resolve().parents[1]


def restore_ecc(docker: Docker) -> str:
    _, _, refs = historical()
    ref = refs['ecc']
    try:
        docker.image(LINUX_IMAGE)
    except (DockerError, ValueError):
        docker.command('pull', '--platform=linux/amd64', ref, timeout=1800, limit=4*1024**2)
        row = docker.inspect('image', 'inspect', ref)
        if row.get('Id') != LINUX_IMAGE or ref not in (row.get('RepoDigests') or []):
            raise ValueError('v2-registry-identity') from None
    if v2_install.image_id(docker, LINUX_IMAGE) != LINUX_IMAGE:
        raise ValueError('v2-ecc-image-platform')
    v2_install.verify_installed(docker, LINUX_IMAGE)
    return LINUX_IMAGE


def verify_derived(base: dict[str, Any], row: dict[str, Any]) -> None:
    layers = base['RootFS']['Layers']
    config = row['Config']
    if (not layers or row['RootFS']['Layers'][:len(layers)] != layers
            or row.get('Os') != 'linux' or row.get('Architecture') != 'amd64'
            or config.get('User') != '1000:1000'
            or config.get('Entrypoint') != ['/usr/local/bin/opencode']
            or (config.get('Labels') or {}).get('org.opencode.scope') != 'v2-native-direct-candidate'
            or (config.get('Labels') or {}).get('org.opencode.production-ready') != 'false'):
        raise ValueError('v2-derived-image-contract')


def build_candidate(docker: Docker, image: str, out: Path) -> dict[str, Any]:
    # Build from a unique local reference to the pinned image. Only the V2
    # Dockerfile is in the context: no repository, private code or credentials.
    if image != LINUX_IMAGE:
        raise ValueError('v2-base-image-pin')
    tag = 'opencode-v2-local-base:' + secrets.token_hex(12)
    docker.command('tag', image, tag, timeout=30)
    try:
        if v2_install.image_id(docker, tag) != image:
            raise ValueError('v2-base-tag')
        with tempfile.TemporaryDirectory(prefix='v2-build-') as folder:
            root = Path(folder)
            context = root / 'context'
            context.mkdir()
            shutil.copyfile(ROOT / 'docker/v2-extensions/Dockerfile', context / 'Dockerfile')
            iid = root / 'iid'
            with (out / 'image-build.log').open('xb') as log:
                subprocess.run(['docker', 'build', '--pull=false', '--network=none', '--platform=linux/amd64',
                                '--build-arg', 'BASE_IMAGE=' + tag, '--iidfile', str(iid), str(context)],
                               env=host_env() | {'DOCKER_BUILDKIT': '0'}, stdin=subprocess.DEVNULL,
                               stdout=log, stderr=subprocess.STDOUT, check=True, timeout=600)
            derived = iid.read_text().strip()
        if v2_install.image_id(docker, tag) != image or v2_install.image_id(docker, derived) != derived:
            raise ValueError('v2-built-image-identity')
        verify_derived(docker.inspect('image', 'inspect', image), docker.inspect('image', 'inspect', derived))
        return v2_ext_direct.check_image(docker, derived)
    finally:
        docker.command('image', 'rm', tag, timeout=30)


def export_sources(docker: Docker, out: Path, pins: dict[str, str]) -> tuple[Path, Path]:
    # Only the reviewed, pinned package members. Never export user config.
    for name, digest in pins.items():
        rel = Path(name)
        if (rel.is_absolute() or '..' in rel.parts or rel.as_posix() != name
                or not re.fullmatch('[0-9a-f]{64}', digest)):
            raise ValueError('v2-source-pin')
    program = ('import base64,json,sys; from pathlib import Path; '
               'p=Path("/opt/npm-tools/node_modules/ecc-universal"); '
               'print(json.dumps({n:base64.b64encode((p/n).read_bytes()).decode() '
               'for n in json.loads(sys.argv[1])}))')
    raw = docker.command('run', '--rm', '--pull', 'never', '--network', 'none', '--read-only',
                         '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
                         '--user', '1000:1000', '--entrypoint', 'python3', LINUX_IMAGE,
                         '-I', '-c', program, json.dumps(sorted(pins)), timeout=120, limit=16*1024**2)
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) != set(pins):
        raise ValueError('v2-source-inventory')
    files = {}
    for name, digest in pins.items():
        content = base64.b64decode(data[name], validate=True)
        if not 0 < len(content) <= v2_ext_ecc_catalog.MAX_ENTRY or hashlib.sha256(content).hexdigest() != digest:
            raise ValueError('v2-source-digest')
        files[name] = content
    archive, extracted = out / 'ecc-source.zip', out / 'ecc-export'
    extracted.mkdir(mode=0o700)
    with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_DEFLATED) as z:
        for name, content in files.items():
            z.writestr(name, content)
            dest = extracted / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
    archive.chmod(0o600)
    return archive, extracted


def require_source_tests(path: Path, expected: int) -> int:
    rows = ET.parse(path).findall('.//testcase')
    if len(rows) != expected or any(r.find(tag) is not None for r in rows for tag in ('failure', 'error', 'skipped')):
        raise ValueError('v2-original-source-tests-incomplete')
    return len(rows)


def matrix_complete(report: dict[str, Any], names: list[str]) -> bool:
    cases = report.get('cases')
    return (bool(names) and len(set(names)) == len(names) and isinstance(cases, list)
            and report.get('status') == 'PASS_SYNTHETIC_NATIVE' and report.get('passed') == len(names)
            and len(cases) == len(names)
            and all(isinstance(row, dict) and row.get('status') == 'PASS' for row in cases)
            and sorted(row.get('case', '') for row in cases) == sorted(names)
            and report.get('synthetic') is True
            and all(report.get(k) is False for k in ('production_ready', 'real_provider_qualified',
                                                       'original_plugins_qualified', 'publication_authorized')))


def run(out: Path) -> int:
    if out.resolve() != out or out == ROOT or ROOT in out.parents:
        raise ValueError('v2-qualification-output')
    out.mkdir(mode=0o700)
    report: dict[str, Any] = {'schema': 'v3-final-offline/1', 'status': 'BLOCKED', 'synthetic': True,
                             'production_ready': False, 'free_proven': False, 'published': False,
                             'real_provider_qualified': False, 'original_plugins_qualified': False,
                             'cross_runner_live_qualified': False, 'phase': 'preflight'}
    try:
        if any(os.getenv(k) for k in FORBIDDEN):
            raise ValueError('v2-ambient-credentials')
        tree = clean_tree(ROOT)
        report['tree'] = tree
        docker = Docker()
        v2_install.host(docker)
        report['phase'] = 'pinned-image'
        image = restore_ecc(docker)
        report['image'] = image
        report['binary'] = v2_ext_direct.check_image(docker, image)
        report['phase'] = 'v2-image-build'
        report['candidate_image'] = build_candidate(docker, image, out)
        report['phase'] = 'original-sources'
        pins = v2_ext_ecc_catalog.pinned_sources()
        archive, extracted = export_sources(docker, out, pins)
        report['catalogue'] = v2_ext_ecc_catalog.inspect_export(archive)
        report['source_sha256'] = hashlib.sha256(archive.read_bytes()).hexdigest()
        report['phase'] = 'source-dependent-tests'
        env = host_env() | {'ECC_TEST_EXPORT': str(extracted), 'ECC_TEST_ZIP': str(archive)}
        xml = out / 'ecc-source-tests.xml'
        subprocess.run([sys.executable, '-m', 'pytest', '-q', 'scripts/ecc_v2_port/test_catalog.py',
                        'scripts/ecc_v2_port/test_real_guidance.py', '--junitxml=' + str(xml)],
                       cwd=ROOT, env=env, check=True, timeout=120)
        report['source_python_tests'] = require_source_tests(xml, 5)
        node = out / 'ecc-vault-tests.txt'
        with node.open('xb') as log:
            subprocess.run(['node', '--test', 'scripts/ecc_v2_port/test_vault.mjs'], cwd=ROOT,
                           env=env, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=120)
        text = node.read_text()
        if not all(re.search(pattern, text, re.MULTILINE) for pattern in
                   (r'^# tests 3$', r'^# pass 3$', r'^# fail 0$', r'^# skipped 0$')):
            raise ValueError('v2-original-vault-tests-incomplete')
        report['source_vault_tests'] = 3
        report['phase'] = 'native-matrix'
        plans = v2_ext_ecc_native.plans(archive)
        matrix_out = out / 'native'
        matrix_out.mkdir(mode=0o700)
        matrix, ok = v2_ext_ecc_native.run_matrix(image, matrix_out, plans, {p['case'] for p in plans})
        (matrix_out / 'report.json').write_text(json.dumps(matrix, indent=2, sort_keys=True) + '\n')
        names = [case for p in plans for case in p['covers']]
        report['native_cases'] = matrix.get('passed')
        if len(plans) != 52 or len(names) != 59 or not ok or not matrix_complete(matrix, names):
            raise ValueError('v2-native-matrix-incomplete')
        if clean_tree(ROOT) != tree:
            raise ValueError('v2-source-changed')
        report['phase'] = 'complete'
        report['status'] = 'PASS_OFFLINE_SYNTHETIC_NATIVE'
        return 0
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError, ET.ParseError) as exc:
        report['error_type'] = type(exc).__name__
        return 2
    finally:
        (out / 'summary.json').write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
        print(json.dumps(report, sort_keys=True), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--authorize-synthetic', action='store_true', required=True)
    args = parser.parse_args()
    return run(args.out.absolute())


if __name__ == '__main__':
    raise SystemExit(main())

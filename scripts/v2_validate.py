"""Single R10 validation entry point. No automatic promotion or real AI.

Gates are fail-closed; incomplete evidence is MISSING, never PASS. The current
pilot is dependency-free and synthetic. Docker qualification is operator-run.
"""
from __future__ import annotations

import argparse
import json
import platform
import secrets
import sys
from pathlib import Path
from typing import Any

from benchmarks.qualification_readiness import content_manifest
from opencode_pipeline.v2_callpaths import verify as verify_callpaths
from opencode_pipeline.v2_confinement import restrict_seccomp, seccomp_digest
from opencode_pipeline.v2_docker import Docker, host_env
from opencode_pipeline.v2_gate_cache import copy_lock, read_prior, reusable
from opencode_pipeline.v2_image_lock import (
    ROLES,
    digest,
    load_lock,
    policy_key,
    review_scan,
    sha,
)
from scripts.v2_campaign_resume import write_json
from scripts.v2_image_scan import image_scan
from scripts.v2_offline_qualification import quality

ROOT = Path(__file__).resolve().parents[1]
GATES = ('G0', 'G1', 'G2', 'G3', 'G4')


# Immutable historical manifest and the single explicitly approved R13 IPC fix.
# Never regenerate these values from the current checkout during validation.
V1_MANIFEST_SHA256 = '0ba9aace07f1633668bd7c7447b423e09be60c59911ee90018f8cbf14f732c48'
V1_IPC_PATH = 'opencode_pipeline/parallel_slots.py'
V1_IPC_HISTORICAL = 'c2e13efca08927af81519b970fce639148d142d304a676e721316c0c18c2f385'
V1_IPC_APPROVED = '98cc2276a81d5ca2acb04993e62906e79a6395759e40fcc86f6e2407848bb03f'


def v1_baseline_status() -> dict[str, Any]:
    """Check every historical path; accept only the exact approved shared fix."""
    manifest = ROOT / 'docs/v2/r9-v1-baseline.json'
    try:
        if sha(manifest) != V1_MANIFEST_SHA256:
            return {'status': 'FAIL', 'reason': 'historical-manifest-mismatch'}
        row = json.loads(manifest.read_text())
        exceptions = []
        for path, historical in row['files'].items():
            actual = sha(ROOT / path)
            if actual == historical:
                continue
            if (path == V1_IPC_PATH and historical == V1_IPC_HISTORICAL
                    and actual == V1_IPC_APPROVED):
                exceptions.append({'path': path, 'historical_sha256': historical,
                                   'approved_sha256': actual})
            else:
                return {'status': 'FAIL', 'reason': 'protected-file-mismatch', 'path': path}
        return {'status': 'PASS', 'checked': len(row['files']), 'approved_exceptions': exceptions}
    except (OSError, ValueError, KeyError, TypeError):
        return {'status': 'FAIL', 'reason': 'invalid-or-missing-historical-source'}


def v1_unchanged() -> bool:
    """Strict historical byte identity, including the shared IPC file."""
    report = v1_baseline_status()
    return report['status'] == 'PASS' and not report['approved_exceptions']


def source_gate(out: Path) -> dict[str, Any]:
    baseline = v1_baseline_status()
    if any(p.name.startswith('-') for p in ROOT.iterdir()) or baseline['status'] != 'PASS' or not verify_callpaths():
        return {'status': 'FAIL', 'reason': 'source-or-v1-baseline', 'v1_baseline': baseline}
    result = quality(out / 'quality')
    return {'status': 'PASS' if result['status'] == 'PASS' else 'FAIL', 'quality': result,
            'source_sha256': content_manifest(ROOT), 'v1_unchanged': not baseline['approved_exceptions'],
            'v1_baseline': baseline, 'kind': 'REAL'}


def smoke(docker: Docker, role: str, image: str, binary_sha: str, seccomp: Path) -> dict[str, Any]:
    name = 'pl2-image-smoke-' + secrets.token_hex(12)
    entry, argv = ('/bin/sh', ['-c', 'set -eu; test -f /opt/opencode-v2/PILOT_ONLY; test "$(opencode --version)" = "opencode v2.3.0"; sha256sum /usr/local/bin/opencode']) if role == 'agent' else (
        'python3', ['-c', 'import sys; assert sys.version_info >= (3,11)' + ('; from scripts.v2_r10_gateway import EditFixture; assert EditFixture()' if role == 'gateway' else '')])
    docker.image(image)
    docker.command('create', '--name', name, '--pull', 'never', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                   '--security-opt', 'no-new-privileges:true', '--security-opt', 'seccomp=' + str(seccomp), '--user', '1000:1000',
                   '--pids-limit', '64', '--memory', '256m', '--log-driver', 'none', '--tmpfs', '/tmp:rw,nosuid,nodev,size=33554432',
                   *(['--tmpfs', '/home/agent:rw,nosuid,nodev,mode=0700,uid=1000,gid=1000,size=268435456'] if role == 'agent' else []),
                   '--entrypoint', entry, image, *argv)
    try:
        row = docker.inspect('inspect', name)
        host = row['HostConfig']
        if row['Image'] != image or host['NetworkMode'] != 'none' or host['ReadonlyRootfs'] is not True or host['CapDrop'] != ['ALL'] or host['Privileged'] is not False:
            raise ValueError('smoke-attestation')
        code, data = docker.result('start', '-a', name, timeout=45)
        ok = code == docker.stopped(name) == 0 and (role != 'agent' or data.decode().split()[0] == binary_sha)
        return {'status': 'PASS' if ok else 'FAIL', 'attestation_sha256': digest({'image': row['Image'], 'host': host}), 'role': role}
    finally:
        docker.remove(name)


def image_gate(out: Path, docker: Docker, build_path: Path, seccomp: Path, scanner: Path, scanner_sha: str) -> dict[str, Any]:
    build = json.loads(build_path.read_text())
    review_path = ROOT / 'docs/v2/q1-review.json'
    review = json.loads(review_path.read_text())
    if (build.get('schema') != 'r10-build/1' or build.get('policy_key') != policy_key()
            or set(build.get('images', {})) != set(ROLES) or build.get('dockerfile_sha256') != sha(ROOT / 'Dockerfile.agent-v2')
            or build.get('binary', {}).get('source_binary_matches_manifest') is not True):
        raise ValueError('build-manifest-invalid')
    result: dict[str, Any] = {'status': 'FAIL', 'images': {}, 'kind': 'REAL'}
    cached: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for role in ROLES:
        image = build['images'][role]
        docker.image(image)
        if image not in cached:
            archive = out / (role + '.tar')
            docker.command('save', '-o', str(archive), image, timeout=900)
            scan = image_scan(archive, image, scanner, scanner_sha, diagnostics=True)
            write_json(out / (role + '-scan.json'), scan)
            try:
                resolution = review_scan(scan, review)
            except (KeyError, TypeError, ValueError):
                resolution = {'status': 'FAIL', 'unresolved': None, 'reason': 'scan-or-review-incomplete'}
            cached[image] = scan, resolution
        scan, resolution = cached[image]
        preflight = {'status': 'NOT-RUN'}
        if resolution['status'] == 'PASS':
            preflight = smoke(docker, role, image, build['binary']['binary_sha256'], seccomp)
        proof = {'image': image, 'scan': scan, 'review': resolution, 'smoke': preflight,
                 'build_sha256': sha(build_path), 'review_sha256': sha(review_path)}
        path = out / (role + '-image.json')
        write_json(path, proof)
        result['images'][role] = {'image_id': image, 'status': 'PASS' if preflight['status'] == 'PASS' else 'FAIL',
                                  'unresolved': resolution['unresolved'], 'report_sha256': sha(path)}
    if all(r['status'] == 'PASS' for r in result['images'].values()):
        lock = {'schema': 'r10-image-lock/1', 'status': 'QUALIFIED', 'policy_key': policy_key(),
                'seccomp_sha256': seccomp_digest(json.loads(seccomp.read_text())), 'scanner_sha256': scanner_sha,
                'images': result['images'], 'binary_sha256': build['binary']['binary_sha256'],
                'base_digests': build['bases'], 'review_sha256': sha(review_path), 'build_sha256': sha(build_path)}
        lock['content_key'] = digest(lock)
        write_json(out / 'agent-image.lock.json', lock)
        result['status'] = 'PASS'
    return result


def environment(docker: Docker) -> dict[str, Any]:
    data = json.loads(docker.command('info', '--format', '{{json .}}', limit=4*1024**2))
    cgroup = str(data.get('CgroupVersion'))
    version = str(data.get('ServerVersion'))
    return {'docker': version, 'cgroup': cgroup, 'host': platform.system(),
            'final_environment': platform.system() == 'Linux' and data.get('OSType') == 'linux' and cgroup == '2',
            'daemon_key': digest({k: data.get(k) for k in ('ID', 'ServerVersion', 'KernelVersion', 'CgroupVersion', 'Architecture', 'OSType')})}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path)
    p.add_argument('--reap', type=Path)
    p.add_argument('--recover', type=Path, help='recover a private synthetic pilot directory')
    p.add_argument('--lock', type=Path, help='existing qualified image lock for recovery')
    p.add_argument('--ttl-days', type=int, default=7)
    p.add_argument('--gates', default=','.join(GATES))
    p.add_argument('--build', type=Path, help='build.json from v2_build_r10')
    p.add_argument('--reuse', type=Path, help='prior validation directory; only exact verified PASS receipts')
    p.add_argument('--historical-image')
    p.add_argument('--agent-base')
    p.add_argument('--helper-base')
    p.add_argument('--offline-apks', type=Path)
    p.add_argument('--seccomp-base', type=Path)
    p.add_argument('--scanner', type=Path)
    p.add_argument('--scanner-sha256')
    p.add_argument('--authorize-synthetic', action='store_true')
    p.add_argument('--continue-independent', action='store_true',
                   help='collect all independent gate results; never bypass G1 or promote')
    a = p.parse_args()
    if a.recover is not None:
        if not a.lock or not a.seccomp_base or not a.scanner or not a.scanner_sha256 or not a.authorize_synthetic:
            p.error('recovery requires lock, restricted seccomp, scanner and synthetic authorization')
        from opencode_pipeline.v2_recovery import recover
        result = recover(a.recover.resolve(), a.lock.resolve(), a.seccomp_base.resolve(), a.scanner.resolve(), a.scanner_sha256)
        print(json.dumps(result))
        return int(result['status'] != 'PASS')
    if a.reap is not None:
        from scripts.v2_r10_reap import reap
        result = reap(a.reap.resolve(), ttl_days=a.ttl_days)
        print(json.dumps(result))
        return int(result['status'] != 'PASS')
    if a.out is None:
        p.error('--out is required unless --reap is used')
    out = a.out.resolve()
    if ROOT == out or ROOT in out.parents:
        p.error('output must be outside the source tree')
    gates = a.gates.split(',')
    if gates != [g for g in GATES if g in gates] or not gates:
        p.error('invalid gate order')
    host_env()
    out.mkdir(mode=0o700, parents=False, exist_ok=False)
    report: dict[str, Any] = {'schema': 'r10-validation/1', 'status': 'FAIL', 'gates': {g: {'status': 'NOT-RUN'} for g in GATES},
                              'qualified': False, 'production_ready': False, 'promotion': False, 'source_sha256': content_manifest(ROOT)}
    try:
        docker = None
        prior = read_prior(a.reuse.resolve()) if a.reuse else {}
        cache_scope: dict[str, Any] = {}
        if any(g != 'G0' for g in gates):
            if not a.authorize_synthetic or a.seccomp_base is None or a.scanner is None or not a.scanner_sha256:
                raise ValueError('missing-synthetic-authorization-or-inputs')
            docker = Docker()
            report['environment'] = environment(docker)
            seccomp = out / 'seccomp.json'
            write_json(seccomp, restrict_seccomp(json.loads(a.seccomp_base.read_text())))
            scanner = a.scanner.resolve()
            cache_scope = {'environment': report['environment'], 'seccomp': seccomp_digest(json.loads(seccomp.read_text())),
                           'scanner': a.scanner_sha256, 'review': sha(ROOT/'docs/v2/q1-review.json')}
            if a.build is not None:
                cache_scope['build'] = sha(a.build.resolve())
            if a.reuse is not None and 'G1' not in gates and any(g in gates for g in ('G2','G3','G4')):
                copy_lock(a.reuse.resolve(), out)
                lock = load_lock(out/'agent-image.lock.json', seccomp, scanner, a.scanner_sha256)
                cache_scope['build'] = lock['build_sha256']
                if any(docker.inspect('image','inspect', r['image_id']).get('Id') != r['image_id'] for r in lock['images'].values()):
                    raise ValueError('cached-image-mismatch')
        for gate in gates:
            if gate in ('G2', 'G3', 'G4') and 'G1' in gates and report['gates']['G1']['status'] != 'PASS':
                report['gates'][gate] = {'status': 'NOT-RUN', 'reason': 'G1-not-validated'}
                print(json.dumps({'gate': gate, **report['gates'][gate]}), flush=True)
                continue
            try:
                if gate in ('G2', 'G3', 'G4'):
                    cache_scope['lock'] = sha(out/'agent-image.lock.json')
                key = digest({'gate': gate, 'source': report['source_sha256'],
                              'inputs': {} if gate == 'G0' else cache_scope})
                reused = reusable(prior, gate, key) if prior else None
                if gate == 'G1' and reused is not None:
                    assert a.reuse is not None and docker is not None
                    copy_lock(a.reuse.resolve(), out)
                    lock = load_lock(out/'agent-image.lock.json', seccomp, scanner, a.scanner_sha256)
                    for r in lock['images'].values():
                        docker.image(r['image_id'])
                if reused is not None:
                    row = reused
                elif gate == 'G0':
                    row = source_gate(out)
                elif gate == 'G1':
                    assert docker is not None
                    if a.build is None:
                        if not all((a.historical_image, a.agent_base, a.helper_base)):
                            raise ValueError('missing-build-inputs')
                        from scripts.v2_build_r10 import build
                        build(out / 'build', a.historical_image, a.agent_base, a.helper_base, a.offline_apks)
                        a.build = out / 'build' / 'build.json'
                    cache_scope['build'] = sha(a.build.resolve())
                    key = digest({'gate': gate, 'source': report['source_sha256'], 'inputs': cache_scope})
                    row = image_gate(out, docker, a.build.resolve(), seccomp, scanner, a.scanner_sha256)
                elif gate == 'G2':
                    from scripts.v2_r10_boundary import boundary_gate
                    assert docker is not None
                    row = boundary_gate(out / 'boundary', docker, out / 'agent-image.lock.json', seccomp, scanner, a.scanner_sha256)
                    if row['status'] == 'PASS' and not report['environment']['final_environment']:
                        row['status'] = 'MISSING'
                        row['reason'] = 'final-linux-cgroup-v2-required'
                elif gate == 'G3':
                    from scripts.v2_r10_behavior import behavior_gate
                    assert docker is not None
                    row = behavior_gate(out / 'behavior', docker, out / 'agent-image.lock.json', seccomp, scanner, a.scanner_sha256,
                                        previous=prior.get('gates', {}).get('G3'), environment=report['environment'],
                                        source_sha256=report['source_sha256'])
                else:
                    from main_v2 import pilot
                    row = pilot(out / 'e2e', out / 'agent-image.lock.json', seccomp, scanner, a.scanner_sha256, authorize_synthetic=True)
                    if not report['environment']['final_environment'] and row['status'] == 'PASS':
                        row['status'] = 'MISSING'
                        row['reason'] = 'final-linux-cgroup-v2-required'
                row['cache_key'] = key
                report['gates'][gate] = row
                print(json.dumps({'gate': gate, 'status': row['status']}), flush=True)
                if row['status'] != 'PASS' and not a.continue_independent:
                    break
            except Exception as exc:
                report['gates'][gate] = {'status': 'FAIL', 'error': type(exc).__name__, 'reason': str(exc) if isinstance(exc, ValueError) and len(str(exc)) < 100 else 'gate-failed'}
                if not a.continue_independent:
                    break
        if all(report['gates'][g]['status'] == 'PASS' for g in GATES):
            report['status'] = 'PILOT_CANDIDATE'
    except (ValueError, OSError, RuntimeError) as exc:
        report['precondition_error'] = type(exc).__name__
    finally:
        report['source_unchanged'] = report['source_sha256'] == content_manifest(ROOT)
        if not report['source_unchanged']:
            report['status'] = 'FAIL'
        write_json(out / 'validation.json', report)
        # Hash small evidence files, not repeated multi-GB image archives.
        entries = {p.relative_to(out).as_posix(): sha(p) for p in out.rglob('*') if p.is_file() and not p.is_symlink() and p.stat().st_size < 64*1024**2}
        write_json(out / 'SHA256SUMS.json', entries)
    print(json.dumps({'status': report['status'], 'report': str(out / 'validation.json')}))
    return int(report['status'] != 'PILOT_CANDIDATE')


if __name__ == '__main__':
    sys.exit(main())

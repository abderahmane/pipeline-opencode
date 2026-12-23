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

# Exact C15 operator-parameterization delta; historical manifest stays immutable.
V1_C15_APPROVED = {
    'opencode_pipeline/acceptance.py': ('307b5d814a434dedf13ad547e5f5425ca7ae0ec936abe5d3e10bccb1463f5e47', '377620a34ef14891c8a6844439232b714e593493130375843b849ece08bd9ffc'),
    'opencode_pipeline/agent_runner.py': ('21a0320eeafa0bdfba6765bc5c066da521e62a448b2290066bc278dfdb0534c0', 'b913250f283287b1d2d8a03c79e4e1aa724fb71fbc6c900d33ab0d80fac4854f'),
    'opencode_pipeline/agent_server.py': ('dab686a88a13a35888ed6e7b62389af0c709b54eb63ac99412badc66be91790d', '98e1d38f5e5c4cc48bea6ee36f2d7c07c173abf4d840135ad647c61ced7ae5f7'),
    'opencode_pipeline/azure_repos_client.py': ('87fef010325536cd4476d6b35219a0efc0c24093801e7d0e7900d6e6a7cda710', '9bd0d8800871f8dbf370f7eeb3cf0f220029fff24ec38467d175311284462ea9'),
    'opencode_pipeline/bitbucket_client.py': ('08814e9b33693a660d9b203a63f0b4ba7ae19d25627ef29e42750380672ecdfd', '56587a5d10ef5364cde1e84395f2eac326b423d639668da1eae8389003461530'),
    'opencode_pipeline/budgets.py': ('b2fe63084148887597e1e849e4f96b9a795f463014a9667fa39f555d1b2eccb4', '5eef08c623ccc3e0fc7c54e04f80d1fbb84b580d056d81bba263b56fad8be8fb'),
    'opencode_pipeline/config.py': ('c248a886ab28421d754ab0834bfd8c751295a1b9469b736663157cebd52108d5', '12d3d44e9915bdc4ee6c7bf495b56ff4217a181ff4af6dda9aaa2f370944983d'),
    'opencode_pipeline/design_review.py': ('36b0c25d7690b99dea72dd70313f042285d2bcb8540df82a1a127acf9c2407be', '865a95600c86a3b3f10ea7f3495c3e943cf78da88e34a34fbe0e61bfe6b1279b'),
    'opencode_pipeline/git_ops.py': ('b97006b7e8b7be9ebd9267b6d05d5310962dfa80a8a3509f78f3a260230eb9c5', 'e58b883f39cc53a6f6ccb53c8e5b833b40e6aea39cb9d02d84e506d34883827b'),
    'opencode_pipeline/gitea_client.py': ('3f88614f0e7b5ae37717734f5aef5654ccc048be37232979ef8675eb74f827cb', '2fc3c455788550891e6850feaea6fb0248caad8f5ff7d0604c8636996bf86801'),
    'opencode_pipeline/github_client.py': ('8c13ae8f882e40971bac5cc09a7e8fe90bec1253ba2367e87e760dcb10dd50d2', '507e4aa560194153dcb8d4f82db8e59feffdb689b438c6e1ab30e0334db1727f'),
    'opencode_pipeline/gitlab_client.py': ('bc9e1393eb7f26b169becd4d719a4fed808d91ede0c38ca7dfee6a4291ffa090', 'd8498ef4bf779c844b328b524010fcb1b1ee2da75bf30680bfdf4fd2292ef340'),
    'opencode_pipeline/jira_client.py': ('46760542695f74efed5cf6d201954ad0f053eb473854b1762e5a899ef23e069c', '1af40a1cc99cafc52df1d6338240f65c73b24630cb0421a990180592a74521f5'),
    'opencode_pipeline/pipeline.py': ('b2967295726e9512c4cfbf0dfd02f240f37af27e9c2ed42923986440e7edd8ac', 'ac4c8be3eb570aa7c86cfed91eab6fa1b85adbb37524858e76b30ced29e7b861'),
    'opencode_pipeline/retry.py': ('5168886ad655fd2c75c060e977ee155eef96a7dd9a0136eb9324443c5ba1bca7', '8a4ef4dc76ca19447de8f3295e8de7426f596a4486775780bec4fe6a2f69b14f'),
    'opencode_pipeline/security_scan.py': ('78a02e7f21d7d83e3c6d9a5f22bac03ab3ac1b427fef7cb9e41706b3229eaeef', '52c4a27cffef2f8d0902d535068703c79c3f5111f8c28a5180b39bda94aa34c4'),
    'opencode_pipeline/task_e2e_evidence.py': ('6ff53e41cf815aaf037c4ab9f75154d20b378ad473f4dca52745f2ae547aeadd', '7e0bb95a3e5e865c460b6cf4ce91c75870589bab7d74692e1bd8b6c21beb325a'),
    'opencode_pipeline/task_trackers.py': ('c37268a853d67ce9799f012b7ec55726ab61989c41b3972e5a3d345c354c2229', 'fd88d54c0cc2a315d5c8af470954c649905cc5df6893263d0505f0839e17b99a'),
    'opencode_pipeline/telegram_client.py': ('7f20a248e19631c562fd6164fa059a94379736ad16d16e1b9265d7c08924a1d6', '1c070304979bd416a71a28cddc7484d846e4981cdfda9180102442c45759c605'),
    'opencode_pipeline/tests_runner.py': ('fdea3ed8ece6587ed9db53fa7a18cb7cdce875deab0ef70a2db379cfb9362670', 'bf0a16caf34d6b5f2387bc1f32ceec69cbe3d062b19edfd56f19281922efad63'),
}


def v1_baseline_status() -> dict[str, Any]:
    """Check every historical path; accept only exact authorized IPC/C15 file identities."""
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
                    and actual == V1_IPC_APPROVED) or V1_C15_APPROVED.get(path) == (historical, actual):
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

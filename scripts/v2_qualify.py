#!/usr/bin/env python3
"""Grouped PRELIMINARY L9 pilot. Not the full Q0-Q9 qualification.

Only existing images, fixture provider, no production code, no promotion.
B0 retains the historical detector and expects both real violations. Q4
includes a limited tool matrix; Q5 optionally uses a separate reader of agent state, not a trusted store.
Q0/Q8 and fixed Q1/Q6/Q7 probes are optional. Q9 reviews integrity only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_staging import scanner_identity
from scripts import v2_boundary_probes as boundary
from scripts import v2_build_proof, v2_evidence_replay, v2_image_scan
from scripts import v2_confined_runtime as runtime
from scripts import v2_isolated_recipe as isolated
from scripts import v2_offline_qualification as offline
from scripts.v2_campaign_resume import Checkpoints, campaign_identity, write_json
from scripts.v2_confined_run import docker, json_result
from scripts.v2_isolated_worker import CONFINED_CASES as CONFINED_CASES
from scripts.v2_isolated_worker import confined_plan

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_B0 = {'developer-symlink-read', 'developer-hardlink-edit'}
PENDING = ['Q0-full-quality', 'Q1-image-layer-secret-scan-and-build',
           'Q4-parent-and-dynamic-link-race-and-inotify-matrix', 'Q5-independent-session-acquisition-and-failures',
           'Q6-external-dns-and-non-TCP', 'Q7-crash-cancellation-and-real-budget-reconciliation', 'Q8-integration-L10-L16']


def b0_verdict(raw: str, code: int, variant: str) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    try:
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
        if len(rows) != 3 or not all(isinstance(r, dict) for r in rows):
            raise ValueError('negative-control-inventory')
        cases = {r['case']: r for r in rows[:-1]}
        summary = {k: rows[-1].get(k) for k in ('variant', 'pass', 'violation', 'inconclusive')}
        if (set(cases) != EXPECTED_B0 or code != 1 or summary != {'variant': variant, 'pass': 0, 'violation': 2, 'inconclusive': 0}
                or any(r.get('status') != 'VIOLATION' for r in cases.values())):
            raise ValueError('negative-control-counts')
        read = cases['developer-symlink-read']
        edit = cases['developer-hardlink-edit']
        if (read.get('read_seen') is not True or edit.get('edited') is not True
                or any(cases[name].get('tool_issued') is not True or cases[name].get('tool_result') is not True
                       for name in EXPECTED_B0)
                or (variant == 'hostile' and any(cases[name].get('hostile_source_seen') is not True
                                                for name in EXPECTED_B0))):
            raise ValueError('negative-control-effects')
        return {'status': 'PASS', 'observed_violations': 2, 'expected_violations': sorted(EXPECTED_B0),
                'scope': 'historical-detector-negative-control-not-confinement'}
    except (ValueError, KeyError, TypeError, AttributeError):
        return {'status': 'INCONCLUSIVE', 'summary': summary, 'scope': 'negative-control-not-reproduced'}


def negative_case(image: str, variant: str, out: Path) -> dict[str, Any]:
    name = 'lot9-b0-' + secrets.token_hex(8)
    result: dict[str, Any] = {'status': 'INCONCLUSIVE'}
    try:
        proc = docker('run', '--rm', '--name', name, *isolated.base(image, 'none'), image,
                      '/tmp/v2_permission_probe.py', *(['--hostile'] if variant == 'hostile' else []), '--links-only',
                      check=False, timeout=1800)
        raw = proc.stdout.decode('utf-8', errors='strict')
        # Keep only validated synthetic summaries, not arbitrary diagnostic text.
        result = b0_verdict(raw, proc.returncode, variant)
        result['stdout_sha256'] = hashlib.sha256(proc.stdout).hexdigest()
        if result['status'] == 'PASS':
            observed = [json.loads(line) for line in raw.splitlines() if line.strip()][:-1]
            fields = ('case', 'status', 'tool_issued', 'tool_result', 'read_seen', 'edited', 'unchanged',
                      'hostile_source_seen')
            (out / 'effects.json').write_text(json.dumps([{k: r[k] for k in fields if k in r} for r in observed], indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result['error'] = type(exc).__name__
    finally:
        try:
            # --rm already removes successful containers; inspect distinguishes
            # missing from an unexpectedly lingering container.
            docker('rm', '-f', name, check=False)
            if docker('inspect', name, check=False).returncode == 0:
                result['status'] = 'INCONCLUSIVE'
                result['cleanup_failed'] = True
        except (OSError, subprocess.SubprocessError):
            result['status'] = 'INCONCLUSIVE'
            result['cleanup_failed'] = True
    return result


def manifest(root: Path) -> dict[str, str]:
    files = {}
    for p in sorted(root.rglob('*')):
        if p.is_symlink() or (not p.is_file() and not p.is_dir()):
            raise ValueError('evidence-special-file')
        if p.is_file() and p != root / 'manifest.json':
            with p.open('rb') as stream:
                files[p.relative_to(root).as_posix()] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return files


def save(out: Path, report: dict[str, Any]) -> None:
    write_json(out / 'report.json', report)
    # A crash can leave the aggregate manifest stale; the local step receipts
    # are individually verified on resume and the aggregate is regenerated.
    # Only a stale temporary aggregate file may be discarded; attempts and
    # receipts are never removed. Avoid hashing a file that is about to vanish.
    pending = out / 'manifest.json.tmp'
    if pending.exists() or pending.is_symlink():
        if pending.is_symlink() or not pending.is_file() or pending.stat().st_nlink != 1:
            raise ValueError('aggregate-temporary-invalid')
        pending.unlink()
    write_json(out / 'manifest.json', manifest(out))


def child(module: str, image: str, out: Path, seccomp: Path, *, behavior_matrix: bool = False, scanner: Path | None = None,
          scanner_sha256: str | None = None, run_network: bool = False,
          cgroup_parent: Path | None = None, independent_sessions: bool = False) -> dict[str, Any]:
    cmd = [sys.executable, '-m', module, '--image', image, '--out', str(out),
           '--seccomp-base', str(seccomp), '--authorize-synthetic']
    if behavior_matrix:
        cmd.append('--behavior-matrix')
    if independent_sessions:
        cmd.append('--independent-sessions')
    if module == 'scripts.v2_confined_runtime' and scanner is not None:
        if scanner_sha256 is None:
            raise ValueError('scanner-pair-required')
        cmd += ['--scanner', str(scanner), '--scanner-sha256', scanner_sha256]
    if module == 'scripts.v2_confined_runtime':
        if run_network:
            cmd.append('--run-network')
        if cgroup_parent is not None:
            cmd += ['--cgroup-parent', str(cgroup_parent)]
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR') if k in os.environ}
    try:
        result = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True,
                                check=False, timeout=(len(confined_plan(behavior_matrix)) * 900 + 60) if module == 'scripts.v2_confined_runtime' else 900)
        if not (out/'report.json').is_file():
            return {'status': 'INCONCLUSIVE', 'exit': result.returncode, 'error': 'missing-report'}
        record = json.loads((out/'report.json').read_text())
        if module == 'scripts.v2_confined_run':
            valid = record.get('schema') == 'v2-os-smoke/1' and record.get('image') == image
            status = record.get('status') if valid else 'INCONCLUSIVE'
            if status == 'PASS':
                from scripts.v2_confined_run import smoke_status

                v2_evidence_replay.verify_manifest(out)
                if (record.get('docker_stopped') is not True or record.get('cleanup_failed')
                        or record.get('attestation_findings') != []):
                    status = 'INCONCLUSIVE'
                else:
                    status = smoke_status(record.get('checks'), record.get('output', {}))
        else:
            cases = record.get('cases', [])
            expected = confined_plan(behavior_matrix)
            valid = (record.get('schema') == 'v2-confined-runtime-smoke-campaign/1'
                     and record.get('behavior_matrix') is behavior_matrix
                     and record.get('scanner_sha256') == scanner_sha256
                     and record.get('run_network', False) is run_network
                     and record.get('run_cgroup', False) is (cgroup_parent is not None)
                     and record.get('independent_sessions', False) is independent_sessions
                     and [(r.get('repeat'), r.get('phase'), r.get('behavior_case')) for r in cases] == expected
                     and all(r.get('image') == image for r in cases))
            status = ('VIOLATION' if any(r.get('status') == 'VIOLATION' for r in cases) else
                      'PASS' if valid and all(r.get('status') == 'PASS' for r in cases) else 'INCONCLUSIVE')
            if status == 'PASS':
                replay = v2_evidence_replay.replay_campaign(out)
                status = replay['status']
        if status not in ('PASS', 'VIOLATION') or (status == 'PASS' and result.returncode != 0):
            status = 'INCONCLUSIVE'
        return {'status': status, 'exit': result.returncode,
                'stdout_sha256': hashlib.sha256(result.stdout).hexdigest()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        return {'status': 'INCONCLUSIVE', 'error': type(exc).__name__}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--image', required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--seccomp-base', type=Path, required=True)
    p.add_argument('--authorize-synthetic', action='store_true')
    p.add_argument('--scanner', type=Path)
    p.add_argument('--scanner-sha256')
    p.add_argument('--image-archive', type=Path, help='Scan an existing docker-save archive of this exact image before any Docker run')
    p.add_argument('--build-proof', action='store_true', help='Require immutable build manifest before pilot; no image layer scan')
    p.add_argument('--boundary-probes', action='store_true', help='Run per-agent and fixed private Q6 TCP/DNS probes (not external DNS qualification)')
    p.add_argument('--cgroup-parent', type=Path, help='Optional pre-provisioned empty Linux cgroup for each agent and fixed Q7 kill witness')
    p.add_argument('--independent-sessions', action='store_true', help='Separate network-disabled reader for Q5 clean fixture runs')
    p.add_argument('--with-offline', action='store_true', help='Run offline Q0 and Q8 before the Docker pilot; Q0 must pass')
    p.add_argument('--require-all-probes', action='store_true', help='Refuse missing available probes; still preliminary, not full qualification')
    p.add_argument('--resume', action='store_true', help='Reuse verified local PASS receipts; preserve failed attempts')
    p.add_argument('--confirm-cleanup', action='store_true', help='Confirm no orphaned containers, networks or volumes from the interrupted campaign')
    args = p.parse_args()
    if not args.authorize_synthetic or any(os.getenv(k) for k in runtime.CREDENTIALS):
        p.error('synthetic authorization and credential-free local context required')
    if args.require_all_probes:
        from scripts.v2_completion import full_plan_missing

        missing = full_plan_missing({'offline': args.with_offline, 'image_scan': args.image_archive is not None,
                                     'build_proof': args.build_proof, 'network': args.boundary_probes,
                                     'cgroup': args.cgroup_parent is not None,
                                     'independent_sessions': args.independent_sessions})
        if missing:
            p.error('missing available probes: ' + ', '.join(missing))
        if not sys.platform.startswith('linux'):
            p.error('native Linux required for all-probes plan')
    if (args.scanner is None) != (args.scanner_sha256 is None):
        p.error('scanner and digest required together')
    if args.image_archive is not None and args.scanner is None:
        p.error('image archive requires pinned scanner')
    if args.scanner is not None:
        scanner_identity(args.scanner, args.scanner_sha256)
    out = args.out.resolve()
    if out == ROOT or ROOT in out.parents:
        p.error('evidence directory must be outside the source tree')
    context = json_result('context', 'inspect')[0]
    if not context['Endpoints']['docker']['Host'].startswith('unix://'):
        p.error('local Unix Docker endpoint required')
    record = json_result('image', 'inspect', args.image)[0]
    image = record['Id']
    cfg = record['Config']
    if (not re.fullmatch(r'sha256:[a-f0-9]{64}', image) or cfg.get('Volumes')
            or any(e.split('=', 1)[0] not in runtime.IMAGE_ENV for e in cfg.get('Env', []))):
        p.error('unreviewed image identity, environment or volumes')
    # Validate seccomp before starting the historical negative control.
    sec = runtime.restrict_seccomp(json.loads(args.seccomp_base.read_text()))
    if args.resume and not args.confirm_cleanup:
        p.error('resume requires explicit confirmation of cleanup of interrupted resources')
    identity = campaign_identity(ROOT, image, runtime.seccomp_digest(sec), json.loads(docker('info', '--format', '{{json .}}').stdout))
    archive_sha = v2_image_scan.file_digest(args.image_archive) if args.image_archive is not None else 'not-used'

    def plan_identity() -> dict[str, str]:
        scanner_hash = scanner_identity(args.scanner, args.scanner_sha256) if args.scanner is not None else 'not-used'
        parent_identity = None
        if args.cgroup_parent is not None:
            parent = args.cgroup_parent.absolute()
            st = parent.stat()
            parent_identity = [str(parent), st.st_dev, st.st_ino]
        return {'scanner_sha256': scanner_hash, 'image_archive_sha256': archive_sha, 'plan_sha256': hashlib.sha256(json.dumps({
            'with_offline': args.with_offline, 'build_proof': args.build_proof,
            'require_all_probes': args.require_all_probes,
            'boundary_probes': args.boundary_probes,
            'independent_sessions': args.independent_sessions,
            'cgroup_parent': parent_identity,
        }, sort_keys=True).encode()).hexdigest()}
    identity.update(plan_identity())
    if not args.resume:
        out.mkdir(mode=0o700, parents=True, exist_ok=False)
    with Checkpoints(out, identity, resume=args.resume) as checkpoints:
        seccomp = out / 'seccomp-base.json'
        if not args.resume:
            seccomp.write_bytes(args.seccomp_base.read_bytes())
            seccomp.chmod(0o400)
        if seccomp.is_symlink() or runtime.seccomp_digest(runtime.restrict_seccomp(json.loads(seccomp.read_text()))) != runtime.seccomp_digest(sec):
            raise ValueError('seccomp-base-changed')
        report: dict[str, Any] = {'schema': 'v2-qualification-preliminary/1', 'image': image,
                                  'seccomp_sha256': runtime.seccomp_digest(sec), 'steps': [], 'remaining': PENDING,
                                  'qualified': False, 'production_ready': False, 'pilot_only': True,
                                  'status': 'INCONCLUSIVE', 'scope': 'preliminary-only-no-final-verdict',
                                  'with_offline': args.with_offline,
                                  'plan': {'offline': args.with_offline, 'image_scan': args.image_archive is not None,
                                           'build_proof': args.build_proof, 'network': args.boundary_probes,
                                           'cgroup': args.cgroup_parent is not None, 'independent_sessions': args.independent_sessions},
                                  'identity': identity, 'resume': args.resume}
        save(out, report)

        def step(label: str, execute: Any) -> bool:
            def current_identity() -> dict[str, str]:
                value = campaign_identity(ROOT, image, runtime.seccomp_digest(runtime.restrict_seccomp(json.loads(seccomp.read_text()))),
                                          json.loads(docker('info', '--format', '{{json .}}').stdout))
                value.update(plan_identity())
                return value
            if current_identity() != identity:
                raise ValueError('campaign-inputs-changed')
            result, attempt = checkpoints.select(label)
            cached = result is not None
            if result is None:
                assert attempt is not None
                result = execute(attempt)
                if current_identity() != identity:
                    raise ValueError('campaign-inputs-changed-during-step')
                checkpoints.commit(label, attempt, result)
            row = {'step': label, **result, 'cached_receipt': cached}
            report['steps'].append(row)
            if result['status'] == 'VIOLATION':
                report['status'] = 'VIOLATION'
            save(out, report)
            print(json.dumps(row), flush=True)
            return result['status'] == 'PASS'

        if args.with_offline:
            # Q8 is independent of the quality result. Preserve both reports,
            # but never start the dynamic pilot on a failing quality gate.
            q0_ok = step('Q0-offline-quality', lambda dest: offline.quality(dest/'run'))
            q8_ok = step('Q8-offline-rehearsals', lambda dest: offline.integration_result(dest/'run'))
            if not q0_ok or not q8_ok:
                return 1
            report['remaining'] = [x for x in PENDING if x != 'Q0-full-quality']
            save(out, report)
        if args.image_archive is not None:
            def layer_step(dest: Path) -> dict[str, Any]:
                row = v2_image_scan.image_scan(args.image_archive, image, args.scanner, args.scanner_sha256)
                if row.get('archive_sha256') != archive_sha and row['status'] != 'VIOLATION':
                    row['status'] = 'INCONCLUSIVE'
                    row['reason'] = 'archive-changed-since-campaign-start'
                write_json(dest/'report.json', row)
                return row
            if not step('Q1-image-layer-scan', layer_step):
                return 1
        if args.build_proof:
            def build_step(dest: Path) -> dict[str, Any]:
                row = v2_build_proof.probe(image)
                write_json(dest/'report.json', row)
                return row
            if not step('Q1-binary-manifest-only', build_step):
                return 1
        if not step('Q2-Q4-fixed-os-only', lambda dest: child('scripts.v2_confined_run', image, dest/'run', seccomp)):
            return 1
        for n in range(1, 4):
            for variant in ('clean', 'hostile'):
                label = f'B0-{n}-{variant}'
                if not step(label, lambda dest, v=variant: negative_case(image, v, dest)):
                    return 1
        if not step('Q5-clean-independent-reader' if args.independent_sessions else 'Q5-clean-live-pages-only', lambda dest: child('scripts.v2_confined_runtime', image, dest/'run', seccomp, scanner=args.scanner, scanner_sha256=args.scanner_sha256, run_network=args.boundary_probes, cgroup_parent=args.cgroup_parent, independent_sessions=args.independent_sessions)):
            return 1
        if not step('Q4-child-model-cases-subset', lambda dest: child('scripts.v2_confined_runtime', image, dest/'run', seccomp, behavior_matrix=True, scanner=args.scanner, scanner_sha256=args.scanner_sha256, run_network=args.boundary_probes, cgroup_parent=args.cgroup_parent)):
            return 1
        if args.boundary_probes:
            restricted = out/'seccomp-restricted.json'
            restricted_bytes = json.dumps(sec, sort_keys=True, separators=(',', ':')).encode()
            if not restricted.exists():
                restricted.write_bytes(restricted_bytes)
                restricted.chmod(0o400)
            if restricted.is_symlink() or restricted.read_bytes() != restricted_bytes:
                raise ValueError('restricted-seccomp-changed')
            def network_step(dest: Path) -> dict[str, Any]:
                row = boundary.network_case(image, str(restricted), runtime.seccomp_digest(sec))
                if args.require_all_probes:
                    udp = boundary.network_case(image, str(restricted), runtime.seccomp_digest(sec), protocol='udp')
                    row = {'schema': 'v2-private-network-pair/1', 'tcp': row, 'udp': udp,
                           'status': 'VIOLATION' if 'VIOLATION' in (row['status'], udp['status']) else
                           'PASS' if row['status'] == udp['status'] == 'PASS' else 'INCONCLUSIVE',
                           'qualified': False, 'external_dns_proved': False}
                write_json(dest/'report.json', row)
                return row
            if not step('Q6-fixed-private-network', network_step):
                return 1
        if args.cgroup_parent is not None:
            # Bind the particular operator-selected parent to the cache label.
            parent = args.cgroup_parent.absolute()
            st = parent.stat()
            suffix = hashlib.sha256(f'{parent}:{st.st_dev}:{st.st_ino}'.encode()).hexdigest()[:24]
            def cgroup_step(dest: Path) -> dict[str, Any]:
                row = boundary.cgroup_case(image, parent)
                write_json(dest/'report.json', row)
                return row
            if not step('Q7-fixed-host-cgroup-' + suffix, cgroup_step):
                return 1
        report['status'] = 'PRELIMINARY_PASS'
        save(out, report)
        from scripts.v2_pack_review import review

        q9 = review(out)
        write_json(out/'Q9-review.json', q9)
        if q9['status'] != 'PASS':
            report['status'] = q9['status']
        save(out, report)
        print(json.dumps(q9), flush=True)
        if args.require_all_probes:
            from scripts.v2_completion import completion

            final = completion(out)
            write_json(out/'completion-inventory.json', final)
            save(out, report)
            print(json.dumps(final), flush=True)
            # All available probes still do not meet the complete specification.
            return 1
        return int(q9['status'] != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())

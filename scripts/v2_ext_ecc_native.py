"""V2 native ECC qualification driver, isolated from the V1/V2 runtime.

Requires a locally built R10.5 image and a complete pinned ECC export. The
model is always a synthetic loopback fixture, not a real model service.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_acceptance_resume import read_private
from scripts import v2_ext_ecc_catalog as catalogue
from scripts import v2_ext_mobile as mobile
from scripts import v2_ext_runner_resume as resume

HERE = Path(__file__).resolve().parent
PARENT = 'v2-ecc-parent'
MODEL = 'ecc-fixture/probe'
PRIMARY_SYSTEM = 'V2 fixed public ECC qualification. No external services or publication.'
PROBE = 'v2-ecc-probe'
IMAGE = re.compile(r'sha256:[0-9a-f]{64}')


def permission(action: str, resource: str = '*', effect: str = 'allow') -> dict[str, str]:
    return {'action': action, 'resource': resource, 'effect': effect}


def plans(archive: Path) -> list[dict[str, Any]]:
    definitions, digest = catalogue._verified(archive)
    inventory = catalogue.inventory()
    if (set(definitions['commands']) != set(inventory['commands'])
            or set(definitions['agents']) != set(inventory['agents'])):
        raise ValueError('V2 source catalogue mismatch')
    result = []
    for kind, rows in (('command', definitions['commands']), ('agent', definitions['agents'])):
        for name, row in sorted(rows.items()):
            command = name if kind == 'command' else 'v2-agent-probe'
            binding = row.get('agent') if kind == 'command' else name
            definition = dict(row) if kind == 'command' else {
                'description': 'V2 independent specialist exercise',
                'template': 'V2 fixed specialist task. $ARGUMENTS', 'agent': name, 'subagent': True,
            }
            if binding is not None and binding not in definitions['agents']:
                raise ValueError('V2 specialist binding')
            argument = 'V2_FIXED_ARGUMENT_' + kind + '_' + name
            system = definitions['agents'][binding]['system'] if binding else PRIMARY_SYSTEM
            rules = [permission('*', effect='deny'), permission(PROBE)]
            if binding:
                rules.append(permission('subagent', binding))
            agents = {PARENT: {'mode': 'primary', 'description': 'V2 offline parent',
                               'system': PRIMARY_SYSTEM, 'model': MODEL, 'steps': 8, 'permissions': rules}}
            if binding:
                agents[binding] = {**definitions['agents'][binding], 'model': MODEL}
            result.append({'case': kind + ':' + name, 'kind': kind, 'covers': [kind + ':' + name],
                           'command': command, 'agent': binding or PARENT, 'child': bool(binding),
                           'argument': argument, 'expected': definition['template'].replace('$ARGUMENTS', argument),
                           'system': system, 'marker': 'V2_TARGET_' + secrets.token_hex(16),
                           'source_manifest_sha256': digest, 'config': {'commands': {command: definition},
                               'agents': agents, 'permissions': rules}})
    tool_names = inventory['tools']
    rules = [permission('*', effect='deny'), permission('edit'),
             *[permission(n) for name in tool_names for n in sorted({name, name.replace('-', '_')})]]
    result.append({'case': 'tools', 'kind': 'tools', 'covers': ['tool:' + name for name in tool_names],
                   'source_manifest_sha256': digest, 'config': {'commands': {}, 'permissions': rules,
                       'agents': {PARENT: {'mode': 'primary', 'description': 'V2 fixed tools fixture',
                                          'system': PRIMARY_SYSTEM, 'model': MODEL, 'steps': 24,
                                          'permissions': rules}}}})
    return result


def docker_args(image: str, bundle: Path, name: str) -> list[str]:
    if not IMAGE.fullmatch(image) or not re.fullmatch(r'v2-[a-z0-9-]+', name):
        raise ValueError('V2 requires an exact local image ID and fixed container name')
    if ',' in str(bundle.resolve()):
        raise ValueError('V2 invalid mount path')
    return ['docker', 'run', '--rm', '--pull', 'never', '--name', name, '--network', 'none',
            '--read-only', '--workdir', '/tmp', '--user', '1000:1000', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--pids-limit', '128', '--memory', '2g', '--cpus', '2',
            '--tmpfs', '/tmp:rw,exec,nosuid,nodev,mode=1777,size=512m',
            '--tmpfs', '/home/node:rw,exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=512m',
            '--mount', f'type=bind,source={bundle.resolve()},target=/v2-input,readonly',
            '--entrypoint', 'python3', image, '-I', '/v2-input/worker.py']


def prepare_bundle(folder: Path, plan: dict[str, Any]) -> None:
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)
    (folder / 'plan.json').write_text(json.dumps(plan, sort_keys=True))
    for name in ('worker.py', 'probe.mjs'):
        shutil.copyfile(HERE / 'ecc_v2_extensions_port' / name, folder / name)
    old = HERE / 'ecc_v2_port'
    legacy = folder / 'legacy'
    legacy.mkdir()
    for name in ('bridge.mjs', 'memory.mjs', 'workflow_probe.mjs', 'catalog.py', 'workflows.py', 'native_smoke.py', 'package.json'):
        shutil.copyfile(old / name, legacy / name)
    (legacy / 'tools').mkdir()
    for name in ('check-coverage', 'dependency-analyzer', 'format-code', 'git-summary', 'lint-check', 'run-tests', 'security-audit'):
        shutil.copyfile(old / 'tools' / (name + '.mjs'), legacy / 'tools' / (name + '.mjs'))
    for path in folder.rglob('*'):
        path.chmod(0o755 if path.is_dir() else 0o644)


def valid_result(plan: dict[str, Any], row: dict[str, Any]) -> bool:
    proof = row.get('proof')
    if (row.get('schema') != 'v3-ecc-native-case/1' or row.get('case') != plan['case']
            or row.get('source_manifest_sha256') != plan['source_manifest_sha256']
            or row.get('covers') != plan['covers'] or row.get('status') != 'PASS'
            or row.get('synthetic') is not True or row.get('production_ready') is not False
            or type(row.get('real_inference_calls')) is not int or row['real_inference_calls'] != 0
            or not isinstance(proof, dict) or row.get('witness_sha256') != hashlib.sha256(
                json.dumps(proof, sort_keys=True).encode()).hexdigest()):
        return False
    log_sha, parent, verified = proof.get('native_log_sha256'), proof.get('parent'), proof.get('verified')
    if (not isinstance(log_sha, str) or not re.fullmatch('[0-9a-f]{64}', log_sha)
            or not isinstance(parent, str) or not parent or not isinstance(verified, list)
            or not verified or not all(isinstance(v, dict) and isinstance(v.get('id'), str)
                and bool(v['id']) and isinstance(v.get('name'), str)
                and isinstance(v.get('result_sha256'), str) and re.fullmatch('[0-9a-f]{64}', v['result_sha256'])
                for v in verified) or len({v['id'] for v in verified}) != len(verified)):
        return False
    names = [v['name'] for v in verified]
    if plan['kind'] == 'tools':
        expected = {'edit', *[n.removeprefix('tool:') for n in plan['covers']]}
        return set(names) == expected and len(names) == len(expected) and proof.get('command') is None
    command = proof.get('command')
    if not isinstance(command, dict) or names != [PROBE]:
        return False
    root, target = command.get('root'), command.get('target')
    return (command.get('event') == 'v2-command' and command.get('agent') == plan['agent']
            and command.get('command') == plan['command'] and isinstance(root, str) and bool(root)
            and isinstance(target, str) and bool(target) and parent not in (root, target)
            and (root != target) == plan['child'] and proof.get('target_provider_session') == target
            and proof.get('expanded_sha256') == hashlib.sha256(plan['expected'].encode()).hexdigest()
            and proof.get('system_sha256') == hashlib.sha256(plan['system'].encode()).hexdigest())


def summary(plans: list[dict[str, Any]], results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if set(results) - {p['case'] for p in plans}:
        raise ValueError('V2 unknown native case')
    cases: list[dict[str, str]] = []
    for p in plans:
        status = ('PASS' if valid_result(p, results[p['case']]) else 'BLOCKED') if p['case'] in results else 'NOT_RUN'
        cases.extend({'case': name, 'status': status} for name in p['covers'])
    count = sum(row['status'] == 'PASS' for row in cases)
    return {'schema': 'v3-ecc-native-matrix/1', 'status': 'PASS_SYNTHETIC_NATIVE' if count == len(cases) else 'INCOMPLETE',
            'passed': count, 'cases': cases, 'source_manifest_sha256': plans[0]['source_manifest_sha256'],
            'synthetic': True, 'production_ready': False, 'real_provider_qualified': False,
            'original_plugins_qualified': False, 'publication_authorized': False}


def run_case(image: str, out: Path, plan: dict[str, Any]) -> dict[str, Any]:
    name = 'v2-' + secrets.token_hex(12)
    logfile = out / (plan['case'].replace(':', '-') + '.log')
    # The parent directory of the mount is private on the host; the contents
    # must be readable by the container's unprivileged UID.
    with tempfile.TemporaryDirectory(prefix='v2-bundle-') as temp:
        bundle = Path(temp) / 'input'
        prepare_bundle(bundle, plan)
        try:
            with logfile.open('xb') as log:
                os.fchmod(log.fileno(), 0o600)
                proc = subprocess.run(docker_args(image, bundle, name), stdout=log, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, timeout=200, check=False)
            if proc.returncode != 0 or logfile.stat().st_size > 2 * 1024**2:
                return {'status': 'BLOCKED', 'reason': 'native-exit-or-output-limit'}
            rows = [line.removeprefix('V2_RESULT ') for line in logfile.read_text().splitlines()
                    if line.startswith('V2_RESULT ')]
            if len(rows) == 1:
                row = json.loads(rows[0])
                if isinstance(row, dict) and valid_result(plan, row):
                    return row
            return {'status': 'BLOCKED', 'reason': 'native-evidence-incomplete'}
        except (OSError, ValueError, subprocess.SubprocessError):
            return {'status': 'BLOCKED', 'reason': 'native-launch-error'}
        finally:
            try:
                subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15, check=False)
            except (OSError, subprocess.SubprocessError):
                pass



def log_digest(out: Path, plan: dict[str, Any], row: dict[str, Any]) -> str | None:
    """Bind a PASS receipt to its actual runner log, not only the reported hash."""
    if not valid_result(plan, row):
        return None
    try:
        raw = read_private(out / (plan['case'].replace(':', '-') + '.log'), 2 * 1024**2)
        records = [json.loads(line.removeprefix('V2_RESULT ')) for line in raw.decode('utf-8').splitlines()
                   if line.startswith('V2_RESULT ')]
        if records == [row]:
            return hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError):
        pass
    return None


def run_matrix(image: str, out: Path, all_plans: list[dict[str, Any]], selected: set[str],
               journal: resume.Journal | None = None) -> tuple[dict[str, Any], bool]:
    results = journal.results() if journal else {}
    reused = sorted(results)
    paused = False
    for p in all_plans:
        case = p['case']
        if case not in selected or case in results:
            continue
        if journal and mobile.pause_requested(journal):
            paused = True
            break
        if journal:
            journal.begin(case)
            print('V2_CHECKPOINT_SHA256', journal.digest(), flush=True)
        row = run_case(image, out, p)
        if journal:
            journal.finish(case, row, log_digest(out, p, row))
            if case not in journal.results():
                row = {'status': 'BLOCKED', 'reason': 'checkpoint-native-evidence-unverified'}
            print('V2_CHECKPOINT_SHA256', journal.digest(), flush=True)
        results[case] = row
        print(case, row['status'], flush=True)
        if journal and row['status'] != 'PASS':
            break
    report = {**summary(all_plans, results), 'image': image, 'results': results}
    if journal:
        report.update(checkpoint_sha256=journal.digest(), reused_cases=reused,
                      checkpoint_scope='authenticated-public-synthetic-receipts', cross_runner_proven=False,
                      paused_at_boundary=paused)
    ok = bool(selected) and all(p['case'] in results and valid_result(p, results[p['case']])
                                for p in all_plans if p['case'] in selected)
    return report, ok


def outside_checkout(path: Path, root: Path) -> bool:
    return not path.resolve().is_relative_to(root.resolve())

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--image', required=True, help='Exact local R10.5 image ID (sha256:...)')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--checkpoint-key-file', type=Path, help='Private 32-byte hex key, kept off artifacts')
    parser.add_argument('--resume-from', type=Path, help='Authenticated checkpoint from a stopped runner')
    parser.add_argument('--resume-sha256', help='Exact checkpoint SHA-256 pinned by the operator')
    parser.add_argument('--retry-interrupted', action='store_true', help='Explicitly retire an unfinished synthetic attempt')
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--case', action='append', help='command:NAME, agent:NAME, or tools')
    selection.add_argument('--all', action='store_true')
    args = parser.parse_args()
    try:
        all_plans = plans(args.archive)
        if not IMAGE.fullmatch(args.image):
            raise ValueError('V2 exact local image ID required')
        found = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', args.image],
                               capture_output=True, text=True, timeout=20, check=True)
        if found.stdout.strip() != args.image:
            raise ValueError('V2 image identity mismatch')
        if args.case and (len(args.case) != len(set(args.case)) or set(args.case) - {p['case'] for p in all_plans}):
            raise ValueError('V2 invalid or duplicate case')
        journal = None
        if bool(args.resume_from) != bool(args.resume_sha256) or (
                (args.resume_from or args.retry_interrupted) and not args.checkpoint_key_file):
            raise ValueError('V2 checkpoint arguments incomplete')
        key = None
        binding = None
        if args.checkpoint_key_file:
            root = HERE.parent
            paths = [args.out, args.checkpoint_key_file] + ([args.resume_from] if args.resume_from else [])
            if not all(outside_checkout(path, root) for path in paths):
                raise ValueError('V2 checkpoint, key and output must be outside Git checkout')
            key = resume.load_key(args.checkpoint_key_file)
            binding = resume.identity(all_plans, args.image, resume.clean_tree(root))
        args.out.mkdir(mode=0o700)
        if key is not None and binding is not None:
            journal = resume.Journal(args.out / 'checkpoint.json', key, binding, all_plans, valid_result,
                                     source=args.resume_from, expected_sha=args.resume_sha256,
                                     retry_interrupted=args.retry_interrupted)
        selected = {p['case'] for p in all_plans} if args.all else set(args.case)
        report, ok = run_matrix(args.image, args.out, all_plans, selected, journal)
        (args.out / 'report.json').write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
        return 0 if ok else 2
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(2, f'V2 ECC: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())

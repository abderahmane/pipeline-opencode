"""Build the three local R10 targets. Never download npm or auto-pull a base."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import Docker, bounded
from opencode_pipeline.v2_image_lock import policy_key, sha
from scripts.v2_campaign_resume import write_json

ROOT = Path(__file__).resolve().parents[1]


def build(out: Path, historical: str, agent_base: str, helper_base: str,
          offline_apks: Path | None = None) -> dict[str, Any]:
    docker = Docker()
    for ref in (agent_base, helper_base):
        if not re.fullmatch(r'[^@\s]+@sha256:[a-f0-9]{64}', ref):
            raise ValueError('base-must-be-pinned-registry-digest')
        row = docker.inspect('image', 'inspect', ref)
        if ref not in (row.get('RepoDigests') or []):
            raise ValueError('base-digest-not-local')
    out.mkdir(mode=0o700, exist_ok=False)
    context = out / 'context'
    argv = [sys.executable, '-m', 'scripts.v2_prepare_agent', '--image', historical, '--out', str(context)]
    if offline_apks is not None:
        argv.extend(['--offline-apks', str(offline_apks.resolve())])
    code, logs = bounded(argv, timeout=300, merge_stderr=True)
    (out / 'prepare.log').write_bytes(logs)
    if code:
        raise ValueError('binary-preparation-failed: ' + logs.decode(errors='replace').splitlines()[-1] if logs else 'binary-preparation-failed')
    images: dict[str, str] = {}
    for role, target in (('agent', 'agent'), ('helper', 'agent-test'), ('gateway', 'gateway')):
        iid = out / (role + '.iid')
        # Only local bases have been accepted. Build steps themselves have no network.
        code, logs = docker.result('build', '--pull=false', '--network=none', '--platform=linux/amd64',
                                  '--build-arg', 'AGENT_BASE=' + agent_base, '--build-arg', 'HELPER_BASE=' + helper_base,
                                  '--target', target, '--iidfile', str(iid), str(context), timeout=900,
                                  limit=4*1024**2, merge_stderr=True)
        (out / (role + '-build.log')).write_bytes(logs)
        if code:
            raise ValueError('image-build-failed:' + role)
        image = iid.read_text().strip()
        docker.image(image)
        images[role] = image
    images['test'] = images['helper']
    report = {'schema': 'r10-build/1', 'images': images, 'policy_key': policy_key(),
              'bases': {'agent': agent_base, 'helper': helper_base}, 'historical_image': historical,
              'binary': json.loads((context / 'BINARY.sha256.json').read_text()),
              'dockerfile_sha256': sha(ROOT / 'Dockerfile.agent-v2'), 'qualified': False}
    write_json(out / 'build.json', report)
    return report


def rebuild_gateway(out: Path, previous: Path) -> dict[str, Any]:
    """Reuse exact local agent/helper IDs; rebuild only the gateway target.

    The previous trusted local build context must still exist. No qualification
    is inherited: G1 must scan/smoke all roles under the new policy key.
    """
    from scripts.v2_prepare_agent import GATEWAY_SOURCES, verify_context

    prior = json.loads(previous.read_text())
    old = previous.parent / 'context'
    dockerfile = ROOT / 'Dockerfile.agent-v2'
    if (prior.get('schema') != 'r10-build/1'
            or prior.get('dockerfile_sha256') != sha(dockerfile)
            or sha(old / 'Dockerfile') != sha(dockerfile)
            or set(prior.get('images', {})) != {'agent', 'helper', 'test', 'gateway'}
            or prior['images']['helper'] != prior['images']['test']):
        raise ValueError('gateway-rebuild-base-mismatch')
    verified = verify_context(old)
    binary = json.loads((old / 'BINARY.sha256.json').read_text())
    if (binary != prior['binary'] or binary.get('source_binary_matches_manifest') is not True
            or any(binary.get(k) != verified[k] for k in ('binary_sha256', 'lockfile_sha256',
                                                          'platform_package_integrity', 'source_manifest_sha256'))):
        raise ValueError('gateway-rebuild-binary-mismatch')
    docker = Docker()
    for ref in prior['bases'].values():
        if (not re.fullmatch(r'[^@\s]+@sha256:[a-f0-9]{64}', ref)
                or ref not in (docker.inspect('image', 'inspect', ref).get('RepoDigests') or [])):
            raise ValueError('base-digest-not-local')
    for role in ('agent', 'helper', 'test'):
        docker.image(prior['images'][role])
    out.mkdir(mode=0o700, exist_ok=False)
    context = out / 'context'
    context.mkdir(mode=0o700)
    for name in ('opencode', 'BINARY.sha256.json', 'source-manifest.json', 'PILOT_ONLY'):
        sha(old / name)
        shutil.copyfile(old / name, context / name)
    (context / 'opencode').chmod(0o500)
    shutil.copyfile(dockerfile, context / 'Dockerfile')
    for role in ('agent', 'helper'):
        dest = context / 'apks' / role
        dest.mkdir(parents=True)
        source = old / 'apks' / role
        inventory = binary['offline_apks'][role]
        if (not isinstance(inventory, dict) or set(p.name for p in source.iterdir()) != set(inventory) | {'manifest.json'}
                or json.loads((source / 'manifest.json').read_text()) != inventory):
            raise ValueError('gateway-rebuild-apk-inventory')
        for name, expected in inventory.items():
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*\.apk', name) or sha(source / name) != expected:
                raise ValueError('gateway-rebuild-apk-digest')
            shutil.copyfile(source / name, dest / name)
        write_json(dest / 'manifest.json', inventory)
    for folder, names in GATEWAY_SOURCES:
        dest = context / 'gateway-src' / folder
        dest.mkdir(parents=True)
        for name in names:
            shutil.copyfile(ROOT / folder / name, dest / name)
    (context / '.dockerignore').write_text('*\n!Dockerfile\n!opencode\n!BINARY.sha256.json\n!PILOT_ONLY\n!gateway-src/\n!gateway-src/**\n!apks/\n!apks/**\n')
    iid = out / 'gateway.iid'
    code, logs = docker.result('build', '--pull=false', '--network=none', '--platform=linux/amd64',
                               '--build-arg', 'AGENT_BASE=' + prior['bases']['agent'],
                               '--build-arg', 'HELPER_BASE=' + prior['bases']['helper'],
                               '--target', 'gateway', '--iidfile', str(iid), str(context), timeout=900,
                               limit=4*1024**2, merge_stderr=True)
    (out / 'gateway-build.log').write_bytes(logs)
    if code:
        raise ValueError('image-build-failed:gateway')
    image = iid.read_text().strip()
    docker.image(image)
    report = dict(prior) | {'images': dict(prior['images']) | {'gateway': image},
                           'policy_key': policy_key(), 'qualified': False,
                           'reused_build_sha256': sha(previous)}
    write_json(out / 'build.json', report)
    return report


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--historical-image')
    p.add_argument('--reuse-build', type=Path, help='previous local build.json; rebuild gateway only')
    p.add_argument('--agent-base')
    p.add_argument('--helper-base')
    p.add_argument('--offline-apks', type=Path)
    a = p.parse_args()
    if a.reuse_build:
        if any((a.historical_image, a.agent_base, a.helper_base, a.offline_apks)):
            p.error('--reuse-build cannot be combined with new build inputs')
        result = rebuild_gateway(a.out.resolve(), a.reuse_build.resolve())
    else:
        if not all((a.historical_image, a.agent_base, a.helper_base)):
            p.error('full build requires historical image and both bases')
        result = build(a.out.resolve(), a.historical_image, a.agent_base, a.helper_base, a.offline_apks)
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

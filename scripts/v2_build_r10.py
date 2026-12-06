"""Build the three local R10 targets. Never download npm or auto-pull a base."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import Docker, bounded
from opencode_pipeline.v2_image_lock import policy_key, sha
from scripts.v2_campaign_resume import write_json

ROOT = Path(__file__).resolve().parents[1]


def build(out: Path, historical: str, agent_base: str, helper_base: str) -> dict[str, Any]:
    docker = Docker()
    for ref in (agent_base, helper_base):
        if not re.fullmatch(r'[^@\s]+@sha256:[a-f0-9]{64}', ref):
            raise ValueError('base-must-be-pinned-registry-digest')
        row = docker.inspect('image', 'inspect', ref)
        if ref not in (row.get('RepoDigests') or []):
            raise ValueError('base-digest-not-local')
    out.mkdir(mode=0o700, exist_ok=False)
    context = out / 'context'
    code, _ = bounded([sys.executable, '-m', 'scripts.v2_prepare_agent', '--image', historical, '--out', str(context)], timeout=300)
    if code:
        raise ValueError('binary-preparation-failed')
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


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--historical-image', required=True)
    p.add_argument('--agent-base', required=True)
    p.add_argument('--helper-base', required=True)
    a = p.parse_args()
    print(json.dumps(build(a.out.resolve(), a.historical_image, a.agent_base, a.helper_base)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

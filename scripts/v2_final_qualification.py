"""Fresh synthetic Docker/ECC qualification for the current committed sources.

No GitLab mutation, external model calls, credential input or promotion.
This is a separate resource qualification, not a full native LIVE verdict.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import CREDENTIALS, Docker, host_env
from opencode_pipeline.v2_failure_detail import failure_detail
from opencode_pipeline.v2_image_lock import policy_key, sha
from opencode_pipeline.v2_native_provider import ROUTES
from scripts import v2_actions_prepare as prep
from scripts import v2_install as install
from scripts.v2_campaign_resume import write_json

# No forge, provider, notification or generic CI authentication may be inherited.
FORBIDDEN = frozenset(CREDENTIALS) | {
    'GITLAB_TOKEN', 'GITLAB_API_TOKEN', 'OPENCODE_API_KEY', 'OPENCODE_AUTH_JSON',
    'GITHUB_TOKEN', 'GH_TOKEN', 'V2_CHECKPOINT_KEY', 'TELEGRAM_BOT_TOKEN', 'SLACK_TOKEN',
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy',
}
PROFILES = ('python-unittest', 'node')


def source_identity() -> dict:
    return {'commit': install.clean_commit(), 'tree': install.git('rev-parse', 'HEAD^{tree}'),
            'policy_key': policy_key()}


def ecc_catalog_tests(source: Path, out: Path) -> dict:
    """Exercise the 3 source-dependent tests with the verified packaged bytes."""
    manifest = json.loads(prep.ECC.read_text())
    export = out / 'ecc-export'
    export.mkdir(mode=0o700)
    with zipfile.ZipFile(source) as z:
        names = z.namelist()
        if len(names) != len(manifest) or set(names) != set(manifest):
            raise ValueError('ecc-catalog-inventory')
        for name, expected in manifest.items():
            rel = Path(name)
            if rel.is_absolute() or '..' in rel.parts or not 0 < z.getinfo(name).file_size <= 262144:
                raise ValueError('ecc-catalog-entry')
            raw = z.read(name)
            if hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError('ecc-catalog-digest')
            target = export / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
    xml = out / 'ecc-catalog-tests.xml'
    env = host_env() | {'ECC_TEST_EXPORT': str(export), 'ECC_TEST_ZIP': str(source)}
    subprocess.run([sys.executable, '-m', 'pytest', '-q',
                    'scripts/ecc_v2_port/test_catalog.py', 'scripts/ecc_v2_port/test_real_guidance.py',
                    '--junitxml=' + str(xml)], cwd=install.ROOT, env=env, check=True, timeout=120)
    cases = ET.parse(xml).findall('.//testcase')
    if len(cases) != 5 or any(c.find(tag) is not None for c in cases for tag in ('failure', 'error', 'skipped')):
        raise ValueError('ecc-source-dependent-tests-incomplete')
    return {'status': 'PASS', 'tests': len(cases), 'sha256': sha(xml), 'source_sha256': sha(source)}


def run(out: Path, profile: str) -> int:
    if profile not in PROFILES or out.resolve() != out or out == install.ROOT or install.ROOT in out.parents:
        raise ValueError('qualification-output-or-profile')
    out.mkdir(mode=0o700, exist_ok=False)
    result: dict[str, Any] = {'schema': 'v2-final-resource-qualification/1', 'status': 'BLOCKED',
              'scope': 'synthetic-resource-qualification', 'profile': profile,
              'production_ready': False, 'full_native_live_qualified': False,
              'provider_called': False, 'published': False, 'pilot_only': True, 'phases': [],
              'phase_seconds': {}}
    stage = 'preflight'
    started = time.monotonic()

    def advance(name: str) -> None:
        nonlocal stage, started
        now = time.monotonic()
        if result['phases']:
            result['phase_seconds'][stage] = round(now - started, 3)
            print(f"Qualification V2 | {stage} | {result['phase_seconds'][stage]:.1f}s", flush=True)
        started = now
        stage = name
        result['phases'].append(name)
        write_json(out / 'summary.json', result)
        print('Qualification V2 | ' + name, flush=True)

    try:
        advance(stage)
        if any(os.getenv(k) for k in FORBIDDEN):
            result['reason'] = 'ambient-credentials-or-proxy'
            return 2
        result['source'] = source_identity()
        if shutil.which('docker') is None:
            result['reason'] = 'docker-executable-missing'
            return 2
        docker = Docker()
        install.host(docker)
        advance('fresh-resource-qualification')
        result['status'] = 'FAIL'
        resources = out / 'resources'
        prepared = prep.prepare(resources, profile, 'opencode', ROUTES['opencode'][0], advance,
                                qualification=True)
        # Verify the genuine evidence package again, bind it to the current
        # policy and record the actual packaged native ECC smoke independently.
        advance('verify-fresh-evidence')
        lock, _, _ = prep.historical()
        scanner = resources / 'gitleaks'
        current = prep.load_lock(resources / 'agent-image.lock.json', resources / 'seccomp.json',
                                 scanner, lock['scanner_sha256'])
        if current['content_key'] != prepared['lock']:
            raise ValueError('prepared-lock-mismatch')
        evidence = resources / 'ecc-joint-evidence.zip'
        if sha(evidence) != prepared['ecc_evidence_sha256']:
            raise ValueError('prepared-evidence-mismatch')
        imported = out / 'verified-ecc'
        imported.mkdir(mode=0o700)
        prep.import_proof(evidence, prepared['ecc_evidence_sha256'], current, imported)
        advance('ecc-source-dependent-tests')
        result['ecc_catalog_tests'] = ecc_catalog_tests(resources / 'ecc-source.zip', out)
        advance('native-packaged-smoke')
        install.verify_installed(docker, install.LINUX_IMAGE)
        result['native_packaged_smoke'] = install.smoke(docker, install.LINUX_IMAGE)
        if result['source'] != source_identity():
            raise ValueError('qualification-source-changed')
        # The report alone is not admission: retain the actual evidence bytes.
        files = ['agent-image.lock.json', 'seccomp.json', 'build.json', 'prepared.json',
                 'registry.json', 'provider.json', 'ecc-joint-evidence.zip', 'ecc-source.zip',
                 'agent-image.json', 'helper-image.json', 'test-image.json', 'gateway-image.json', 'proxy-image.json']
        result['evidence_sha256'] = {name: sha(resources / name) for name in files}
        result['lock'] = current['content_key']
        result['status'] = 'PASS_SYNTHETIC'
        return 0
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile, ET.ParseError) as exc:
        result['error_type'] = type(exc).__name__
        result['failed_phase'] = stage
        result['failure_diagnostic'] = failure_detail(exc)
        return 1 if result['status'] == 'FAIL' else 2
    finally:
        result['phase_seconds'][stage] = round(time.monotonic() - started, 3)
        write_json(out / 'summary.json', result)
        print(json.dumps(result, sort_keys=True), flush=True)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--profile', choices=PROFILES, default='python-unittest')
    p.add_argument('--authorize-synthetic', action='store_true')
    args = p.parse_args()
    if not args.authorize_synthetic:
        p.error('explicit synthetic qualification authorization required')
    return run(args.out, args.profile)


if __name__ == '__main__':
    raise SystemExit(main())

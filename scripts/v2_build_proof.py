"""Read-only, local image build-manifest witness. No image build or layer scan."""
from __future__ import annotations

import inspect
import json
import re
from typing import Any

from opencode_pipeline import v2_admission
from scripts.v2_confined_run import docker

# Use the reviewed host algorithms, not a potentially stale module in the image.
PROBE = ('from __future__ import annotations\nimport hashlib,json,subprocess\n'
         'from pathlib import Path\nfrom typing import Any\nMAX_JSON=8*1024*1024\n'
         + inspect.getsource(v2_admission.file_hash) + '\n'
         + inspect.getsource(v2_admission.binary_manifest) + '\n'
         + inspect.getsource(v2_admission.parse_json) + '\n'
         + inspect.getsource(v2_admission.verify_build) + '\n'
         + r'''
root=Path('/opt/opencode-v2')
if not (root/'PILOT_ONLY').is_file():raise ValueError('pilot-only-missing')
manifest=binary_manifest(root)
try:
 verify_build(root);verified=True
except (OSError,ValueError):verified=False
p=subprocess.run(['opencode','--version'],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=15,check=False)
print(json.dumps({'manifest':manifest,'build_manifest_verified':verified,'version_ok':p.returncode==0 and p.stdout.decode().strip() in ('2.3.0','opencode v2.3.0'),'pilot_only':True}))
''')


def validate(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != {'manifest', 'build_manifest_verified', 'version_ok', 'pilot_only'}:
        return False
    manifest = value['manifest']
    if (not isinstance(manifest, dict) or manifest.get('schema') != 'v2-binaries/1'
            or not isinstance(manifest.get('packages'), list) or not manifest['packages']
            or not isinstance(manifest.get('files'), dict) or not manifest['files']):
        return False
    return (all(value[k] is True for k in ('build_manifest_verified', 'version_ok', 'pilot_only'))
            and 'package-lock.json' in manifest['files']
            and all(isinstance(k, str) and k and not k.startswith('/') and '..' not in k.split('/')
                    and isinstance(v, str) and re.fullmatch('[a-f0-9]{64}', v)
                    for k, v in manifest['files'].items()))


def probe(image: str) -> dict[str, Any]:
    report: dict[str, Any] = {'schema': 'v2-build-observation/1', 'image': image, 'status': 'INCONCLUSIVE',
                              'scope': 'binary-manifest-only-no-image-layer-secret-scan', 'qualified': False}
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
        return report
    try:
        proc = docker('run', '--rm', '--pull', 'never', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
                      '--security-opt', 'no-new-privileges:true', '--user', '1000:1000', '--pids-limit', '32',
                      '--memory', '256m', '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m', '--entrypoint', 'python3',
                      image, '-c', PROBE, check=False, timeout=90)
        if proc.returncode or len(proc.stdout) > 1024 * 1024:
            return report
        value = json.loads(proc.stdout)
        if isinstance(value, dict):
            report['observation'] = value
        if validate(value):
            report['status'] = 'PASS'
    except Exception as exc:
        report['error'] = type(exc).__name__
    return report

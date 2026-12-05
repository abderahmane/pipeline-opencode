"""V2-only preflight using typed observations, not a fictitious merged config."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .v2_admission import collect_matrix, verify_build
from .v2_contract import CONTRACT_ID


def main() -> int:
    report: dict[str, Any] = {'schema': 'v2-preflight/1', 'contract_id': CONTRACT_ID, 'qualified': False,
              'production_ready': False, 'pilot_only': True, 'cases': [], 'blockers': []}
    blockers = report['blockers']
    if (len(sys.argv) > 1 and __name__ == '__main__') or os.environ.get('OPENCODE_RUNTIME') != 'v2':
        blockers.append('runtime-or-arguments')
    elif os.environ.get('OPENCODE_CONFIG_DIR') != '/opt/opencode-v2-config' or os.environ.get('OPENCODE_CONFIG_CONTENT'):
        blockers.append('external-config')
    else:
        try:
            version = subprocess.run(['opencode', '--version'], capture_output=True, text=True, timeout=20, check=True)
            if (os.environ.get('OPENCODE_V2_EXPECTED_VERSION', '2.3.0') != '2.3.0'
                    or version.stdout.strip() not in ('2.3.0', 'opencode v2.3.0')):
                raise ValueError('version')
            report['version'] = '2.3.0'
            exe = shutil.which('opencode')
            if not exe or not Path('/opt/opencode-v2/PILOT_ONLY').is_file():
                raise ValueError('pilot-marker-or-binary')
            root = Path('/opt/opencode-v2')
            if Path(exe).resolve() != (root / 'node_modules/.bin/opencode').resolve(strict=True):
                raise ValueError('unexpected-launcher')
            try:
                report['build_identity'] = verify_build(root)
            except (OSError, ValueError, TypeError):
                blockers.append('build-identity-unverified')
            # Even an old image may collect structure; it cannot pass build identity.
            report['cases'] = collect_matrix(exe)
            if len(report['cases']) != 8 or not all(row['structural_fields_ok'] for row in report['cases']):
                blockers.append('structure-incomplete-or-refused')
            blockers.append('behavioral-provider-and-audit-proof-pending')
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            blockers.append('preflight:' + type(exc).__name__)
    print(json.dumps(report, sort_keys=True))
    # No promotion and no pipeline activation in this delivery.
    return 1


if __name__ == '__main__':
    raise SystemExit(main())

"""CI-ready cross-contract check using explicitly supplied local sources."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pa-source', type=Path, required=True)
    parser.add_argument('--n8n-v14', type=Path, required=True)
    args = parser.parse_args()
    pipeline = Path(__file__).resolve().parents[1]
    pa, v14 = args.pa_source.resolve(), args.n8n_v14.resolve()
    relative = Path('tests/fixtures/pa_contract_v2_vectors.json')
    if not v14.is_file() or not (pa / 'src/project_architect').is_dir():
        parser.error('sources PA et export v14 requis')
    if (pipeline / relative).read_bytes() != (pa / relative).read_bytes():
        parser.error('vecteurs PA/OpenCode divergents')
    env = {**os.environ, 'OPENCODE_PIPELINE_SOURCE': str(pipeline), 'N8N_V14_EXPORT': str(v14),
           'PYTHONPATH': str(pa / 'src')}
    local = subprocess.run([sys.executable, '-m', 'pytest', '-q', 'tests/test_corr_d_contract_vectors.py'], cwd=pipeline, check=False)
    if local.returncode:
        return local.returncode
    return subprocess.run([sys.executable, '-m', 'pytest', '-q', 'tests/test_v2_l12_cross_contract.py',
                           'tests/test_v2_l12_shared_vectors.py'], cwd=pa, env=env, check=False).returncode


if __name__ == '__main__':
    raise SystemExit(main())

"""One offline canary exercising the real edit-only agent with native ECC hooks."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_ecc_hooks import identity, verify_probe
from opencode_pipeline.v2_image_lock import load_lock
from opencode_pipeline.v2_recovery import durable
from opencode_pipeline.v2_runner import (
    CONTEXT,
    MODEL,
    PROMPT,
    PilotContext,
    run_task_v2,
)


def probe_hooks(out: Path, lock_path: Path, seccomp: Path, scanner: Path, scanner_sha: str) -> dict[str, Any]:
    if out.exists() or out.resolve() != out:
        raise ValueError('ecc-hook-probe-output')
    lock = load_lock(lock_path, seccomp, scanner, scanner_sha)
    out.mkdir(mode=0o700)
    repo = out / 'synthetic-repo'
    repo.mkdir(mode=0o700)
    (repo / 'canary.txt').write_text('red')
    previous = os.environ.get('OPENCODE_RUNTIME')
    os.environ['OPENCODE_RUNTIME'] = 'v2'
    ctx = CONTEXT.set(PilotContext(repo, out, lock_path, seccomp, scanner, scanner_sha, True, native_ecc_hooks=True))
    try:
        code, _ = run_task_v2(repo, PROMPT, MODEL, 180, out / 'native-hooks.log')
    finally:
        CONTEXT.reset(ctx)
        if previous is None:
            os.environ.pop('OPENCODE_RUNTIME', None)
        else:
            os.environ['OPENCODE_RUNTIME'] = previous
    result: dict[str, Any] = {'schema': 'r107-native-hook-probe/1', 'status': 'FAIL', 'exit': code,
                             'lock': lock['content_key'], 'image': lock['images']['agent']['image_id'],
                             'source_sha256': identity(), 'production_ready': False}
    if code == 0 and (repo / 'canary.txt').read_text() == 'green':
        runs = [p for p in out.iterdir() if re.fullmatch('[a-f0-9]{24}', p.name) and p.is_dir()]
        if len(runs) == 1:
            evidence = runs[0] / 'evidence.json'
            result.update(status='PASS', run=runs[0].name, evidence_sha256=hashlib.sha256(evidence.read_bytes()).hexdigest())
    # Verify a successful observation through the same reader used by real admission.
    temporary = out / 'probe-candidate.json'
    durable(temporary, json.dumps(result, sort_keys=True).encode())
    if result['status'] == 'PASS':
        try:
            verify_probe(temporary, lock)
        except (OSError, ValueError, KeyError, TypeError):
            result['status'] = 'FAIL'
    durable(out / 'probe.json', json.dumps(result, sort_keys=True).encode())
    temporary.unlink()
    return result

"""Reviewed V1 callsite inventory. Only the reviewed local DEV and autocorrection seams are enabled.
Unknown sites or a changed V1 file fail the gate.
"""
from __future__ import annotations

import ast
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

NAMES = frozenset({'run_task', 'run_task_e2e', 'probe_model', '_run_ai', 'agent_runner', 'AGENT_RUNNER_URL', 'require_v1'})
ROOT = Path(__file__).resolve().parents[1]


def inventory(root: Path = ROOT) -> list[dict[str, Any]]:
    rows = []
    files = [root / 'main.py', root / 'debug_task.py']
    files.extend(p for p in (root / 'opencode_pipeline').glob('*.py') if not p.name.startswith('v2_') and p.name not in ('ecc_v2.py', 'native_v2.py'))
    for path in sorted(files):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, ast.alias):
                name = node.name.split('.')[-1]
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                name = node.value
            else:
                continue
            assert isinstance(node, (ast.Name, ast.Attribute, ast.alias, ast.Constant))
            if name in NAMES:
                status = 'DISABLED' if path.name in ('runtime_guard.py', 'agent_runner.py', 'ecc.py', 'ecc_parallel_worker.py', 'startup_check.py', 'task_e2e.py') else 'UNREACHABLE'
                if name == 'run_task' and path.name in ('pipeline.py', 'opencode_runner.py'):
                    status = 'REWIRED'
                rows.append({'file': path.relative_to(root).as_posix(), 'line': node.lineno, 'column': node.col_offset,
                             'name': name, 'status': status})
    return sorted(rows, key=lambda r: (r['file'], r['line'], r['column'], r['name']))


# Historical and C15 positional inventories remain individually pinned.
HISTORICAL_SHA256 = '9c6bc06eda18889a57a119c937ed5c27880e86604690164f945399cd2188d529'
C15_SHA256 = '415ffa7fab34c072cd7b3e688ac8162643ec4f81f79eae42a93156e0690930b1'


def verify(root: Path = ROOT) -> bool:
    try:
        historic = (root / 'docs/v2/r9-callpaths.json').read_bytes()
        updated = (root / 'docs/v2/c15-callpaths.json').read_bytes()
        if hashlib.sha256(historic).hexdigest() != HISTORICAL_SHA256 or hashlib.sha256(updated).hexdigest() != C15_SHA256:
            return False
        before, after = json.loads(historic), json.loads(updated)
        if before.get('schema') != 'r10-callpaths/1' or after.get('schema') != 'r10-callpaths/1':
            return False
        # No new/reclassified callsite: only position shifts from imports.
        def signature(rows: list[dict[str, Any]]) -> Counter[tuple[str, str, str]]:
            return Counter((r['file'], r['name'], r['status']) for r in rows)
        return signature(before['sites']) == signature(after['sites']) and inventory(root) == after['sites']
    except (OSError, ValueError, KeyError, TypeError):
        return False

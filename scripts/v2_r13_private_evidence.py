"""Reconcile private issue phase receipts against the durable host quota.

These are local reservation counts, not Groq attempt or billing attestation.
A successful result is suitable for operator review, never automatic admission.
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_external_gateway import NATIVE_RESERVATION
from scripts import v2_qualified_runtime as qualified


def reconcile(receipt: dict[str, Any], database: Path) -> dict[str, Any]:
    qualified.private_directory(database.parent)
    qualified.private_file(database)
    result = receipt['local_candidate']
    tdd = result['tdd']
    reviews = result['qualification']['review_reports']
    if (receipt.get('status') != 'PASS' or tdd.get('status') != 'RED_GREEN_REFACTOR_OBSERVED'
            or len(reviews) != 1 or reviews[0].get('kind') != 'bounded-issue-review'):
        raise ValueError('private-evidence-phase-inventory')
    phases = (('author', 'developer', tdd['author']), ('implement', 'developer', result['development']),
              ('refactor', 'developer', tdd['refactor']), ('audit', 'auditor', reviews[0]['proof']))
    seen: set[str] = set()
    records: list[dict[str, Any]] = []
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.execute('BEGIN')
        for phase, child, proof in phases:
            accounting = proof['accounting']
            roles = accounting['roles']
            if (proof.get('status') != 'CANDIDATE_EVIDENCE_PASS'
                    or accounting.get('status') != 'CANDIDATE_ACCOUNTING_PASS'
                    or set(roles) != {'orchestrator', child}):
                raise ValueError('private-evidence-accounting')
            count = 0
            for role in ('orchestrator', child):
                row = roles[role]
                run = row['run_id']
                model = 'openai/gpt-oss-120b' if role == 'auditor' else 'openai/gpt-oss-20b'
                if (not isinstance(run, str) or not re.fullmatch('[a-f0-9]{24}', run) or run in seen
                        or row.get('status') != 'SEALED' or row.get('role') != role
                        or row.get('route') != 'groq/' + model):
                    raise ValueError('private-evidence-run-binding')
                binding = db.execute('SELECT day,gateway,provider,model,request_model,port,dispatch,role,status '
                                     'FROM native_runs WHERE id=?', (run,)).fetchone()
                if (binding is None or binding[1:] != ('freellmapi', 'groq', model, model, 3001, 1, role, 'SEALED')
                        or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', binding[0])):
                    raise ValueError('private-evidence-run-binding')
                attempts = db.execute('SELECT day,gateway,provider,model,request_model,role,status,http,tokens '
                                      'FROM attempts WHERE run_id=?', (run,)).fetchall()
                expected = (binding[0], 'freellmapi', 'groq', model, model, role, 'SYNTHETIC_PASS', 200)
                if (len(attempts) < (2 if role == 'orchestrator' else 1)
                        or len(attempts) != row.get('attempts') or any(
                        a[:8] != expected or type(a[8]) is not int or not 0 <= a[8] <= NATIVE_RESERVATION for a in attempts)):
                    raise ValueError('private-evidence-attempts')
                tokens = sum(a[8] for a in attempts)
                if tokens != row.get('reported_tokens'):
                    raise ValueError('private-evidence-tokens')
                count += len(attempts)
                seen.add(run)
                records.append({'phase': phase, 'role': role, 'model': model, 'run_id': run,
                                'day': binding[0], 'local_attempts': len(attempts), 'reported_tokens': tokens})
            if count != accounting.get('calls'):
                raise ValueError('private-evidence-phase-count')
    return {'schema': 'v2-private-local-accounting/1', 'status': 'LOCAL_ACCOUNTING_PASS',
            'runs': records, 'local_attempts': sum(r['local_attempts'] for r in records),
            'reported_tokens': sum(r['reported_tokens'] for r in records),
            'scope': 'host-local-reservations-not-upstream-attempts',
            'free_proven': False, 'upstream_attempts_proven': False,
            'audit_independence_proven': False, 'production_ready': False}

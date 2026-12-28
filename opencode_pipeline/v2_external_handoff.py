"""Trusted-host two-session public canary handoff, not an autonomous audit.

The SQLite database belongs to the controller, never to an agent or an
untrusted artifact. Claims are not replayable even after an interrupted run.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import closing
from typing import Any

from .v2_external_gateway import ProbeQuota, Route, bootstrap_route, native_call_limit
from .v2_output_guard import Entry, validate_archive

MODELS = {'developer': 'openai/gpt-oss-20b', 'auditor': 'openai/gpt-oss-120b'}


def verify_export(raw: bytes) -> str:
    if len(raw) > 32768 or validate_archive(raw) != (Entry('canary.txt', 0o644, b'green'),):
        raise ValueError('handoff-export')
    return hashlib.sha256(raw).hexdigest()


class Handoff:
    def __init__(self, quota: ProbeQuota, campaign: str):
        if not re.fullmatch('[a-f0-9]{24}', campaign):
            raise ValueError('handoff-id')
        self.quota, self.campaign = quota, campaign
        with closing(sqlite3.connect(quota.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS pilot_handoffs (id TEXT PRIMARY KEY, status TEXT NOT NULL, '
                       'developer_run TEXT NOT NULL UNIQUE, auditor_run TEXT UNIQUE, '
                       'export BLOB, export_sha256 TEXT)')

    @staticmethod
    def check_route(rid: str, route: Route, role: str) -> None:
        if (not re.fullmatch('[a-f0-9]{24}', rid) or role not in MODELS
                or route.model != MODELS[role] or not bootstrap_route(route) or not route.qualified_dispatch):
            raise ValueError('handoff-route')

    def claim(self, rid: str, route: Route, role: str) -> bytes | None:
        self.check_route(rid, route, role)
        with closing(sqlite3.connect(self.quota.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM native_runs WHERE id=?', (rid,)).fetchone() is not None:
                raise ValueError('handoff-replay')
            if role == 'developer':
                try:
                    db.execute('INSERT INTO pilot_handoffs VALUES (?,?,?,NULL,NULL,NULL)',
                               (self.campaign, 'DEVELOPER_CLAIMED', rid))
                except sqlite3.IntegrityError as exc:
                    raise ValueError('handoff-replay') from exc
                return None
            row = db.execute('SELECT status,developer_run,export,export_sha256 FROM pilot_handoffs WHERE id=?',
                             (self.campaign,)).fetchone()
            if (row is None or row[0] != 'DEVELOPER_VERIFIED' or row[1] == rid
                    or not isinstance(row[2], bytes) or verify_export(row[2]) != row[3]):
                raise ValueError('handoff-input')
            dev = db.execute('SELECT gateway,provider,model,role,status FROM native_runs WHERE id=?', (row[1],)).fetchone()
            if dev != ('freellmapi', 'groq', MODELS['developer'], 'developer', 'SEALED'):
                raise ValueError('handoff-developer-proof')
            try:
                db.execute('UPDATE pilot_handoffs SET status=?,auditor_run=? WHERE id=?',
                           ('AUDITOR_CLAIMED', rid, self.campaign))
            except sqlite3.IntegrityError as exc:
                raise ValueError('handoff-replay') from exc
            return bytes(row[2])

    def complete(self, rid: str, route: Route, role: str, raw: bytes, *,
                 audit_input: bytes | None = None) -> dict[str, Any]:
        self.check_route(rid, route, role)
        digest = verify_export(raw)
        if (role == 'developer' and audit_input is not None) or (role == 'auditor' and audit_input is None):
            raise ValueError('handoff-input')
        with closing(sqlite3.connect(self.quota.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            proof = db.execute('SELECT gateway,provider,model,request_model,port,dispatch,role,status '
                               'FROM native_runs WHERE id=?', (rid,)).fetchone()
            if proof != (route.gateway, route.provider, route.model, route.request_model, route.port,
                         1, role, 'SEALED'):
                raise ValueError('handoff-run-proof')
            count = db.execute('SELECT COUNT(*) FROM attempts WHERE run_id=?', (rid,)).fetchone()
            if count is None or not 1 <= count[0] <= native_call_limit(route):
                raise ValueError('handoff-run-proof')
            row = db.execute('SELECT status,developer_run,auditor_run,export,export_sha256 FROM pilot_handoffs WHERE id=?',
                             (self.campaign,)).fetchone()
            if row is None:
                raise ValueError('handoff-claim')
            if role == 'developer':
                if row[:3] != ('DEVELOPER_CLAIMED', rid, None):
                    raise ValueError('handoff-claim')
                db.execute('UPDATE pilot_handoffs SET status=?,export=?,export_sha256=? WHERE id=?',
                           ('DEVELOPER_VERIFIED', raw, digest, self.campaign))
                return {'status': 'DEVELOPER_VERIFIED', 'campaign': self.campaign,
                        'developer_export_sha256': digest, 'audit_independence_proven': False}
            if (row[0] != 'AUDITOR_CLAIMED' or row[2] != rid or row[1] == rid
                    or not isinstance(row[3], bytes) or verify_export(row[3]) != row[4]
                    or audit_input != row[3]):
                raise ValueError('handoff-claim')
            db.execute('UPDATE pilot_handoffs SET status=? WHERE id=?', ('HANDOFF_VERIFIED', self.campaign))
            # Audit export may have different tar metadata, but the single
            # file's bytes and mode were checked independently on both sides.
            return {'status': 'HANDOFF_VERIFIED', 'campaign': self.campaign,
                    'developer_run': row[1], 'auditor_run': rid,
                    'developer_export_sha256': row[4], 'audit_input_sha256': row[4],
                    'audit_export_sha256': digest, 'audit_independence_proven': False,
                    'scope': 'separate-model-readonly-public-canary-handoff-not-semantic-review',
                    'cross_runner_proven': False}

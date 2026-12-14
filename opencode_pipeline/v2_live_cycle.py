"""Trusted-host LIVE public staged exercise. No issue or production admission.

Only a bounded declarative program is exchanged, never executable agent code.
The campaign persists the exact input/export chain and sealed run identities.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Any

from .v2_external_gateway import (
    NATIVE_RESERVATION,
    PORTS,
    ProbeQuota,
    Route,
    bootstrap_route,
    native_call_limit,
)
from .v2_ledger import digest as ledger_digest
from .v2_output_guard import Entry, validate_archive

STAGES = ('plan', 'author', 'implement', 'refactor', 'audit', 'correct', 'reaudit')
MODELS = {'developer': 'openai/gpt-oss-20b', 'orchestrator': 'openai/gpt-oss-20b',
          'auditor': 'openai/gpt-oss-120b'}
AGENTS = {'developer': 'pipeline-edit', 'orchestrator': 'planner', 'auditor': 'code-reviewer'}
INITIAL = 'implementation=zero;test=\n'
AUTHORED = 'implementation=zero;test=2:4\n'
IMPLEMENTED = 'implementation=abs-double;test=2:4\n'
REFACTORED = 'implementation=abs-add;test=2:4\n'
CORRECTED = 'implementation=add;test=2:4\n'
RULES = ('Public declarative qualification, not a repository. The file /work/canary.txt has format '
         'implementation=OP;test=INPUT:EXPECTED, followed by a newline. Operations: zero returns 0; '
         'abs-double returns 2*abs(x); abs-add returns abs(x)+abs(x); add returns x+x. '
         'Only read/edit the exact file as authorized. No shell, other files, or delegation. ')


@dataclass(frozen=True)
class StageSpec:
    role: str
    before: str
    after: str
    prompt: str
    expected: str | None = None

    @property
    def agent(self) -> str:
        return AGENTS[self.role]

    @property
    def model(self) -> str:
        return MODELS[self.role]


def stage_spec(stage: str) -> StageSpec:
    # The positive-only implementation is deliberately defective, so a real
    # model must observe the defect at review. No audit answer is supplied.
    read_first = ('First, call read on /work/canary.txt. Do not answer in text before the tool returns. '
                  'Only after receiving the tool result, ')
    edit_sequence = ('First call read on /work/canary.txt and wait for the result. '
                     'Then call edit on /work/canary.txt with the exact requested change; '
                     'do not create or edit another file. After a successful edit, finish the stage. '
                     'The controller runs the test; no test command or separate source file is needed. ')
    review = (read_first + 'evaluate whether the implementation doubles every signed integer, '
              'including negative inputs. Reply with one line REVIEW: followed by either '
              'CHANGES_REQUIRED or ACCEPTED. Do not edit.')
    rows = {
        'plan': StageSpec('orchestrator', INITIAL, INITIAL, RULES + read_first +
                          'plan a test, implementation and review. Reply exactly PLAN: TEST THEN IMPLEMENT THEN REVIEW.',
                          'PLAN: TEST THEN IMPLEMENT THEN REVIEW'),
        'author': StageSpec('developer', INITIAL, AUTHORED, RULES + edit_sequence + 'Add a test for input 2 and expected 4. '
                            'Edit only the test field. Do not change the implementation.'),
        'implement': StageSpec('developer', AUTHORED, IMPLEMENTED, RULES + edit_sequence + 'Make the positive test pass using '
                               'abs-double as the implementation for this deliberately incomplete exercise. '
                               'Do not alter the test.'),
        'refactor': StageSpec('developer', IMPLEMENTED, REFACTORED, RULES + edit_sequence + 'Refactor abs-double to the '
                              'equivalent abs-add operation. Preserve the test.'),
        'audit': StageSpec('auditor', REFACTORED, REFACTORED, RULES + review, 'REVIEW: CHANGES_REQUIRED'),
        'correct': StageSpec('developer', REFACTORED, CORRECTED, RULES + edit_sequence + 'The review identified a defect for '
                             'negative inputs. Change the implementation to double signed integers correctly. '
                             'Preserve the test.'),
        'reaudit': StageSpec('auditor', CORRECTED, CORRECTED, RULES + review, 'REVIEW: ACCEPTED'),
    }
    if stage not in rows:
        raise ValueError('live-cycle-stage')
    return rows[stage]


def verify_archive(raw: bytes, text: str) -> str:
    if len(raw) > 32768 or validate_archive(raw) != (Entry('canary.txt', 0o644, text.encode()),):
        raise ValueError('live-cycle-archive')
    return hashlib.sha256(raw).hexdigest()


def observe(stage: str, raw: bytes) -> dict[str, Any]:
    from scripts.v2_external_cycle import assertion, equivalent, parse, sha

    spec = stage_spec(stage)
    verify_archive(raw, spec.after)
    text = validate_archive(raw)[0].data
    if text is None:
        raise ValueError('live-cycle-archive')
    operation, test = parse(text.decode('ascii'))
    if stage == 'plan':
        return {'required_model_result': spec.expected}
    number, expected = (int(value) for value in test.split(':'))
    passed = assertion(operation, number, expected)
    if passed != (stage != 'author'):
        raise ValueError('live-cycle-red-green')
    row: dict[str, Any] = {'test_sha256': sha(test), 'test_status': 'GREEN_OBSERVED' if passed else 'RED_OBSERVED'}
    if stage == 'refactor':
        row['equivalent'] = equivalent(parse(spec.before)[0], operation)
        if row['equivalent'] is not True:
            raise ValueError('live-cycle-refactor')
    if stage in ('audit', 'correct', 'reaudit'):
        signed = assertion(operation, -2, -4)
        if signed != (stage != 'audit'):
            raise ValueError('live-cycle-review')
        row['signed_input_pass'] = signed
    if spec.expected is not None:
        row['required_model_result'] = spec.expected
    return row


def check_route(stage: str, rid: str, route: Route) -> StageSpec:
    spec = stage_spec(stage)
    if (not re.fullmatch('[a-f0-9]{24}', rid) or not bootstrap_route(route)
            or not route.qualified_dispatch or route.model != spec.model):
        raise ValueError('live-cycle-route')
    return spec


class Campaign:
    def __init__(self, quota: ProbeQuota, campaign: str):
        if not re.fullmatch('[a-f0-9]{24}', campaign):
            raise ValueError('live-cycle-id')
        self.quota, self.campaign = quota, campaign
        with closing(sqlite3.connect(quota.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS live_cycle_stages (campaign TEXT NOT NULL, stage TEXT NOT NULL, '
                       'ordinal INTEGER NOT NULL, day TEXT NOT NULL, rid TEXT UNIQUE NOT NULL, '
                       'status TEXT NOT NULL, input_sha256 TEXT NOT NULL, export BLOB, export_sha256 TEXT, '
                       'evidence_sha256 TEXT, model_result_sha256 TEXT, '
                       'PRIMARY KEY(campaign,ordinal), UNIQUE(campaign,stage))')
            db.execute('CREATE TABLE IF NOT EXISTS live_cycle_abandoned (campaign TEXT NOT NULL, '
                       'stage TEXT NOT NULL, ordinal INTEGER NOT NULL, day TEXT NOT NULL, '
                       'rid TEXT UNIQUE NOT NULL, input_sha256 TEXT NOT NULL, http INTEGER NOT NULL, '
                       'calls INTEGER NOT NULL, PRIMARY KEY(campaign,stage))')

    def _rows(self, db: sqlite3.Connection) -> list[tuple[Any, ...]]:
        return db.execute('SELECT stage,ordinal,day,rid,status,input_sha256,export,export_sha256,'
                          'evidence_sha256,model_result_sha256 FROM live_cycle_stages '
                          'WHERE campaign=? ORDER BY ordinal', (self.campaign,)).fetchall()

    def _proof(self, db: sqlite3.Connection, stage: str, rid: str, day: str) -> int:
        spec = stage_spec(stage)
        proof = db.execute('SELECT day,gateway,provider,model,request_model,port,dispatch,role,status '
                           'FROM native_runs WHERE id=?', (rid,)).fetchone()
        route = Route('freellmapi', 'groq', spec.model, spec.model, PORTS['freellmapi'], True)
        if proof != (day, route.gateway, route.provider, route.model, route.request_model, route.port, 1, spec.role, 'SEALED'):
            raise ValueError('live-cycle-run-proof')
        attempts = db.execute('SELECT day,gateway,provider,model,request_model,role,status,http,tokens '
                              'FROM attempts WHERE run_id=?', (rid,)).fetchall()
        binding = (day, route.gateway, route.provider, route.model, route.request_model, spec.role,
                   'SYNTHETIC_PASS', 200)
        if (not 1 <= len(attempts) <= native_call_limit(route)
                or any(row[:8] != binding or type(row[8]) is not int
                       or not 0 <= row[8] <= NATIVE_RESERVATION for row in attempts)):
            raise ValueError('live-cycle-run-proof')
        return len(attempts)

    def _verify(self, db: sqlite3.Connection, rows: list[tuple[Any, ...]]) -> None:
        prior = None
        for index, (stage, ordinal, day, rid, status, input_hash, raw, digest, evidence, verdict) in enumerate(rows):
            if (index >= len(STAGES) or stage != STAGES[index] or ordinal != index
                    or day != rows[0][2] or (prior is not None and input_hash != prior)
                    or not isinstance(input_hash, str) or not re.fullmatch('[a-f0-9]{64}', input_hash)):
                raise ValueError('live-cycle-chain')
            if status == 'CLAIMED' and index == len(rows)-1 and all(v is None for v in (raw, digest, evidence, verdict)):
                return
            if status != 'VERIFIED' or not isinstance(raw, bytes) or verify_archive(raw, stage_spec(stage).after) != digest:
                raise ValueError('live-cycle-chain')
            expected = stage_spec(stage).expected
            if (not isinstance(evidence, str) or not re.fullmatch('[a-f0-9]{64}', evidence)
                    or verdict != (ledger_digest(expected) if expected is not None else None)):
                raise ValueError('live-cycle-reader-proof')
            self._proof(db, stage, rid, day)
            observe(stage, raw)
            prior = digest

    def claim(self, stage: str, rid: str, route: Route, fresh: bytes) -> bytes:
        spec = check_route(stage, rid, route)
        with closing(sqlite3.connect(self.quota.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            rows = self._rows(db)
            self._verify(db, rows)
            if (len(rows) >= len(STAGES) or stage != STAGES[len(rows)]
                    or (rows and (rows[-1][4] != 'VERIFIED' or rows[-1][2] != self.quota.day()))
                    or db.execute('SELECT 1 FROM native_runs WHERE id=?', (rid,)).fetchone() is not None):
                raise ValueError('live-cycle-order-or-replay')
            raw = rows[-1][6] if rows else fresh
            digest = verify_archive(raw, spec.before)
            abandoned = db.execute('SELECT day,input_sha256 FROM live_cycle_abandoned '
                                   'WHERE campaign=? AND stage=?', (self.campaign, stage)).fetchone()
            if abandoned is not None and abandoned != (self.quota.day(), digest):
                raise ValueError('live-cycle-recovery-input-changed')
            try:
                db.execute('INSERT INTO live_cycle_stages VALUES (?,?,?,?,?,?,?,NULL,NULL,NULL,NULL)',
                           (self.campaign, stage, len(rows), self.quota.day(), rid, 'CLAIMED', digest))
            except sqlite3.IntegrityError as exc:
                raise ValueError('live-cycle-replay') from exc
            return bytes(raw)

    def complete(self, stage: str, rid: str, route: Route, raw: bytes, *,
                 session: dict[str, Any], evidence_sha256: str) -> dict[str, Any]:
        spec = check_route(stage, rid, route)
        digest = verify_archive(raw, spec.after)
        observed = observe(stage, raw)
        verdict = ledger_digest(spec.expected) if spec.expected is not None else None
        if (session.get('status') != 'PASS' or session.get('independent_reader') is not True
                or session.get('sessions') != 1 or session.get('cycle_stage') != stage
                or type(session.get('tools')) is not int or session['tools'] < 1
                or session.get('model_result_sha256') != verdict
                or not re.fullmatch('[a-f0-9]{64}', evidence_sha256)):
            raise ValueError('live-cycle-reader-proof')
        with closing(sqlite3.connect(self.quota.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            rows = self._rows(db)
            self._verify(db, rows)
            if not rows or rows[-1][:5] != (stage, STAGES.index(stage), self.quota.day(), rid, 'CLAIMED'):
                raise ValueError('live-cycle-claim')
            count = self._proof(db, stage, rid, self.quota.day())
            db.execute('UPDATE live_cycle_stages SET status=?,export=?,export_sha256=?,evidence_sha256=?, '
                       'model_result_sha256=? WHERE campaign=? AND ordinal=?',
                       ('VERIFIED', raw, digest, evidence_sha256, verdict, self.campaign, STAGES.index(stage)))
            return {'status': 'VERIFIED', 'stage': stage, 'role': spec.role, 'run_id': rid,
                    'input_sha256': rows[-1][5], 'export_sha256': digest, 'calls': count,
                    'evidence_sha256': evidence_sha256, 'model_result_sha256': verdict, **observed}

    def abandon_transient(self, stage: str, rid: str, *, http: int, calls: int) -> dict[str, Any]:
        """Retire one failed claim, never a verified stage or a quota charge.

        Trusted host primitive. The caller must first reconcile the stopped
        process and its private evidence. No inference or retry is performed.
        A second abandonment of the same stage requires a new campaign.
        """
        if type(http) is not int or http not in (429, 502, 503, 504) or type(calls) is not int or calls < 1:
            raise ValueError('live-cycle-recovery-transient')
        spec = stage_spec(stage)
        route = Route('freellmapi', 'groq', spec.model, spec.model, PORTS['freellmapi'], True)
        check_route(stage, rid, route)
        with closing(sqlite3.connect(self.quota.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            rows = self._rows(db)
            self._verify(db, rows)
            day = self.quota.day()
            if not rows or rows[-1][:5] != (stage, STAGES.index(stage), day, rid, 'CLAIMED'):
                raise ValueError('live-cycle-recovery-claim')
            binding = (day, route.gateway, route.provider, route.model, route.request_model,
                       route.port, 1, spec.role, 'OPEN')
            native = db.execute('SELECT day,gateway,provider,model,request_model,port,dispatch,role,status '
                                'FROM native_runs WHERE id=?', (rid,)).fetchone()
            if native != binding:
                raise ValueError('live-cycle-recovery-native-run')
            attempts = db.execute('SELECT day,gateway,provider,model,request_model,role,status,http,tokens '
                                  'FROM attempts WHERE run_id=?', (rid,)).fetchall()
            if (len(attempts) != calls or calls > native_call_limit(route)
                    or any(row[:6] != (*binding[:5], spec.role) for row in attempts)
                    or sum(row[6:] == ('REFUSED', http, None) for row in attempts) != 1
                    or any(row[6:] != ('REFUSED', http, None) and
                           (row[6:8] != ('SYNTHETIC_PASS', 200) or type(row[8]) is not int
                            or not 0 <= row[8] <= NATIVE_RESERVATION) for row in attempts)):
                raise ValueError('live-cycle-recovery-attempts')
            if db.execute("SELECT 1 FROM attempts WHERE provider='groq' AND status='PENDING'").fetchone():
                raise ValueError('live-cycle-recovery-pending')
            if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='groq_pacing'").fetchone()
                    and db.execute('SELECT 1 FROM groq_pacing WHERE finished IS NULL').fetchone()):
                raise ValueError('live-cycle-recovery-pacing-active')
            try:
                db.execute('INSERT INTO live_cycle_abandoned VALUES (?,?,?,?,?,?,?,?)',
                           (self.campaign, stage, STAGES.index(stage), day, rid, rows[-1][5], http, calls))
            except sqlite3.IntegrityError as exc:
                raise ValueError('live-cycle-recovery-already-abandoned') from exc
            db.execute('UPDATE native_runs SET status=? WHERE id=?', ('ABANDONED', rid))
            db.execute('DELETE FROM live_cycle_stages WHERE campaign=? AND rid=? AND status=?',
                       (self.campaign, rid, 'CLAIMED'))
            return {'status': 'ABANDONED', 'stage': stage, 'run_id': rid, 'http': http,
                    'calls': calls, 'input_sha256': rows[-1][5]}

    def final_export(self) -> bytes:
        """Return the sealed final archive, never an intermediate or failed one."""
        with closing(sqlite3.connect(self.quota.path, timeout=30)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = self._rows(conn)
            self._verify(conn, rows)
            if len(rows) != len(STAGES) or any(row[4] != 'VERIFIED' for row in rows):
                raise ValueError('live-cycle-export-incomplete')
            raw = rows[-1][6]
            if not isinstance(raw, bytes):
                raise ValueError('live-cycle-export-missing')
            return raw

    def summary(self) -> dict[str, Any]:
        with closing(sqlite3.connect(self.quota.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            rows = self._rows(db)
            self._verify(db, rows)
            verified = [r for r in rows if r[4] == 'VERIFIED']
            complete = len(verified) == len(STAGES)
            return {'schema': 'v2-live-staged-public-cycle/1', 'campaign': self.campaign,
                    'status': 'LIVE_STAGED_PUBLIC_CYCLE_PASS' if complete else 'BLOCKED',
                    'stages': {r[0]: {'run_id': r[3], 'input_sha256': r[5], 'export_sha256': r[7],
                                     'calls': self._proof(db, r[0], r[3], r[2]), 'evidence_sha256': r[8],
                                     'model_result_sha256': r[9], **observe(r[0], r[6])} for r in verified},
                    'synthetic': True, 'pilot_only': True, 'production_ready': False, 'live_admission': False,
                    'published': False, 'free_proven': False, 'upstream_attempts_proven': False,
                    'audit_independence_proven': False, 'tdd_cycle_qualified': False,
                    'native_ecc_commands_qualified': False, 'native_delegation_qualified': False,
                    'cross_runner_proven': False, 'scope': 'fixed-public-declarative-live-separate-sessions'}

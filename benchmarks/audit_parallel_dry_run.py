"""V2-L11 rehearsal only: trusted Python fixtures, never agents or repository code.

No production runner imports this module. Threads are NOT a security boundary;
only bounded trusted fixture functions may run here. The ledger counts synthetic
validation operations, not model calls or billed tokens.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from opencode_pipeline.v2_budget import valid_id

PHASES = ('quality', 'security', 'tests')


class Denied(RuntimeError):
    pass


@dataclass(frozen=True)
class Limits:
    runs: int
    operations: int
    corrections: int
    slots: int

    def __post_init__(self) -> None:
        if (any(type(n) is not int or n < 1 for n in (self.runs, self.operations, self.slots))
                or type(self.corrections) is not int or not 0 <= self.corrections <= 4
                or self.slots > 3 or self.runs > 100 or self.operations > 10000):
            raise ValueError('invalid synthetic limits')


class RootLedger:
    """Trusted local rehearsal DB; no identity authentication or distributed leases.

    Root IDs are supplied by the test supervisor, not by issue metadata. A failed
    or uncertain batch is charged. No stale reclaim, refund, or reset on restart.
    """
    def __init__(self, path: Path, root: str, limits: Limits) -> None:
        if not valid_id(root):
            raise ValueError('invalid root')
        self.path, self.root, self.limits = path, root, limits
        with closing(self.connect()) as db, db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS roots (
                    id TEXT PRIMARY KEY, runs INTEGER, operations INTEGER, corrections INTEGER, slots INTEGER);
                CREATE TABLE IF NOT EXISTS batches (
                    root TEXT REFERENCES roots(id), id TEXT, slots INTEGER, operations INTEGER,
                    correction INTEGER, status TEXT NOT NULL, PRIMARY KEY(root,id));
            ''')
            db.execute('BEGIN IMMEDIATE')
            values = (limits.runs, limits.operations, limits.corrections, limits.slots)
            db.execute('INSERT OR IGNORE INTO roots VALUES (?,?,?,?,?)', (root, *values))
            if db.execute('SELECT runs,operations,corrections,slots FROM roots WHERE id=?', (root,)).fetchone() != values:
                raise Denied('root limits cannot be replaced')

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def reserve(self, batch: str, slots: int, *, correction: bool = False) -> None:
        if not valid_id(batch) or type(slots) is not int or not 1 <= slots <= 3 or type(correction) is not bool:
            raise Denied('invalid reservation')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            runs, operations, corrections, active = db.execute('''SELECT COUNT(*),
                COALESCE(SUM(operations),0), COALESCE(SUM(correction),0),
                COALESCE(SUM(CASE WHEN status IN ('active','uncertain') THEN slots ELSE 0 END),0)
                FROM batches WHERE root=?''', (self.root,)).fetchone()
            if (runs >= self.limits.runs or operations + len(PHASES) > self.limits.operations
                    or corrections + int(correction) > self.limits.corrections
                    or active + slots > self.limits.slots):
                raise Denied('root budget exhausted')
            try:
                db.execute('INSERT INTO batches VALUES (?,?,?,?,?,?)',
                           (self.root, batch, slots, len(PHASES), int(correction), 'active'))
            except sqlite3.IntegrityError as exc:
                raise Denied('replayed batch') from exc

    def finish(self, batch: str, status: str) -> None:
        if status not in ('ok', 'failed', 'uncertain'):
            raise ValueError('invalid terminal status')
        with closing(self.connect()) as db, db:
            cur = db.execute("UPDATE batches SET status=? WHERE root=? AND id=? AND status='active'",
                             (status, self.root, batch))
            if cur.rowcount != 1:
                raise Denied('batch missing or already sealed')

    def summary(self) -> dict[str, int]:
        with closing(self.connect()) as db:
            rows = db.execute('SELECT slots,operations,correction,status FROM batches WHERE root=?',
                              (self.root,)).fetchall()
        return {'batches': len(rows), 'synthetic_operations': sum(r[1] for r in rows),
                'corrections': sum(r[2] for r in rows),
                'active_slots': sum(r[0] for r in rows if r[3] in ('active', 'uncertain'))}


@dataclass(frozen=True)
class Evidence:
    batch: str
    phase: str
    snapshot: str
    passed: bool


def snapshot_id(data: bytes) -> str:
    if type(data) is not bytes or not 1 <= len(data) <= 1024 * 1024:
        raise ValueError('bounded immutable synthetic bytes required')
    return hashlib.sha256(data).hexdigest()


def verify_evidence(batch: str, data: bytes, evidence: Sequence[Evidence]) -> bool:
    """Only an internal structural check, NOT authentication of agent output."""
    digest = snapshot_id(data)
    return (len(evidence) == len(PHASES)
            and all(type(e) is Evidence and e.batch == batch and e.snapshot == digest
                    and type(e.phase) is str and e.phase in PHASES
                    and e.passed is True for e in evidence)
            and {e.phase for e in evidence} == set(PHASES))


def fixture_check(phase: str, data: bytes) -> bool:
    """Bounded synthetic rules. Not a real scanner, test runner or model."""
    return {'quality': b'QUALITY_FAIL', 'security': b'SECURITY_FAIL',
            'tests': b'TEST_FAIL'}[phase] not in data


def rehearse(ledger: RootLedger, batch: str, data: bytes, slots: int, *, correction: bool = False) -> dict:
    """Run three trusted in-memory checks; wait for ALL workers before sealing.

    There is deliberately no generic command/agent callback or timeout API.
    Real cancellation, cgroups, and read-only mounts belong to later integration.
    """
    digest = snapshot_id(data)
    ledger.reserve(batch, slots, correction=correction)
    started = time.monotonic()
    evidence = []
    status = 'uncertain'
    try:
        def worker(phase: str) -> Evidence:
            return Evidence(batch, phase, digest, fixture_check(phase, data))
        with ThreadPoolExecutor(max_workers=slots) as pool:
            futures = [pool.submit(worker, p) for p in PHASES]
            for f in futures:
                evidence.append(f.result())
        status = 'ok' if verify_evidence(batch, data, evidence) else 'failed'
    except Exception:
        # Executor context has joined its trusted workers. No implicit retry.
        status = 'failed'
    finally:
        ledger.finish(batch, status)
    return {'synthetic': True, 'production_ready': False, 'runtime_executed': False,
            'batch': batch, 'snapshot': digest, 'status': status, 'slots': slots,
            'elapsed_seconds': time.monotonic() - started,
            'evidence': [e.__dict__ for e in evidence], 'ledger': ledger.summary(),
            'cost': None, 'benchmark_conclusion': 'not_evaluated'}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--root', default='synthetic/root/1')
    parser.add_argument('--batch', required=True)
    parser.add_argument('--slots', type=int, choices=(1, 2, 3), required=True)
    parser.add_argument('--fixture', choices=('ok', 'quality', 'security', 'tests'), default='ok')
    parser.add_argument('--correction', action='store_true')
    args = parser.parse_args()
    data = {'ok': b'synthetic fixture', 'quality': b'QUALITY_FAIL',
            'security': b'SECURITY_FAIL', 'tests': b'TEST_FAIL'}[args.fixture]
    # These are demonstration limits, not approved operational budgets.
    ledger = RootLedger(args.db, args.root, Limits(3, 9, 2, 3))
    with args.out.open('x', encoding='utf-8') as stream:
        result = rehearse(ledger, args.batch, data, args.slots, correction=args.correction)
        json.dump(result, stream, indent=2)
        stream.write('\n')
    return 0 if result['status'] == 'ok' else 1


if __name__ == '__main__':
    raise SystemExit(main())

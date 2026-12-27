"""Offline V2 route planning and conservative host-local campaign reservations.

The input tariffs are normalized operator-reviewed evidence, not a provider API
attestation. This module does not launch agents, fetch prices, or authorize
publication. Existing transport-level limits must still be enforced separately.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting
from opencode_pipeline.v2_acceptance_resume import read_private
from opencode_pipeline.v2_contract import parse_json
from scripts.v2_r13_private_transport import CALL_CAP

SHA = re.compile(r'[0-9a-f]{64}\Z')
MAX_QUOTE_AGE = setting('v2_ext_routing.max_quote_age', 300)
MAX_INPUT = setting('v2_ext_routing.max_input', 65536)
ROLES = {
    'private-issue': {'orchestrator': 'groq/openai/gpt-oss-20b',
                      'developer': 'groq/openai/gpt-oss-20b',
                      'auditor': 'groq/openai/gpt-oss-120b'},
    'public-edit': {'developer': 'opencode/big-pickle'},
}
# Conservative local campaign caps, NOT published provider limits. Private
# issue calls are a shared phase budget (four phases), not per-agent calls.
CAPS = {'groq': (CALL_CAP, CALL_CAP), 'opencode': (12, 50)}
REQUEST_KEYS = frozenset(('purpose', 'campaign_id', 'account_sha256', 'scope_sha256',
                          'calls', 'confirm_free_only', 'authorize_external_processing'))
QUOTE_KEYS = frozenset(('model', 'account_sha256', 'observed_at', 'expires_at', 'evidence_sha256', 'tiers'))
PRICE_KEYS = frozenset(('input', 'output', 'cache_read', 'cache_write', 'request'))


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


def pin(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA.fullmatch(value))


def models_for(purpose: str) -> tuple[str, ...]:
    if purpose not in ROLES:
        raise ValueError('v2-route-purpose')
    return tuple(sorted(set(ROLES[purpose].values())))


def utc_day(now: int) -> str:
    if type(now) is not int or not 0 < now < 4102444800:
        raise ValueError('v2-route-clock')
    return datetime.fromtimestamp(now, UTC).date().isoformat()


def preview(request: dict[str, Any], quotes: list[dict[str, Any]], *, now: int) -> dict[str, Any]:
    utc_day(now)
    if (not isinstance(request, dict) or set(request) != REQUEST_KEYS
            or not isinstance(request['purpose'], str) or request['purpose'] not in ROLES
            or any(not pin(request[k]) for k in ('campaign_id', 'account_sha256', 'scope_sha256'))
            or request['confirm_free_only'] is not True or request['authorize_external_processing'] is not True):
        raise ValueError('v2-route-authorization')
    purpose = request['purpose']
    private = purpose == 'private-issue'
    calls = request['calls']
    if type(calls) is not int or not (4 if private else 1) <= calls <= (CALL_CAP // 4 if private else 12):
        raise ValueError('v2-route-budget')
    expected = models_for(purpose)
    if not isinstance(quotes, list) or len(quotes) != len(expected):
        raise ValueError('v2-price-inventory')
    found: dict[str, dict[str, Any]] = {}
    for q in quotes:
        if (not isinstance(q, dict) or set(q) != QUOTE_KEYS or not isinstance(q['model'], str)
                or q['model'] not in expected or q['model'] in found
                or q['account_sha256'] != request['account_sha256'] or not pin(q['evidence_sha256'])
                or type(q['observed_at']) is not int or type(q['expires_at']) is not int
                or not 0 <= now - q['observed_at'] < MAX_QUOTE_AGE
                or not now < q['expires_at'] <= q['observed_at'] + MAX_QUOTE_AGE
                or not isinstance(q['tiers'], list) or not 1 <= len(q['tiers']) <= 32):
            raise ValueError('v2-price-evidence')
        for tier in q['tiers']:
            if (not isinstance(tier, dict) or set(tier) != PRICE_KEYS
                    or any(type(v) not in (int, float) or v != 0 for v in tier.values())):
                raise ValueError('v2-price-not-explicit-zero')
        found[q['model']] = q
    provider = 'groq' if private else 'opencode'
    return {'schema': 'v3-route-plan/1', 'request': dict(request), 'provider': provider,
            'transport': 'freellmapi-private' if private else 'opencode-native',
            'role_models': dict(ROLES[purpose]), 'reserved_calls': calls * (4 if private else 1),
            'day_cap': CAPS[provider][0], 'month_cap': CAPS[provider][1],
            'quote_sha256': fingerprint([found[m] for m in expected]),
            'quote_expires_at': min(q['expires_at'] for q in found.values()),
            'price_status': 'OPERATOR_SNAPSHOT_ZERO', 'automatic_fallback': False,
            'automatic_retry': False, 'free_proven': False, 'upstream_attempts_proven': False,
            'audit_independence_proven': False, 'production_ready': False,
            'launch_authorized': False, 'published': False}


class RoutingLedger:
    """One dedicated private ledger per host; reservations are never refunded.

    Limits aggregate per provider (including changed account labels), not per
    model. Periods refer to the UTC reservation date, not upstream billing.
    """

    def __init__(self, directory: Path):
        directory = directory.absolute()
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or directory.resolve() != directory
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError('v2-routing-directory')
        self.path = directory / 'routing.sqlite3'
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise ValueError('v2-routing-database')
        finally:
            os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS reservations (campaign TEXT PRIMARY KEY, '
                       'provider TEXT NOT NULL, day TEXT NOT NULL, calls INTEGER NOT NULL CHECK(calls>0), '
                       'plan_sha256 TEXT NOT NULL)')

    @staticmethod
    def _counts(db: sqlite3.Connection, provider: str, day: str) -> tuple[int, int]:
        if provider not in CAPS:
            raise ValueError('v2-routing-provider')
        day_count = db.execute('SELECT COALESCE(SUM(calls),0) FROM reservations WHERE provider=? AND day=?',
                               (provider, day)).fetchone()[0]
        month_count = db.execute('SELECT COALESCE(SUM(calls),0) FROM reservations WHERE provider=? AND day LIKE ?',
                                 (provider, day[:7] + '-%')).fetchone()[0]
        if (type(day_count) is not int or type(month_count) is not int
                or not 0 <= day_count <= month_count):
            raise ValueError('v2-routing-counts')
        return day_count, month_count

    def summary(self, provider: str, *, now: int) -> dict[str, Any]:
        day = utc_day(now)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute('BEGIN')
            today, month = self._counts(db, provider, day)
        daily_cap, monthly_cap = CAPS[provider]
        return {'provider': provider, 'day': day, 'day_reserved': today, 'month_reserved': month,
                'day_remaining': max(0, daily_cap - today), 'month_remaining': max(0, monthly_cap - month),
                'scope': 'host-local-campaign-reservations', 'cross_runner_proven': False,
                'free_proven': False, 'production_ready': False}

    def reserve(self, request: dict[str, Any], quotes: list[dict[str, Any]], approve: str, *, now: int) -> dict[str, Any]:
        plan = preview(request, quotes, now=now)
        digest = fingerprint(plan)
        if not pin(approve) or not hmac.compare_digest(digest, approve):
            raise ValueError('v2-routing-approval')
        day = utc_day(now)
        provider, calls = plan['provider'], plan['reserved_calls']
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            today, month = self._counts(db, provider, day)
            daily_cap, monthly_cap = CAPS[provider]
            if today + calls > daily_cap or month + calls > monthly_cap:
                raise ValueError('v2-routing-local-cap')
            try:
                db.execute('INSERT INTO reservations VALUES (?,?,?,?,?)',
                           (request['campaign_id'], provider, day, calls, digest))
            except sqlite3.IntegrityError as exc:
                raise ValueError('v2-routing-campaign-replay') from exc
        return {'status': 'RESERVED', 'plan_sha256': digest, 'provider': provider, 'day': day,
                'reserved_calls': calls, 'scope': 'host-local-campaign-reservations',
                'cross_runner_proven': False, 'free_proven': False, 'production_ready': False,
                'launch_authorized': False}


def reserve_dispatch(ledger: RoutingLedger, row: dict[str, Any], approve: str, *,
                     purpose: str, scope_sha256: str, calls: int, now: int) -> dict[str, Any]:
    """Bind a separately reviewed route plan to the actual controller inputs."""
    if not isinstance(row, dict) or set(row) != {'request', 'quotes'}:
        raise ValueError('v2-routing-input')
    request = row['request']
    if (not isinstance(request, dict) or request.get('purpose') != purpose
            or request.get('scope_sha256') != scope_sha256 or type(calls) is not int
            or request.get('calls') != calls):
        raise ValueError('v2-routing-dispatch-binding')
    return ledger.reserve(request, row['quotes'], approve, now=now)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('preview', 'reserve'):
        command = commands.add_parser(action)
        command.add_argument('--input', required=True, type=Path)
        if action == 'reserve':
            command.add_argument('--ledger', required=True, type=Path)
            command.add_argument('--approve', required=True)
    summary = commands.add_parser('summary')
    summary.add_argument('--ledger', required=True, type=Path)
    summary.add_argument('--provider', choices=sorted(CAPS), required=True)
    args = parser.parse_args(argv)
    try:
        now = int(time.time())
        if args.action == 'summary':
            result = RoutingLedger(args.ledger).summary(args.provider, now=now)
        else:
            row = parse_json(read_private(args.input, MAX_INPUT))
            if not isinstance(row, dict) or set(row) != {'request', 'quotes'}:
                raise ValueError('v2-routing-input')
            if args.action == 'preview':
                plan = preview(row['request'], row['quotes'], now=now)
                result = {'status': 'REVIEW_REQUIRED', 'plan': plan, 'approve_sha256': fingerprint(plan)}
            else:
                result = RoutingLedger(args.ledger).reserve(row['request'], row['quotes'], args.approve, now=now)
    except (ValueError, TypeError, OSError, sqlite3.Error):
        print(json.dumps({'status': 'BLOCKED', 'production_ready': False, 'launch_authorized': False}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

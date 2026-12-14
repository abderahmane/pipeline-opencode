"""Hosted LIVE reservations with append-only per-day Git ledgers.

A non-force ref update reserves a campaign budget on each covered UTC day.
Failed and partial reservations are never refunded. The read-only inference
job verifies the ledger entries, then drops its GitHub token. Only the shared
local campaign quota authorizes sends. This is not a global quota service.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import requests
from requests.exceptions import RequestException

from opencode_pipeline.v2_external_gateway import (
    NATIVE_DAILY_CALLS,
    ProbeQuota,
    Reply,
    Reservation,
    Route,
    Transport,
    native_call_limit,
)
from opencode_pipeline.v2_recovery import durable
from scripts import v2_install as install

BRANCH = 'refs/heads/opencode-v2-freellmapi'
SCHEMA = 'v2-github-live-reservation/2'
REF_PREFIX = 'refs/heads/opencode-v2-live-quota/groq-'
# Coverage planning, never a forbidden start hour. The job is bounded to 60
# minutes; reserve a second day when the reservation may lead to a crossing.
COVERAGE = timedelta(hours=2)
# A delayed runner must not send into an unreserved day.
SEND_COVERAGE = timedelta(minutes=5)
DEFAULT_BUDGET = 50
MIN_BUDGET = 7
LEGACY_DAILY_CAP = 100


def now() -> datetime:
    return datetime.now(UTC)


def _sha(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{40}', value):
        raise ValueError('github-live-sha')
    return value


def source() -> dict[str, str]:
    if install.git('status', '--porcelain', '--untracked-files=all'):
        raise ValueError('github-live-dirty-source')
    return {'commit': _sha(install.clean_commit()), 'tree': _sha(install.git('rev-parse', 'HEAD^{tree}'))}


def _context() -> dict[str, Any]:
    repo = os.getenv('GITHUB_REPOSITORY', '')
    run = os.getenv('GITHUB_RUN_ID', '')
    if (os.getenv('GITHUB_ACTIONS') != 'true' or os.getenv('RUNNER_ENVIRONMENT') != 'github-hosted'
            or os.getenv('GITHUB_EVENT_NAME') != 'workflow_dispatch' or os.getenv('GITHUB_REF') != BRANCH
            or os.getenv('GITHUB_RUN_ATTEMPT') != '1' or not re.fullmatch('[1-9][0-9]{0,19}', run)
            or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
            or os.getenv('GITHUB_WORKFLOW_REF') != repo + '/.github/workflows/quality-v2-maintenance.yml@' + BRANCH):
        raise ValueError('github-live-context')
    return {'repository': repo, 'run_id': run, 'attempt': 1, 'commit': _sha(os.getenv('GITHUB_SHA'))}


def _day(value: Any) -> str:
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError('github-live-day')
    return value


def _days(day: str, values: Any) -> list[str]:
    if not isinstance(values, list) or len(values) not in (1, 2) or values[0] != day:
        raise ValueError('github-live-days')
    result = [_day(value) for value in values]
    if len(result) == 2 and result[1] != (date.fromisoformat(day) + timedelta(days=1)).isoformat():
        raise ValueError('github-live-days')
    return result


def _budget(value: Any) -> int:
    if type(value) is not int or not MIN_BUDGET <= value <= NATIVE_DAILY_CALLS:
        raise ValueError('github-live-budget')
    return int(value)


def _metadata(day: str, days: list[str], budget: int) -> dict[str, Any]:
    context = _context()
    identity = source()
    if identity['commit'] != context['commit']:
        raise ValueError('github-live-source-or-cap')
    return {'schema': SCHEMA, **context, 'tree': identity['tree'], 'day': day,
            'days': _days(day, days), 'budget': _budget(budget),
            'provider': 'groq', 'cap': NATIVE_DAILY_CALLS, 'ref': REF_PREFIX + day}


def _validate_metadata(metadata: Any, *, historical: bool = False) -> dict[str, Any]:
    fields = {'schema', 'repository', 'run_id', 'attempt', 'commit', 'tree', 'day',
              'days', 'budget', 'provider', 'cap', 'ref'}
    if (not isinstance(metadata, dict) or set(metadata) != fields
            or metadata['schema'] != SCHEMA or metadata['provider'] != 'groq'
            or type(metadata['cap']) is not int or metadata['cap'] not in (
                (LEGACY_DAILY_CAP, NATIVE_DAILY_CALLS) if historical else (NATIVE_DAILY_CALLS,))
            or type(metadata['attempt']) is not int or metadata['attempt'] != 1
            or metadata['repository'] != _context()['repository']
            or not isinstance(metadata['run_id'], str)
            or not re.fullmatch('[1-9][0-9]{0,19}', metadata['run_id'])):
        raise ValueError('github-live-metadata')
    day = _day(metadata['day'])
    _days(day, metadata['days'])
    if _budget(metadata['budget']) > metadata['cap']:
        raise ValueError('github-live-budget')
    _sha(metadata['commit'])
    _sha(metadata['tree'])
    if metadata['ref'] != REF_PREFIX + day:
        raise ValueError('github-live-metadata')
    return dict(metadata)


def _covered(metadata: dict[str, Any], *, send: bool = False) -> None:
    instant = now()
    days = metadata['days']
    if (instant.date().isoformat() not in days
            or (send and (instant + SEND_COVERAGE).date().isoformat() not in days)):
        raise ValueError('github-live-unreserved-day')


def _reservation_ids(value: Any, days: list[str]) -> list[str]:
    if not isinstance(value, str):
        raise ValueError('github-live-sha')
    ids = [_sha(part) for part in value.split(',')]
    if len(ids) != len(days) or len(set(ids)) != len(ids):
        raise ValueError('github-live-sha')
    return ids


def _message(metadata: dict[str, Any]) -> str:
    return json.dumps(metadata, sort_keys=True, separators=(',', ':'))


class Api:
    """Fixed HTTPS origin; no redirects, retries or ambient proxy credentials."""

    def __init__(self, token: str):
        if not token or len(token) > 4096 or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError('github-live-token')
        self.repo = str(_context()['repository'])
        self.token = token

    def call(self, method: str, path: str, expected: int, body: dict[str, Any] | None = None, *, missing_ok: bool = False) -> dict[str, Any]:
        with requests.Session() as session:
            session.trust_env = False
            response = session.request(method, 'https://api.github.com/repos/' + self.repo + '/' + path,
                                       json=body, timeout=(10, 30), allow_redirects=False,
                                       headers={'Authorization': 'Bearer ' + self.token,
                                                'Accept': 'application/vnd.github+json',
                                                'X-GitHub-Api-Version': '2022-11-28'})
            if missing_ok and method == 'GET' and response.status_code == 404:
                return {}
            if response.status_code != expected or len(response.content) > 1024 * 1024:
                raise ValueError('github-live-api-status')
            row = response.json()
            if not isinstance(row, dict):
                raise ValueError('github-live-api-object')
            return dict(row)


def _ref(row: dict[str, Any], day: str) -> str:
    target = row.get('object')
    if (row.get('ref') != REF_PREFIX + day or not isinstance(target, dict)
            or target.get('type') != 'commit'):
        raise ValueError('github-live-ref')
    return _sha(target.get('sha'))


def _entry(api: Api, sha: str, day: str) -> tuple[dict[str, Any], str | None]:
    commit = api.call('GET', 'git/commits/' + sha, 200)
    message = commit.get('message')
    if not isinstance(message, str):
        raise ValueError('github-live-ledger-entry')
    entry = json.loads(message)
    if (not isinstance(entry, dict) or set(entry) != {'metadata', 'ledger_day', 'previous'}
            or entry['ledger_day'] != day or _message(entry) != commit.get('message')):
        # Old whole-day reservations and unknown formats are never migrated
        # or overwritten: the entire old allocation remains burned.
        raise ValueError('github-live-ledger-entry')
    metadata = _validate_metadata(entry['metadata'], historical=True)
    previous = None if entry['previous'] is None else _sha(entry['previous'])
    tree = commit.get('tree')
    parents = commit.get('parents')
    if (day not in metadata['days'] or commit.get('sha') != sha
            or not isinstance(tree, dict) or tree.get('sha') != metadata['tree']
            or not isinstance(parents, list) or len(parents) != 1 or not isinstance(parents[0], dict)
            or parents[0].get('sha') != (previous or metadata['commit'])):
        raise ValueError('github-live-remote-proof')
    return metadata, previous


def _ledger(api: Api, day: str) -> list[tuple[str, dict[str, Any]]]:
    ref = api.call('GET', 'git/ref/' + (REF_PREFIX + day).removeprefix('refs/'), 200, missing_ok=True)
    if not ref:
        return []
    head: str | None = _ref(ref, day)
    rows: list[tuple[str, dict[str, Any]]] = []
    used = 0
    runs: set[str] = set()
    while head is not None:
        if len(rows) >= NATIVE_DAILY_CALLS // MIN_BUDGET or any(sha == head for sha, _ in rows):
            raise ValueError('github-live-ledger-bound')
        metadata, previous = _entry(api, head, day)
        used += metadata['budget']
        if used > NATIVE_DAILY_CALLS or metadata['run_id'] in runs:
            raise ValueError('github-live-ledger-cap-or-replay')
        runs.add(metadata['run_id'])
        rows.append((head, metadata))
        head = previous
    # Preserve all historical debits and validate them under the cap in
    # force when written. A ledger may transition 100 -> 1000 only once.
    used = 0
    previous_cap = LEGACY_DAILY_CAP
    for _, metadata in reversed(rows):
        cap = metadata['cap']
        used += metadata['budget']
        if cap < previous_cap or used > cap:
            raise ValueError('github-live-ledger-cap-or-replay')
        previous_cap = cap
    return rows


def _append(api: Api, day: str, metadata: dict[str, Any]) -> str:
    rows = _ledger(api, day)
    if (sum(row['budget'] for _, row in rows) + metadata['budget'] > NATIVE_DAILY_CALLS
            or any(row['run_id'] == metadata['run_id'] for _, row in rows)):
        raise ValueError('github-live-ledger-cap-or-replay')
    previous = rows[0][0] if rows else None
    entry = {'metadata': metadata, 'ledger_day': day, 'previous': previous}
    commit = api.call('POST', 'git/commits', 201,
                      {'message': _message(entry), 'tree': metadata['tree'],
                       'parents': [previous or metadata['commit']]})
    sha = _sha(commit.get('sha'))
    ref = REF_PREFIX + day
    if previous is None:
        row = api.call('POST', 'git/refs', 201, {'ref': ref, 'sha': sha})
    else:
        # A non-force update is atomic: siblings from the same old head
        # cannot both win. No retry, force update, deletion or refund.
        row = api.call('PATCH', 'git/refs/' + ref.removeprefix('refs/'), 200,
                       {'sha': sha, 'force': False})
    if _ref(row, day) != sha:
        raise ValueError('github-live-ref')
    return sha


def reserve(api: Api) -> dict[str, Any]:
    instant = now()
    day = instant.date().isoformat()
    if os.getenv('V2_GITHUB_E2E_DAY') not in (day, 'manual'):
        raise ValueError('github-live-authorization')
    raw_budget = os.getenv('V2_GITHUB_E2E_BUDGET', '') or str(DEFAULT_BUDGET)
    if not re.fullmatch('[0-9]{1,4}', raw_budget):
        raise ValueError('github-live-budget')
    end_day = (instant + COVERAGE).date().isoformat()
    days = [day] if end_day == day else [day, end_day]
    metadata = _metadata(day, days, _budget(int(raw_budget)))
    # If the second reservation fails, the first remains burned; no LIVE
    # permit is issued until every covered day is reserved and verified.
    ids = [_append(api, covered, metadata) for covered in days]
    _covered(metadata, send=True)
    return {'sha': ','.join(ids), 'metadata': metadata}


def verify(api: Api, sha: str, day: str) -> dict[str, Any]:
    day = _day(day)
    first = _sha(sha.split(',')[0])
    matches = [row for key, row in _ledger(api, day) if key == first]
    if len(matches) != 1:
        raise ValueError('github-live-remote-proof')
    metadata = matches[0]
    if metadata != _metadata(day, metadata['days'], metadata['budget']):
        raise ValueError('github-live-source-or-cap')
    for covered, key in zip(metadata['days'], _reservation_ids(sha, metadata['days']), strict=True):
        if (key, metadata) not in _ledger(api, covered):
            raise ValueError('github-live-remote-proof')
    _covered(metadata, send=True)
    return {'sha': sha, 'metadata': metadata}


def _directory() -> Path:
    _context()
    temp = Path(os.getenv('RUNNER_TEMP', ''))
    if not temp.is_absolute() or temp.resolve() != temp or not temp.is_dir():
        raise ValueError('github-live-runner-temp')
    return temp / 'v2-live-permit'


def _private(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if (not valid or path.resolve() != path or info.st_uid != os.getuid() or info.st_mode & 0o077
            or (not directory and not 0 < info.st_size <= 4096)):
        raise ValueError('github-live-private-permit')


def install_receipt(receipt: dict[str, Any]) -> None:
    directory = _directory()
    directory.mkdir(mode=0o700)
    durable(directory / 'receipt.json', _message(receipt).encode())
    (directory / 'receipt.json').chmod(0o600)


def _read() -> tuple[dict[str, Any], str]:
    directory = _directory()
    path = directory / 'receipt.json'
    try:
        _private(directory, directory=True)
        _private(path)
        raw = path.read_bytes()
    except FileNotFoundError:
        raise ValueError('github-live-permit-missing') from None
    row = json.loads(raw)
    if not isinstance(row, dict) or set(row) != {'sha', 'metadata'}:
        raise ValueError('github-live-permit')
    metadata = _validate_metadata(row['metadata'])
    _reservation_ids(row['sha'], metadata['days'])
    if any(metadata.get(k) != v for k, v in _context().items()):
        raise ValueError('github-live-permit-binding')
    _covered(metadata)
    return dict(row), hashlib.sha256(raw).hexdigest()


def begin() -> dict[str, Any]:
    receipt, digest = _read()
    metadata = receipt['metadata']
    if metadata != _metadata(metadata['day'], metadata['days'], metadata['budget']):
        raise ValueError('github-live-source-or-cap')
    path = _directory() / 'started'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        stream.write(digest)
        stream.flush()
        os.fsync(stream.fileno())
    return receipt


def require() -> dict[str, Any]:
    receipt, digest = _read()
    path = _directory() / 'started'
    try:
        _private(path)
        if path.read_text() != digest:
            raise ValueError('github-live-permit-started')
    except OSError:
        raise ValueError('github-live-permit-started') from None
    return receipt


class CampaignQuota(ProbeQuota):
    """Host-only cap on a fresh campaign HOME; no changes to packaged policy."""

    def __init__(self, directory: Path, day: str, budget: int):
        super().__init__(directory, day=lambda: day)
        self.budget = _budget(budget)

    def reserve(self, route: Route, *, native: bool = False, run_id: str | None = None,
                role: str | None = None) -> Reservation:
        if not native or route.provider != 'groq' or route.gateway != 'freellmapi':
            raise ValueError('github-live-route')
        # Every hosted writer uses this same advisory lock, across processes.
        # SQLite still performs its own original BEGIN IMMEDIATE reservation.
        # The runner's private HOME is never shared with another campaign.
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            if self.summary(route)['attempts'] >= self.budget:
                raise ValueError('gateway-local-quota-exhausted')
            slot = super().reserve(route, native=True, run_id=run_id, role=role)
            return Reservation(slot.attempt, self.budget - native_call_limit(route) + slot.remaining)


def campaign_budget() -> int:
    return _budget(require()['metadata']['budget'])


def campaign_quota(directory: Path) -> CampaignQuota:
    metadata = require()['metadata']
    day = _day(metadata['day'])
    budget = _budget(metadata['budget'])
    # Charge the full allocation on ALL covered dates. The local anchor keeps
    # the sealed seven-stage chain stable; it is not the actual call UTC date.
    return CampaignQuota(directory, day, budget)


def guarded_transport(send: Transport) -> Transport:
    def guarded(route: Route, key: str, body: dict[str, Any] | None) -> Reply:
        _covered(require()['metadata'], send=True)
        if route.gateway != 'freellmapi' or route.provider != 'groq':
            raise ValueError('github-live-route')
        return send(route, key, body)
    return guarded


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='mode', required=True)
    sub.add_parser('reserve')
    execute = sub.add_parser('execute')
    execute.add_argument('--reservation', required=True)
    execute.add_argument('--day', required=True)
    execute.add_argument('--qualification-dir', type=Path, required=True)
    execute.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    token = os.environ.pop('GITHUB_TOKEN', '')
    try:
        api = Api(token)
        if args.mode == 'reserve':
            receipt = reserve(api)
            with Path(os.environ['GITHUB_OUTPUT']).open('a') as stream:
                stream.write(f"reservation_sha={receipt['sha']}\nreservation_day={receipt['metadata']['day']}\n")
            print('github-live-day-reserved: ' + receipt['metadata']['day'])
            return 0
        receipt = verify(api, args.reservation, args.day)
        del api, token
        install_receipt(receipt)
        from scripts import v2_release_qualification as release
        from scripts.v2_qualified_runtime import Qualification

        summary = args.qualification_dir / 'summary.json'
        report = release.run(args.out, receipt['metadata']['tree'], confirmed=True,
                             qualification=Qualification(args.qualification_dir, hashlib.sha256(summary.read_bytes()).hexdigest()))
        print(json.dumps(report, sort_keys=True))
        return 0 if report['status'] == 'FINAL_PUBLIC_PILOT_PASS' else 2
    except (OSError, ValueError, RuntimeError, KeyError, RequestException, sqlite3.Error, subprocess.SubprocessError):
        print('github-live-refused (reservation, context, source, or runtime)', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

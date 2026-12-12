"""One hosted GitHub LIVE staged campaign per isolated account and UTC day.

A create-only Git ref burns the entire 100-attempt allocation, even on
cancellation, error or lost response. Only the reservation job can write.
The inference job verifies that remote object then drops its read-only token.
This is not a general cross-host quota service or autonomous issue admission.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests
from requests.exceptions import RequestException

from opencode_pipeline.v2_external_gateway import (
    NATIVE_DAILY_CALLS,
    Reply,
    Route,
    Transport,
)
from opencode_pipeline.v2_recovery import durable
from scripts import v2_install as install

BRANCH = 'refs/heads/opencode-v2-freellmapi'
SCHEMA = 'v2-github-live-reservation/1'
REF_PREFIX = 'refs/heads/opencode-v2-live-quota/groq-'
RESERVE_MARGIN = timedelta(minutes=60)
EXECUTE_MARGIN = timedelta(minutes=45)
SEND_MARGIN = timedelta(minutes=5)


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


def _window(margin: timedelta) -> str:
    instant = now()
    day = instant.date()
    midnight = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    if midnight - instant <= margin or os.getenv('V2_GITHUB_E2E_DAY') != day.isoformat():
        raise ValueError('github-live-utc-window')
    return day.isoformat()


def _metadata(day: str) -> dict[str, Any]:
    context = _context()
    identity = source()
    if identity['commit'] != context['commit'] or NATIVE_DAILY_CALLS != 100:
        raise ValueError('github-live-source-or-cap')
    return {'schema': SCHEMA, **context, 'tree': identity['tree'], 'day': day,
            'provider': 'groq', 'cap': 100, 'ref': REF_PREFIX + day}


def _message(metadata: dict[str, Any]) -> str:
    return json.dumps(metadata, sort_keys=True, separators=(',', ':'))


class Api:
    """Fixed HTTPS origin; no redirects, retries or ambient proxy credentials."""

    def __init__(self, token: str):
        if not token or len(token) > 4096 or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError('github-live-token')
        self.repo = str(_context()['repository'])
        self.token = token

    def call(self, method: str, path: str, expected: int, body: dict[str, Any] | None = None) -> dict[str, Any]:
        with requests.Session() as session:
            session.trust_env = False
            response = session.request(method, 'https://api.github.com/repos/' + self.repo + '/' + path,
                                       json=body, timeout=(10, 30), allow_redirects=False,
                                       headers={'Authorization': 'Bearer ' + self.token,
                                                'Accept': 'application/vnd.github+json',
                                                'X-GitHub-Api-Version': '2022-11-28'})
            if response.status_code != expected or len(response.content) > 1024 * 1024:
                raise ValueError('github-live-api-status')
            row = response.json()
            if not isinstance(row, dict):
                raise ValueError('github-live-api-object')
            return dict(row)


def _ref(row: dict[str, Any], metadata: dict[str, Any], sha: str) -> None:
    target = row.get('object')
    if (row.get('ref') != metadata['ref'] or not isinstance(target, dict)
            or target.get('type') != 'commit' or target.get('sha') != sha):
        raise ValueError('github-live-ref')


def reserve(api: Api) -> dict[str, Any]:
    day = _window(RESERVE_MARGIN)
    metadata = _metadata(day)
    commit = api.call('POST', 'git/commits', 201,
                      {'message': _message(metadata), 'tree': metadata['tree'], 'parents': [metadata['commit']]})
    sha = _sha(commit.get('sha'))
    if _window(RESERVE_MARGIN) != day:
        raise ValueError('github-live-utc-window')
    # Atomic create, never update/delete/force/retry. Conflicts and uncertain
    # responses block inference. A completed ref reserves the entire day.
    row = api.call('POST', 'git/refs', 201, {'ref': metadata['ref'], 'sha': sha})
    _ref(row, metadata, sha)
    return {'sha': sha, 'metadata': metadata}


def verify(api: Api, sha: str, day: str) -> dict[str, Any]:
    if day != _window(EXECUTE_MARGIN):
        raise ValueError('github-live-utc-window')
    sha = _sha(sha)
    metadata = _metadata(day)
    row = api.call('GET', 'git/ref/' + metadata['ref'].removeprefix('refs/'), 200)
    _ref(row, metadata, sha)
    commit = api.call('GET', 'git/commits/' + sha, 200)
    tree = commit.get('tree')
    parents = commit.get('parents')
    if (commit.get('sha') != sha or commit.get('message') != _message(metadata)
            or not isinstance(tree, dict) or tree.get('sha') != metadata['tree']
            or not isinstance(parents, list) or len(parents) != 1 or not isinstance(parents[0], dict)
            or parents[0].get('sha') != metadata['commit']):
        raise ValueError('github-live-remote-proof')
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
    _private(directory, directory=True)
    path = directory / 'receipt.json'
    _private(path)
    raw = path.read_bytes()
    row = json.loads(raw)
    if not isinstance(row, dict) or set(row) != {'sha', 'metadata'}:
        raise ValueError('github-live-permit')
    _sha(row['sha'])
    metadata = row['metadata']
    day = _window(SEND_MARGIN)
    context = _context()
    if (not isinstance(metadata, dict) or set(metadata) != set(context) | {'schema', 'tree', 'day', 'provider', 'cap', 'ref'}
            or any(metadata.get(k) != v for k, v in context.items()) or metadata.get('day') != day
            or metadata.get('schema') != SCHEMA or metadata.get('provider') != 'groq'
            or metadata.get('cap') != NATIVE_DAILY_CALLS or metadata.get('cap') != 100
            or metadata.get('ref') != REF_PREFIX + day):
        raise ValueError('github-live-permit-binding')
    _sha(metadata.get('tree'))
    return dict(row), hashlib.sha256(raw).hexdigest()


def begin() -> dict[str, Any]:
    receipt, digest = _read()
    if receipt['metadata'] != _metadata(_window(SEND_MARGIN)):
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


def guarded_transport(send: Transport) -> Transport:
    def guarded(route: Route, key: str, body: dict[str, Any] | None) -> Reply:
        require()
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

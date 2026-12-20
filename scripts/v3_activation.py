"""Host-local opt-in V3 candidate selector; no automatic downgrade or publication.

The trusted operator owns the checkout and the private policy directory. This
selector cannot certify production readiness or replace the underlying guards.
"""
from __future__ import annotations

import argparse
import fcntl
import hmac
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from opencode_pipeline.v2_acceptance_resume import read_private
from opencode_pipeline.v2_contract import parse_json
from scripts import v3_direct, v3_routed_issue, v3_routing, v3_runner_resume

MODES = ('disabled', 'v3-candidate', 'v2-manual')
TREE = re.compile(r'[0-9a-f]{40}\Z')
SCHEMA = 'v3-activation/1'
T = TypeVar('T')


def valid_tree(tree: Any) -> bool:
    return isinstance(tree, str) and bool(TREE.fullmatch(tree))


class Policy:
    def __init__(self, directory: Path):
        self.directory = directory.absolute()
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or self.directory.resolve() != self.directory
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError('v3-activation-directory')
        self.path = self.directory / 'policy.json'

    @contextmanager
    def locked(self, *, exclusive: bool) -> Iterator[None]:
        fd = os.open(self.directory / 'policy.lock',
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise ValueError('v3-activation-lock')
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError('v3-activation-busy') from exc
            yield
        finally:
            os.close(fd)

    def _state(self) -> dict[str, Any]:
        try:
            self.path.lstat()
        except FileNotFoundError:
            return {'schema': SCHEMA, 'mode': 'disabled', 'generation': 0, 'engine_tree': None}
        row = parse_json(read_private(self.path, 4096))
        if (not isinstance(row, dict) or set(row) != {'schema', 'mode', 'generation', 'engine_tree'}
                or row['schema'] != SCHEMA or row['mode'] not in MODES
                or type(row['generation']) is not int or not 1 <= row['generation'] <= 2**53 - 1
                or not valid_tree(row['engine_tree'])):
            raise ValueError('v3-activation-state')
        return row

    def status(self) -> dict[str, Any]:
        with self.locked(exclusive=False):
            return self._report(self._state())

    @staticmethod
    def _report(row: dict[str, Any]) -> dict[str, Any]:
        return {**row, 'scope': 'host-local-opt-in-candidate-selector',
                'automatic_fallback': False, 'automatic_retry': False,
                'free_proven': False, 'production_ready': False, 'published': False}

    @staticmethod
    def _proposal(previous: dict[str, Any], mode: str, tree: str) -> dict[str, Any]:
        if mode not in MODES or not valid_tree(tree) or previous['generation'] >= 2**53 - 1:
            raise ValueError('v3-activation-target')
        row = {'schema': SCHEMA, 'mode': mode, 'generation': previous['generation'] + 1,
               'engine_tree': tree}
        return {'previous': previous, 'next': row, 'approval_sha256': v3_routing.fingerprint(
            {'domain': 'v3-activation-change/1', 'previous': previous, 'next': row}),
            'production_ready': False}

    def preview(self, mode: str, tree: str) -> dict[str, Any]:
        with self.locked(exclusive=False):
            return self._proposal(self._state(), mode, tree)

    def change(self, mode: str, tree: str, approval: str) -> dict[str, Any]:
        with self.locked(exclusive=True):
            proposal = self._proposal(self._state(), mode, tree)
            if not v3_routing.pin(approval) or not hmac.compare_digest(approval, proposal['approval_sha256']):
                raise ValueError('v3-activation-approval')
            row = proposal['next']
            v3_runner_resume.replace_private(self.path, v3_runner_resume.canonical(row))
            return self._report(row)

    def launch(self, tree: str, run: Callable[[], T]) -> T:
        # One candidate at a time, including separate processes on this host.
        # Never attempt a different route or retry after an uncertain result.
        with self.locked(exclusive=True):
            state = self._state()
            if not valid_tree(tree) or state['mode'] != 'v3-candidate' or state['engine_tree'] != tree:
                raise ValueError('v3-activation-not-selected')
            return run()


def dispatch(purpose: str, args: list[str]) -> int:
    if purpose == 'private-issue':
        return v3_routed_issue.main(args)
    if purpose == 'public-edit':
        return v3_direct.main(['run-routed-public-candidate', *args])
    raise ValueError('v3-activation-purpose')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy-dir', type=Path, required=True)
    parser.add_argument('--strict-central-config', type=Path)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('status')
    for action in ('preview', 'select'):
        command = sub.add_parser(action)
        command.add_argument('mode', choices=MODES)
        if action == 'select':
            command.add_argument('--approve', required=True)
    run = sub.add_parser('run')
    run.add_argument('purpose', choices=('private-issue', 'public-edit'))
    run.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    try:
        store = Policy(args.policy_dir)
        if args.action == 'status':
            report = store.status()
        else:
            root = Path(__file__).resolve().parents[1]
            tree = v3_runner_resume.clean_tree(root)
            if args.action == 'preview':
                report = store.preview(args.mode, tree)
            elif args.action == 'select':
                report = store.change(args.mode, tree, args.approve)
            else:
                if args.strict_central_config is not None:
                    from scripts import v3_central_config, v3_operational_runner
                    v3_operational_runner.refuse_inference(
                        v3_central_config.parse(read_private(args.strict_central_config, v3_central_config.MAX_BYTES)),
                        args.purpose)
                arguments = args.arguments
                if arguments[:1] == ['--']:
                    arguments = arguments[1:]
                return store.launch(tree, lambda: dispatch(args.purpose, arguments))
    except Exception:
        print(json.dumps({'status': 'BLOCKED', 'production_ready': False}), file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

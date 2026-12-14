"""Staged native ECC fixture: declarative test, refactor and controlled review.

The child edits one public data file through OpenCode. No agent-written program
is executed. Review decisions are controller assertions, not LLM judgments.
Each stage uses an independently reconciled native parent/child session.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import unittest
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_failure_detail import safe_diagnostics
from opencode_pipeline.v2_output_guard import validate_archive
from opencode_pipeline.v2_recovery import durable
from scripts import v2_actions_prepare as prep
from scripts.ecc_v2_port.real_guidance import guidance
from scripts.v2_external_live import runtime_failure

STAGES = ('author', 'implement', 'refactor', 'audit', 'correct', 'reaudit')
OPERATIONS = ('zero', 'abs-double', 'abs-add', 'add')
CREDENTIALS = ('V2_GATEWAY_API_KEY', 'V2_GATEWAY_ENV_FILE', 'V2_GATEWAY_STATE_B64')


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def document(operation: str, authored: bool = True) -> str:
    if operation not in OPERATIONS:
        raise ValueError('external-cycle-operation')
    return 'implementation=' + operation + ';test=' + ('2:4' if authored else '') + '\n'


def parse(text: str) -> tuple[str, str]:
    # No quoting or escapes in the public fixture, so the native read tool's
    # JSON serialization cannot obscure the exact read witness.
    match = re.fullmatch(r'implementation=([a-z-]+);test=(2:4|)\n', text)
    if match is None or match[1] not in OPERATIONS:
        raise ValueError('external-cycle-document')
    return match[1], match[2]


def initial() -> str:
    return document('zero', False)


def contents(stage: str) -> tuple[str, str]:
    pairs = {'author': (initial(), document('zero')),
             'implement': (document('zero'), document('abs-double')),
             'refactor': (document('abs-double'), document('abs-add')),
             'audit': (document('abs-add'), document('abs-add')),
             'correct': (document('abs-add'), document('add')),
             'reaudit': (document('add'), document('add'))}
    if stage not in pairs:
        raise ValueError('external-cycle-stage')
    return pairs[stage]


def case_for(stage: str) -> str:
    contents(stage)
    return 'auditor-read' if stage in ('audit', 'reaudit') else 'developer-edit'


def evaluate(operation: str, number: int) -> int:
    if operation == 'zero':
        return 0
    if operation == 'abs-double':
        return abs(number) * 2
    if operation == 'abs-add':
        return abs(number) + abs(number)
    if operation == 'add':
        return number + number
    raise ValueError('external-cycle-operation')


def equivalent(first: str, second: str) -> bool:
    # Bounded public domain, not a proof for arbitrary software.
    return all(evaluate(first, n) == evaluate(second, n) for n in range(-10, 11))


def assertion(operation: str, number: int, expected: int) -> bool:
    try:
        unittest.TestCase().assertEqual(evaluate(operation, number), expected)
    except AssertionError:
        return False
    return True


def export_text(raw: bytes, stage: str) -> str:
    entries = validate_archive(raw)
    if len(entries) != 1 or entries[0].name != 'canary.txt' or entries[0].mode != 0o644:
        raise ValueError('external-cycle-export-shape')
    data = entries[0].data
    if data is None or data != contents(stage)[1].encode():
        raise ValueError('external-cycle-export-content')
    return data.decode('ascii')


def verify_stage(stage: str, result: dict[str, Any], current: str, frozen: str | None) -> dict[str, Any]:
    """Same native evidence checks for sequential and isolated fixtures."""
    before, after = contents(stage)
    guard = result.get('guard', {})
    session = result.get('session', {})
    command = session.get('ecc_command', {})
    transport = result.get('external_transport', {})
    if (current != before or result.get('cycle_before_sha256') != sha(current)
            or result.get('cycle_export') != after or result.get('status') != 'PASS'
            or result.get('failed_step') is not None
            or result.get('delegation_proof') != 'independent-session-and-ledger'
            or result.get('host_unchanged') is not True or guard.get('ok') is not True
            or guard.get('manifest') != {'canary.txt': sha(after)}
            or guard.get('modes') != {'canary.txt': 0o644} or guard.get('removed') != []
            or guard.get('changed') != ([] if before == after else ['canary.txt'])
            or session.get('status') != 'PASS' or session.get('consistent') is not True
            or session.get('sessions') != 2 or session.get('independent_reader') is not True
            or command.get('status') != 'PASS' or command.get('scope') != 'independent-root-user-message'
            or not isinstance(command.get('expanded_sha256'), str)
            or not re.fullmatch('[a-f0-9]{64}', command['expanded_sha256'])
            or transport.get('status') != 'PASS' or transport.get('mode') != 'FIXTURE'
            or transport.get('real_inference_calls') != 0):
        raise ValueError('external-cycle-native-evidence')
    role = 'auditor' if case_for(stage) == 'auditor-read' else 'developer'
    roles = transport.get('roles', {})
    if (set(roles) != {'orchestrator', role} or any(type(row.get('calls')) is not int
            or row['calls'] < 1 for row in roles.values())
            or transport.get('calls') != sum(row['calls'] for row in roles.values())):
        raise ValueError('external-cycle-accounting')
    # Only parse the exact, independently exported public document. Never
    # execute arbitrary data or import code written by the simulated agent.
    operation, test = parse(result['cycle_export'])
    if not test:
        raise ValueError('external-cycle-test-missing')
    test_sha = sha(test)
    if stage != 'author' and test_sha != frozen:
        raise ValueError('external-cycle-test-changed')
    number, expected = (int(value) for value in test.split(':'))
    passed = assertion(operation, number, expected)
    if passed != (stage != 'author'):
        raise ValueError('external-cycle-red-green')
    row: dict[str, Any] = {'status': 'PASS', 'input_sha256': sha(before), 'export_sha256': sha(after),
        'test': {'status': 'GREEN_OBSERVED' if passed else 'RED_OBSERVED', 'sha256': test_sha},
        'session': {'status': 'PASS', 'sessions': 2, 'independent_reader': True},
        'ecc_command': command, 'external_transport': transport}
    if stage == 'refactor':
        row['equivalent'] = equivalent(parse(before)[0], operation)
        if row['equivalent'] is not True:
            raise ValueError('external-cycle-refactor')
    if stage in ('audit', 'reaudit'):
        review_ok = assertion(operation, -2, -4)
        if review_ok != (stage == 'reaudit'):
            raise ValueError('external-cycle-review')
        row['review'] = 'ACCEPTED' if review_ok else 'CHANGES_REQUIRED'
        row['review_scope'] = 'controller-negative-input-assertion'
    if stage == 'correct' and not assertion(operation, -2, -4):
        raise ValueError('external-cycle-correction')
    return row


class Cycle:
    def __init__(self) -> None:
        self.current = initial()
        self.frozen: str | None = None
        self.rows: dict[str, dict[str, Any]] = {}

    @property
    def complete(self) -> bool:
        return tuple(self.rows) == STAGES

    def accept(self, stage: str, result: dict[str, Any]) -> dict[str, Any]:
        if self.complete or stage != STAGES[len(self.rows)]:
            raise ValueError('external-cycle-order')
        row = verify_stage(stage, result, self.current, self.frozen)
        self.current = result['cycle_export']
        self.frozen = row['test']['sha256']
        self.rows[stage] = row
        return row


def run(out: Path, *, stage_only: str | None = None) -> dict[str, Any]:
    from scripts.v2_r10_behavior import native_case

    if stage_only is not None:
        contents(stage_only)
    if out.resolve() != out or out.exists() or any(os.getenv(name) for name in CREDENTIALS):
        raise ValueError('external-cycle-output-or-credentials')
    out.mkdir(mode=0o700)
    prior_umask = os.umask(0o077)
    cycle = Cycle()
    report: dict[str, Any] = {'schema': 'v2-external-native-cycle/1', 'status': 'BLOCKED', 'stages': cycle.rows,
        'transport_mode': 'FIXTURE', 'synthetic': True, 'pilot_only': True, 'real_inference_calls': 0,
        'live_admission': False, 'production_ready': False, 'published': False,
        'native_ecc_commands_qualified': False, 'tdd_cycle_qualified': False, 'audit_independence_proven': False,
        'scope': 'scripted-child-declarative-test-controller-assertions-separate-native-sessions'}
    if stage_only is not None:
        report.update(schema='v2-external-native-stage/1', selected_stage=stage_only,
                      input_origin='canonical-fixture-not-previous-session',
                      scope='isolated-native-fixture-stage-not-cycle-qualification')
    try:
        docker = Docker()
        old, _, refs = prep.historical()
        images = prep.restore_pinned(docker, refs, old)
        scanner = out / 'gitleaks'
        prep.copy_scanner(docker, images['ecc'], scanner, old['scanner_sha256'])
        source = out / 'ecc-source.zip'
        prep.ecc_source(docker, images['ecc'], source)
        for stage in STAGES if stage_only is None else (stage_only,):
            report['failed_stage'] = stage
            name = case_for(stage)
            phase = 'tdd' if name == 'developer-edit' else 'code-review'
            if stage_only is None and cycle.current != contents(stage)[0]:
                raise ValueError('external-cycle-handoff')
            result = native_case(name, out / stage, docker, old, prep.OLD / 'seccomp.json', scanner,
                                 old['scanner_sha256'], external_fixture=True,
                                 command_recipe=guidance(source, phase), cycle_stage=stage)
            if result.get('status') != 'PASS':
                report['failed_step'] = result.get('failed_step')
                report['reason'] = result.get('reason')
                diagnostic = safe_diagnostics(result)
                if diagnostic:
                    report['failure_diagnostic'] = diagnostic
                return report
            if stage_only is None:
                cycle.accept(stage, result)
            else:
                cycle.rows[stage] = verify_stage(stage, result, contents(stage)[0], sha('2:4'))
                report['status'] = 'FIXTURE_NATIVE_ISOLATED_STAGE_PASS'
                report['failed_stage'] = None
        if stage_only is None and cycle.complete:
            report['status'] = 'FIXTURE_NATIVE_STAGED_CYCLE_PASS'
            report['failed_stage'] = None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        report['runtime_reason'] = runtime_failure(exc)
    finally:
        try:
            durable(out / 'summary.json', json.dumps(report, sort_keys=True).encode())
        finally:
            os.umask(prior_umask)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--stage', choices=STAGES, help='Diagnostic only; no sequential cycle proof')
    args = parser.parse_args()
    report = run(args.out, stage_only=args.stage)
    print(json.dumps(report, sort_keys=True))
    expected = 'FIXTURE_NATIVE_STAGED_CYCLE_PASS' if args.stage is None else 'FIXTURE_NATIVE_ISOLATED_STAGE_PASS'
    return 0 if report['status'] == expected else 2


if __name__ == '__main__':
    raise SystemExit(main())

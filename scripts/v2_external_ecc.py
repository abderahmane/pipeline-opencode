"""Pinned ECC native commands over the offline external delegation fixture.

The controller freezes a public assertion before delegation and observes RED
and GREEN on the read-only volume. This is not the full agent-authored TDD
cycle, a real audit, or authorization for an external provider.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import Docker, WorkVolume
from opencode_pipeline.v2_ecc_commands import names, roles
from opencode_pipeline.v2_failure_detail import safe_diagnostics
from opencode_pipeline.v2_recovery import durable
from scripts import v2_actions_prepare as prep
from scripts.ecc_v2_port.real_guidance import guidance
from scripts.v2_external_live import runtime_failure
from scripts.v2_r10_native_fixture import AFTER

COMMANDS = {'tdd': 'developer', 'code-review': 'auditor'}
PROMPT = 'Public synthetic ECC command qualification. Delegate only the fixed canary task.'
INSTRUCTION = ('Synthetic fixture only. The controller owns the test and all side effects. '
               'Respect all existing parent and child permissions; delegate only the admitted canary task.')
TEST = '''import unittest
from pathlib import Path
class Canary(unittest.TestCase):
    def test_canary(self):
        self.assertEqual(Path('/work/canary.txt').read_bytes(), ''' + repr((AFTER + '\n').encode()) + ''')
unittest.main(verbosity=2)
'''


def command_template(phase: str, recipe: dict[str, str]) -> str:
    if (phase not in COMMANDS or recipe.get('command') != phase or phase not in names()
            or recipe.get('agent', '') not in roles() | {''}):
        raise ValueError('external-ecc-command-identity')
    template = recipe.get('template', '')
    if ('$ARGUMENTS' not in template or '!`' in template or '{file:' in template
            or len(template.encode()) > 24000):
        raise ValueError('external-ecc-command-template')
    return template + '\n\n' + INSTRUCTION


def command_config(phase: str, recipe: dict[str, str]) -> str:
    from scripts.v2_r10_behavior import config_for

    cfg = config_for(phase)
    cfg['commands'] = {phase: {'description': 'ECC 2.2.3 ' + phase,
                              'template': command_template(phase, recipe), 'agent': 'pipeline-orchestrator'}}
    return json.dumps(cfg, sort_keys=True)


def validate_profile(cfg: dict[str, Any], phase: str, prompt: str, role: str) -> None:
    from scripts.v2_r10_behavior import config_for

    if phase not in COMMANDS or prompt != PROMPT or role != COMMANDS[phase]:
        raise ValueError('external-ecc-command-scope')
    commands = cfg.get('commands')
    if not isinstance(commands, dict) or set(commands) != {phase} or not isinstance(commands[phase], dict):
        raise ValueError('external-ecc-command-profile')
    command = commands[phase]
    template = command.get('template')
    if (set(command) != {'description', 'template', 'agent'} or command['description'] != 'ECC 2.2.3 ' + phase
            or command['agent'] != 'pipeline-orchestrator' or not isinstance(template, str)
            or not template.endswith('\n\n' + INSTRUCTION) or len(template.encode()) > 24500
            or '$ARGUMENTS' not in template or '!`' in template or '{file:' in template
            or {k: v for k, v in cfg.items() if k != 'commands'} != config_for(phase)):
        raise ValueError('external-ecc-command-profile')


def expected_text(phase: str, recipe: dict[str, str]) -> str:
    return command_template(phase, recipe).replace('$ARGUMENTS', PROMPT)


def command_witness(sessions: list[dict[str, Any]], messages: dict[str, list[dict[str, Any]]],
                    expected: str) -> dict[str, Any]:
    roots = [row for row in sessions if 'parentID' not in row]
    if len(roots) != 1 or not expected or len(expected.encode()) > 25000:
        raise ValueError('external-ecc-command-witness')
    users = [row.get('text') for row in messages[roots[0]['id']] if row.get('type') == 'user']
    # A native command can wrap its expansion; require the complete original
    # expansion plus the controller instruction, not just a marker or name.
    if len(users) != 1 or not isinstance(users[0], str) or expected not in users[0]:
        raise ValueError('external-ecc-command-witness')
    return {'status': 'PASS', 'expanded_sha256': hashlib.sha256(expected.encode()).hexdigest(),
            'scope': 'independent-root-user-message'}


def test_result(code: int, output: bytes, stage: str) -> dict[str, Any]:
    text = output.decode('utf-8', errors='strict')
    if (len(output) > 16384 or 'Ran 1 test in ' not in text
            or (stage == 'red' and not (code == 1 and 'FAIL: test_canary' in text and 'AssertionError:' in text
                                        and 'FAILED (failures=1)' in text))
            or (stage == 'green' and not (code == 0 and text.rstrip().endswith('\nOK')))
            or stage not in ('red', 'green')):
        raise ValueError('external-ecc-test-' + stage)
    return {'status': stage.upper() + '_OBSERVED', 'exit': code, 'test_sha256': hashlib.sha256(TEST.encode()).hexdigest(),
            'output_sha256': hashlib.sha256(output).hexdigest()}


def observe_test(volume: WorkVolume, stage: str) -> dict[str, Any]:
    # The identical fixed test runs inside the pinned helper image with no
    # network and a read-only work mount. It never imports agent-written code.
    code, raw = volume.run('ecc-' + stage, volume.helper, 'export', 'none', 'python3',
                           ['-I', '-c', TEST], timeout=30, limit=16384, merge_stderr=True)
    return test_result(code, raw, stage)


def checked_case(result: dict[str, Any], phase: str) -> dict[str, Any]:
    session = result.get('session', {})
    transport = result.get('external_transport', {})
    command = session.get('ecc_command', {})
    row = {'status': result.get('status'), 'command': phase, 'session': {
        key: session.get(key) for key in ('status', 'consistent', 'sessions', 'independent_reader')},
        'ecc_command': command, 'delegation_proof': result.get('delegation_proof'),
        'external_transport': transport, 'failed_step': result.get('failed_step'),
        'reason': result.get('reason')}
    if (result.get('status') != 'PASS' or result.get('delegation_proof') != 'independent-session-and-ledger'
            or session.get('status') != 'PASS' or session.get('consistent') is not True
            or session.get('sessions') != 2 or session.get('independent_reader') is not True
            or command.get('status') != 'PASS' or command.get('scope') != 'independent-root-user-message'
            or not isinstance(command.get('expanded_sha256'), str)
            or not re.fullmatch('[a-f0-9]{64}', command['expanded_sha256'])
            or transport.get('status') != 'PASS'
            or transport.get('real_inference_calls') != 0):
        diagnostic = safe_diagnostics(result)
        if diagnostic:
            row['failure_diagnostic'] = diagnostic
        return {**row, 'status': 'BLOCKED'}
    if phase == 'tdd':
        red, green = result.get('red', {}), result.get('green', {})
        row.update(red=red, green=green)
        expected = hashlib.sha256(TEST.encode()).hexdigest()
        if (red.get('status') != 'RED_OBSERVED' or red.get('exit') != 1
                or green.get('status') != 'GREEN_OBSERVED' or green.get('exit') != 0
                or red.get('test_sha256') != expected or green.get('test_sha256') != expected):
            return {**row, 'status': 'BLOCKED'}
    return row


def run(out: Path) -> dict[str, Any]:
    from scripts.v2_r10_behavior import native_case

    if out.resolve() != out or out.exists():
        raise ValueError('external-ecc-output')
    if any(os.getenv(name) for name in ('V2_GATEWAY_API_KEY', 'V2_GATEWAY_ENV_FILE', 'V2_GATEWAY_STATE_B64')):
        raise ValueError('external-ecc-refuses-credentials')
    out.mkdir(mode=0o700)
    prior_umask = os.umask(0o077)
    report: dict[str, Any] = {'schema': 'v2-external-native-ecc/1', 'status': 'BLOCKED', 'cases': {},
        'transport_mode': 'FIXTURE', 'synthetic': True, 'pilot_only': True, 'real_inference_calls': 0,
        'live_admission': False, 'production_ready': False, 'published': False,
        'native_ecc_commands_qualified': False, 'tdd_cycle_qualified': False, 'audit_independence_proven': False,
        'scope': 'two-native-commands-controller-authored-red-green'}
    try:
        docker = Docker()
        old, _, refs = prep.historical()
        images = prep.restore_pinned(docker, refs, old)
        scanner = out / 'gitleaks'
        prep.copy_scanner(docker, images['ecc'], scanner, old['scanner_sha256'])
        source = out / 'ecc-source.zip'
        prep.ecc_source(docker, images['ecc'], source)
        for case, phase in (('developer-edit', 'tdd'), ('auditor-read', 'code-review')):
            recipe = guidance(source, phase)
            result = native_case(case, out / case, docker, old, prep.OLD / 'seccomp.json', scanner,
                                 old['scanner_sha256'], external_fixture=True, command_recipe=recipe)
            row = checked_case(result, phase)
            report['cases'][case] = row
            if row['status'] != 'PASS':
                return report
        report['status'] = 'FIXTURE_NATIVE_ECC_RED_GREEN_PASS'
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
    report = run(parser.parse_args().out)
    print(json.dumps(report, sort_keys=True))
    return 0 if report['status'] == 'FIXTURE_NATIVE_ECC_RED_GREEN_PASS' else 2


if __name__ == '__main__':
    raise SystemExit(main())

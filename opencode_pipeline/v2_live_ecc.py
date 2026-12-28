"""Opt-in native commands for the fixed public LIVE staged pilot only."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .v2_external_roles import role_config
from .v2_live_cycle import stage_spec
from .v2_pilot_profile import edit_config

INSTRUCTION = ('This is a restricted public canary exercise, not a real repository. '
               'The controller owns all tests and side effects. Follow the stage arguments exactly. '
               'Existing permissions prevail: no shell, other files, delegation or publication.')


def command_for(stage: str) -> str | None:
    role = stage_spec(stage).role
    return {'developer': 'tdd', 'auditor': 'code-review', 'orchestrator': None}[role]


def base_profile(stage: str) -> str:
    role = stage_spec(stage).role
    if role == 'developer':
        return json.dumps(edit_config({'OPENCODE_RUNTIME': 'v2'}), sort_keys=True)
    return role_config(role)


def command_profile(base: str, stage: str, recipe: dict[str, str]) -> str:
    name = command_for(stage)
    if name is None or recipe.get('command') != name or json.loads(base) != json.loads(base_profile(stage)):
        raise ValueError('live-ecc-command-profile')
    cfg = json.loads(base)
    cfg['commands'] = {name: {'description': 'ECC 2.2.3 ' + name,
                             'agent': stage_spec(stage).agent,
                             'template': recipe.get('template', '') + '\n\n' + INSTRUCTION}}
    result = json.dumps(cfg, sort_keys=True)
    command_text(result, stage)
    return result


def command_text(cfg: str, stage: str) -> str:
    name = command_for(stage)
    profile = json.loads(cfg)
    commands = profile.pop('commands', None)
    if (name is None or not isinstance(commands, dict) or set(commands) != {name}
            or profile != json.loads(base_profile(stage))):
        raise ValueError('live-ecc-command-profile')
    row = commands[name]
    if (not isinstance(row, dict) or set(row) != {'description', 'agent', 'template'}
            or row['description'] != 'ECC 2.2.3 ' + name or row['agent'] != stage_spec(stage).agent):
        raise ValueError('live-ecc-command-profile')
    template = row['template']
    if (not isinstance(template, str) or '$ARGUMENTS' not in template or '!`' in template
            or '{file:' in template or not template.endswith('\n\n' + INSTRUCTION)
            or len(template.encode()) > 24500):
        raise ValueError('live-ecc-command-template')
    expanded = template.replace('$ARGUMENTS', stage_spec(stage).prompt)
    if len(expanded.encode()) > 25000:
        raise ValueError('live-ecc-command-template')
    return expanded


def stage_evidence(out: Path, stage: str, receipt: dict[str, Any]) -> dict[str, Any]:
    """Read only the sealed controller proof, not an agent-supplied summary."""
    name = command_for(stage)
    rid = receipt.get('run_id')
    if name is None or not isinstance(rid, str) or not re.fullmatch('[a-f0-9]{24}', rid):
        raise ValueError('live-ecc-stage-proof')
    path = out / stage / rid / 'evidence.json'
    if path.resolve() != path or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError('live-ecc-stage-proof')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != receipt.get('evidence_sha256'):
        raise ValueError('live-ecc-stage-proof')
    proof = json.loads(raw)
    if (not isinstance(proof, dict) or proof.get('status') != 'SYNTHETIC_NATIVE_PASS'
            or proof.get('transport_mode') != 'LIVE_SYNTHETIC' or proof.get('cycle_stage') != stage
            or proof.get('pilot_only') is not True or proof.get('production_ready') is not False
            or proof.get('live_admission') is not False):
        raise ValueError('live-ecc-stage-proof')
    session = proof.get('native_session')
    if (not isinstance(session, dict) or session.get('status') != 'PASS'
            or session.get('independent_reader') is not True or session.get('sessions') != 1):
        raise ValueError('live-ecc-stage-proof')
    witness = session.get('ecc_command')
    if (not isinstance(witness, dict) or witness.get('name') != name or witness.get('status') != 'PASS'
            or witness.get('scope') != 'independent-root-user-message'
            or not isinstance(witness.get('expanded_sha256'), str)
            or not re.fullmatch('[a-f0-9]{64}', witness['expanded_sha256'])):
        raise ValueError('live-ecc-stage-proof')
    return {'name': name, 'status': 'PASS', 'expanded_sha256': witness['expanded_sha256']}

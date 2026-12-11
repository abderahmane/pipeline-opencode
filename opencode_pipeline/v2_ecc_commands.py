"""Trusted ECC 2.2.3 command identifiers and per-session native registration.

The sealed catalogue supplies text, not legacy privileges. A command runs in the
same isolated primary session as its explicitly selected agent/model. Controller
services own side effects and actual testing; extra catalogue commands are advisory.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

MANIFEST = Path(__file__).resolve().parents[1] / 'scripts/ecc_v2_port/catalog-sha256.json'

def names() -> frozenset[str]:
    return frozenset(Path(p).stem for p in json.loads(MANIFEST.read_text()) if p.startswith('.opencode/commands/'))

def roles() -> frozenset[str]:
    return frozenset(Path(p).stem for p in json.loads(MANIFEST.read_text()) if p.startswith('.opencode/prompts/agents/'))

def register(cfg: str, recipe: dict, role: str, *, stage_instruction: str = '') -> str:
    name = recipe['command']
    if name not in names() or role not in roles() | {'pipeline-edit'}:
        raise ValueError('ecc-native-command-identity')
    if recipe.get('agent') and recipe['agent'] not in roles():
        raise ValueError('ecc-native-command-role')
    template = recipe['template']
    if '$ARGUMENTS' not in template or '!`' in template or '{file:' in template:
        raise ValueError('ecc-native-command-template')
    row = json.loads(cfg)
    if row.get('default_agent') != role or role not in row['agents']:
        raise ValueError('ecc-native-command-profile')
    row['commands'] = {name: {'description': 'ECC 2.2.3 '+name, 'template': template+'\n\n'+stage_instruction, 'agent': role}}
    return json.dumps(row, sort_keys=True)


def agent_models(raw: str) -> dict[str, str]:
    """Explicit per-ECC-agent provider/model overrides, not agent-granted policy."""
    from .v2_budget import valid_id
    from .v2_native_provider import ROUTES
    if not raw.strip():
        return {}
    if len(raw.encode()) > 8192:
        raise ValueError('ecc-agent-model-map-size')
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('ecc-agent-model-map-duplicate')
            result[key] = value
        return result
    try:
        row = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, TypeError):
        raise ValueError('ecc-agent-model-map-invalid') from None
    if not isinstance(row, dict) or not set(row) <= roles():
        raise ValueError('ecc-agent-model-map-role')
    for model in row.values():
        if not valid_id(model) or '/' not in model:
            raise ValueError('ecc-agent-model-map-model')
        provider, identifier = model.split('/', 1)
        if provider not in ROUTES or not valid_id(identifier):
            raise ValueError('ecc-agent-model-map-model')
    return row


def model_for(options: dict, recipe: dict, fallback: str) -> str:
    return cast(str, options.get('agent_models', {}).get(recipe.get('agent') or 'planner', fallback))

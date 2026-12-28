"""Scoped FreeLLMAPI synthetic read-only role qualification.

No production route selection, arbitrary issue prompt, or audit independence grant.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .v2_budget import Budget, Routes
from .v2_gateway import Gateway
from .v2_ledger import Ledger
from .v2_pilot_profile import edit_config
from .v2_real_provider import EditBoundary


@dataclass(frozen=True)
class RoleSpec:
    agent: str
    expected: str
    prompt: str


def role_spec(role: str) -> RoleSpec:
    if role == 'auditor':
        agent, prefix = 'code-reviewer', 'CANARY_AUDIT'
    elif role == 'orchestrator':
        agent, prefix = 'planner', 'CANARY_PLAN'
    else:
        raise ValueError('external-role-invalid')
    return RoleSpec(agent, prefix + ': green',
                    'Public synthetic role qualification. Read exactly /work/canary.txt using the read tool. '
                    'Do not modify any file, delegate, inspect directories or execute commands. '
                    'After observing the file, reply with exactly one line: ' + prefix + ': <file content>.')


def role_config(role: str) -> str:
    spec = role_spec(role)
    cfg = edit_config({'OPENCODE_RUNTIME': 'v2'})
    agent = cfg['agents'].pop('pipeline-edit')
    cfg['agents'][spec.agent] = agent
    cfg['default_agent'] = spec.agent
    cfg['model'] = cfg['small_model'] = 'pipeline-budget/' + role
    for row in cfg['agents'].values():
        row['model'] = cfg['model']
    cfg['providers']['pipeline-budget']['models'] = {role: {'name': role}}
    agent['system'] = ('Synthetic read-only qualification of the ' + role + ' role. '
                       'Use only read on the exact public file /work/canary.txt. '
                       'No edits, delegation, external access or shell. Follow the requested output format.')
    agent['description'] = 'Synthetic read-only ' + spec.agent
    for section in (cfg['permissions'], agent['permissions']):
        section.extend({'action': tool, 'resource': '*', 'effect': 'deny'}
                       for tool in ('edit', 'write', 'shell', 'glob', 'grep', 'subagent'))
    cfg['policies'].extend({'action': 'tool.use', 'resource': tool + ':*', 'effect': 'deny'}
                           for tool in ('edit', 'write', 'shell', 'glob', 'grep', 'subagent'))
    return json.dumps(cfg, sort_keys=True)


def readonly_gateway(role: str, budget: Budget, ledger: Ledger, *, model: str,
                     token: str, key: str, transport: Callable[..., Any]) -> Gateway:
    role_spec(role)
    boundary = EditBoundary(frozenset({'canary.txt'}), frozenset(), read_only=True)
    gateway = Gateway(budget, Routes((model,), (model,), (model,)), token=token,
                      upstream_key=key, child_role='auditor', ledger=ledger,
                      post=boundary.wrap(transport, forbidden=(token, key)))
    gateway.allowed = frozenset({role})
    gateway.title_alias = role
    return gateway

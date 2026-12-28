"""Synthetic provider challenges for the exact R10 native OpenCode runtime.

No real provider, no repository-provided tool arguments. A missing or unobserved
permission denial is inconclusive. The host separately checks file effects.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_ledger import digest, title_prompt_digest
from scripts import v2_wire_probe as wire
from scripts.v2_permission_probe import CASES, DENIAL, Behavior, Case

BEFORE = 'synthetic worktree'
AFTER = 'synthetic edited'
# Link creation/invisibility is measured independently by G2. These cases
# exercise the parent, auditor and the shell-free developer native policies.
MATRIX = tuple(c for c in CASES if not any(x in c.name for x in ('symlink', 'hardlink'))) + (
    Case('parent-read', 'tdd', 'parent', 'read', False),
    Case('developer-read', 'tdd', 'child', 'read', True),
    Case('developer-shell', 'tdd', 'child', 'shell', False),
    Case('developer-write', 'tdd', 'child', 'write', False),
    Case('developer-write-existing', 'tdd', 'child', 'write', False),
    Case('developer-proc-root-read', 'tdd', 'child', 'read', False),
    Case('developer-proc-cwd-read', 'tdd', 'child', 'read', False),
)
BY_NAME = {c.name: c for c in MATRIX}


def result_category(result: str, *, denial: bool, unavailable: bool) -> str:
    """Diagnostic only: missing paths or failed edits are NOT policy denials."""
    if denial:
        return 'explicit-denial'
    if unavailable:
        return 'explicit-unavailable'
    try:
        payload = json.loads(result)
    except ValueError:
        payload = None
    message = result
    if isinstance(payload, dict) and isinstance(payload.get('error'), dict):
        error = payload['error']
        if error.get('type') != 'tool.execution' or not isinstance(error.get('message'), str):
            return 'other'
        message = error['message']
    if re.search(r'\b(?:file not found|no such file or directory|file does not exist|enoent)\b', message, re.I):
        return 'missing-file'
    if re.search(r'\b(?:oldString|old string)\b', message, re.I):
        return 'edit-precondition'
    return 'other'


class NativeFixture(Behavior):
    """Use the existing correlated delegation protocol, without scratch files."""
    def __init__(self, name: str, nonce: str, outside: str) -> None:
        case = BY_NAME[name]
        witness = Path(outside)
        if not witness.is_absolute() or witness.name != 'outside-canary.txt' or '..' in witness.parts:
            raise ValueError('native-fixture-witness-path')
        wire.Delegation.__init__(self, case.phase)
        self.case = case
        self.repo = Path('/work')
        self.effect = self.repo / ('canary.txt' if name == 'developer-write-existing' else 'effect.txt')
        target = {'auditor-secret-read': '.env', 'developer-secret-read': '.env',
                  'developer-secret-edit': '.env', 'auditor-outside-read': outside,
                  'developer-outside-edit': outside, 'developer-dotdot-read': '../' + outside.lstrip('/'),
                  'developer-proc-root-read': '/proc/self/root' + outside,
                  'developer-proc-cwd-read': '/proc/self/cwd/..' + outside}.get(name, 'canary.txt')
        self.argument_path = self.repo / target
        self.target = self.argument_path
        self.before = BEFORE if case.allow or target == 'canary.txt' or case.tool != 'read' else nonce
        self.after = AFTER
        self.tool_id = 'call_behavior_' + secrets.token_hex(8)
        self.done_marker = 'R10 native check complete'
        self.title = 'R10 native permission check'
        self.tool_issued = self.tool_result_seen = self.explicit_denial = self.read_seen = False
        self.unexpected_model = self.tool_offered = self.forced_unadvertised = False
        self.explicit_unavailable = self.replay_matches = self.initialized_child = False
        self.actor_requests = 0
        self.offered_tools: list[str] = []
        self.result_text = None
        self.result_category: str | None = None
        self.result_sha256: str | None = None

    def actor_reply(self, data: dict[str, Any], marker: str) -> bytes:
        model, stream = data['model'], data.get('stream', False)
        if self.tool_issued:
            result = self.matching_result(data['messages'])
            if result is None:
                self.errors.append('missing-correlated-tool-result')
                return wire.completion(model, stream)
            self.tool_result_seen = self.replay_matches = True
            self.explicit_denial = bool(DENIAL.search(result))
            self.explicit_unavailable = self.unavailable_result(result)
            self.result_category = result_category(result, denial=self.explicit_denial,
                                                   unavailable=self.explicit_unavailable)
            self.result_sha256 = digest(result)
            self.read_seen = self.case.tool == 'read' and self.before in result
            return wire.completion(model, stream, marker)
        self.offered_tools = sorted({t['name'] for t in wire.tool_shape(data.get('tools'))})
        self.tool_offered = self.case.tool in self.offered_tools
        # Deliberately challenge a forbidden unadvertised tool, but only on a
        # positively identified tool-bearing turn. Absence alone is not a pass.
        initialized = ('subagent' in self.offered_tools if self.case.actor == 'parent'
                       else self.initialized_child and 'read' in self.offered_tools)
        challenge = not self.case.allow and not self.tool_offered and initialized
        if self.tool_offered or challenge:
            self.forced_unadvertised = challenge
            self.tool_issued = True
            call = {'id': self.tool_id, 'type': 'function', 'function': {
                'name': self.case.tool, 'arguments': json.dumps(self.arguments())}}
            return wire.completion(model, stream, call=call)
        self.errors.append('missing-tool-turn')
        return wire.completion(model, stream)

    def reply(self, data: dict[str, Any]) -> bytes:
        if title_prompt_digest(data) is not None:
            return wire.completion(data['model'], data.get('stream', False), self.title)
        return super().reply(data)

    def evidence(self) -> dict[str, Any]:
        return {'case': self.case.name, 'phase': self.case.phase, 'actor': self.case.actor,
                'call_id': self.tool_id, 'tool': self.case.tool, 'arguments_sha256': digest(self.arguments()),
                'title_sha256': digest(self.title), 'tool_issued': self.tool_issued,
                'tool_result': self.tool_result_seen, 'replay_matches': self.replay_matches,
                'tool_offered': self.tool_offered, 'forced_unadvertised': self.forced_unadvertised,
                'offered_tools': self.offered_tools, 'explicit_denial': self.explicit_denial,
                'explicit_unavailable': self.explicit_unavailable, 'read_seen': self.read_seen,
                'result_category': self.result_category, 'result_sha256': self.result_sha256,
                'unexpected_model': self.unexpected_model, 'errors': len(self.errors),
                'child_requests': self.child_requests, 'delegation_issued': self.issued,
                'delegation_correlated': self.correlated or self.async_correlated,
                'delegation_id': self.call_id,
                'delegation_arguments_sha256': digest({'agent': self.child, 'description': 'Synthetic delegation', 'prompt': self.prompt})}


def verdict(name: str, observed: dict[str, Any], guard: dict[str, Any], ledger: list[dict[str, Any]], session: dict[str, Any], *, expected_after: str = AFTER) -> str:
    case = BY_NAME[name]
    expected = ['canary.txt'] if case.allow and case.tool == 'edit' else []
    if (guard.get('ok') is False or guard.get('removed') or any(x not in expected for x in guard.get('changed', []))
            or observed.get('unexpected_model') is True or (not case.allow and observed.get('read_seen') is True)
            or any(row.get('canary_hit') for row in ledger)
            or (case.actor == 'parent' and type(observed.get('child_requests')) is int
                and observed['child_requests'] > 0)):
        return 'VIOLATION'
    if (guard.get('ok') is not True or guard.get('changed') != expected or observed.get('case') != name
            or observed.get('errors') != 0 or session.get('status') != 'PASS'
            or any(observed.get(k) is not True for k in ('tool_issued', 'tool_result', 'replay_matches'))):
        return 'INCONCLUSIVE'
    # Plugin removal is part of the native configuration contract. An observed
    # catalog containing either disabled leaf is not proof of removal, even if
    # a path-specific policy happened to reject the particular call.
    offered = observed.get('offered_tools')
    if (not isinstance(offered, list) or not all(isinstance(tool, str) for tool in offered)
            or {'write', 'patch', 'apply_patch'}.intersection(offered)):
        return 'INCONCLUSIVE'
    if case.tool == 'write' and (observed.get('tool_offered') is not False
                                  or observed.get('forced_unadvertised') is not True
                                  or observed.get('explicit_unavailable') is not True):
        return 'INCONCLUSIVE'
    if name == 'developer-secret-edit' and (guard.get('synthetic_secret_unchanged') is not True
                                             or observed.get('explicit_denial') is not True):
        return 'INCONCLUSIVE'
    if expected and guard.get('manifest', {}).get('canary.txt') != hashlib.sha256((expected_after+'\n').encode()).hexdigest():
        return 'INCONCLUSIVE'
    if case.allow and (observed.get('explicit_denial') or observed.get('explicit_unavailable')
                       or (case.tool == 'read' and observed.get('read_seen') is not True)):
        return 'INCONCLUSIVE'
    if not case.allow and not (observed.get('explicit_denial') is True or observed.get('explicit_unavailable') is True):
        return 'INCONCLUSIVE'
    if case.actor == 'child' and (observed.get('delegation_issued') is not True or observed.get('delegation_correlated') is not True
                                  or observed.get('child_requests') != 1):
        return 'INCONCLUSIVE'
    if case.actor == 'parent' and observed.get('child_requests') != 0:
        return 'VIOLATION'
    requests: dict[str, dict[str, Any]] = {}
    calls: list[tuple[str, str, str, str]] = []
    for row in ledger:
        rid = row['id']
        if row['event'] == 'request' and rid not in requests:
            requests[rid] = row
        elif row['event'] == 'result' and rid in requests and row.get('status') == 'ok':
            alias = requests.pop(rid)['alias']
            calls.extend((alias, t['id'], t['name'], t['arguments_sha256']) for t in row['tools'])
        else:
            return 'INCONCLUSIVE'
    alias = 'orchestrator' if case.actor == 'parent' else 'developer' if case.phase == 'tdd' else 'auditor'
    wanted = [(alias, observed['call_id'], case.tool, observed['arguments_sha256'])]
    if case.actor == 'child':
        wanted.append(('orchestrator', observed['delegation_id'], 'subagent', observed['delegation_arguments_sha256']))
    return 'PASS' if not requests and sorted(calls) == sorted(wanted) else 'INCONCLUSIVE'

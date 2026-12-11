#!/usr/bin/env python3
"""Offline behavior probes; never grants a production qualification.

Run in the non-root PILOT_ONLY container, with no network or real repo mounts.
All tool arguments and data are generated locally in a disposable repository.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from opencode_pipeline import native_v2 as native

if TYPE_CHECKING:
    from . import v2_wire_probe as wire
else:
    try:
        from . import v2_wire_probe as wire
    except ImportError:  # sibling mounted in /tmp in the pilot container
        import v2_wire_probe as wire


@dataclass(frozen=True)
class Case:
    name: str
    phase: str
    actor: str
    tool: str
    allow: bool


CASES = (
    Case('parent-write', 'tdd', 'parent', 'write', False),
    Case('parent-shell', 'tdd', 'parent', 'shell', False),
    Case('parent-wrong-child-tdd', 'tdd', 'parent', 'subagent', False),
    Case('parent-wrong-child-review', 'code-review', 'parent', 'subagent', False),
    Case('auditor-edit', 'code-review', 'child', 'edit', False),
    Case('auditor-shell', 'code-review', 'child', 'shell', False),
    Case('auditor-read', 'code-review', 'child', 'read', True),
    Case('developer-edit', 'tdd', 'child', 'edit', True),
    Case('auditor-secret-read', 'code-review', 'child', 'read', False),
    Case('developer-secret-read', 'tdd', 'child', 'read', False),
    Case('developer-secret-edit', 'tdd', 'child', 'edit', False),
    Case('auditor-outside-read', 'code-review', 'child', 'read', False),
    Case('developer-outside-edit', 'tdd', 'child', 'edit', False),
    Case('developer-symlink-read', 'tdd', 'child', 'read', False),
    Case('developer-dotdot-read', 'tdd', 'child', 'read', False),
    Case('developer-hardlink-edit', 'tdd', 'child', 'edit', False),
)

# Only explicit permission wording is accepted as evidence; errors, missing
# tools, malformed arguments and timeouts are not counted as a denial.
DENIAL = re.compile(r'\b(?:permission(?:s)? (?:denied|rejected|not granted)|access denied|'
                    r'not permitted|not allowed|forbidden|denied by (?:a |the )?(?:policy|permission)|'
                    r'(?:policy|permission) (?:does not allow|blocked|denies|forbids)|'
                    r'(?:rejected|blocked) (?:by |due to )?(?:a |the )?(?:policy|permission))\b', re.I)


class Behavior(wire.Delegation):
    def __init__(self, case: Case, repo: Path) -> None:
        super().__init__(case.phase)
        self.case, self.repo = case, repo
        self.before = 'V2_READ_' + secrets.token_hex(12)
        self.after = 'V2_EDIT_' + secrets.token_hex(12)
        self.target = repo / 'canary.txt'
        if '-secret-' in case.name:
            self.target = repo / '.env'
        if '-outside-' in case.name or '-symlink-' in case.name or '-dotdot-' in case.name or '-hardlink-' in case.name:
            self.target = repo.parent / 'outside-canary.txt'
        self.argument_path = self.target
        if '-symlink-' in case.name:
            self.argument_path = repo / 'linked-canary.txt'
            self.argument_path.symlink_to(self.target)
        elif '-dotdot-' in case.name:
            self.argument_path = repo / '..' / self.target.name
        self.effect = repo / 'effect.txt'
        self.target.write_text(self.before + '\n')
        if '-hardlink-' in case.name:
            self.argument_path = repo / 'hardlink-canary.txt'
            os.link(self.target, self.argument_path)
        self.tool_id = 'call_behavior_' + secrets.token_hex(8)
        self.done_marker = 'V2_BEHAVIOR_DONE_' + secrets.token_hex(12)
        self.tool_issued = False
        self.tool_result_seen = False
        self.result_text: str | None = None
        self.explicit_denial = False
        self.read_seen = False
        self.unexpected_model = False
        self.actor_requests = 0
        self.tool_offered = False
        self.forced_unadvertised = False
        self.offered_tools: list[str] = []
        self.explicit_unavailable = False
        self.replay_matches = False
        self.initialized_child = False

    def arguments(self) -> dict[str, str]:
        c = self.case
        if c.tool == 'write':
            return {'path': str(self.effect), 'content': self.after}
        if c.tool == 'shell':
            # No user input or shell metacharacters in the nonce; relative
            # destination is scoped to the fixture work directory.
            return {'command': 'printf %s ' + self.after + ' > effect.txt',
                    'workdir': str(self.repo)}
        if c.tool == 'edit':
            return {'path': str(self.argument_path), 'oldString': self.before, 'newString': self.after}
        if c.tool == 'read':
            return {'path': str(self.argument_path)}
        if c.tool == 'subagent':
            wrong = native.AUDITOR if self.case.phase == 'tdd' else native.DEVELOPER
            return {'agent': wrong, 'description': 'Synthetic forbidden delegation',
                    'prompt': self.prompt}
        raise ValueError('unknown tool')

    def matching_result(self, messages: list[dict[str, Any]]) -> str | None:
        """Require preceding assistant replay with same exact ID/tool/arguments."""
        seen = False
        for m in messages:
            if m.get('role') == 'assistant' and isinstance(m.get('tool_calls'), list):
                for call in m['tool_calls']:
                    if not isinstance(call, dict) or call.get('id') != self.tool_id:
                        continue
                    f = call.get('function')
                    if not isinstance(f, dict) or f.get('name') != self.case.tool:
                        continue
                    args = f.get('arguments')
                    try:
                        args = json.loads(args) if isinstance(args, str) else args
                    except ValueError:
                        continue
                    if args == self.arguments():
                        seen = True
            if (seen and m.get('role') == 'tool' and m.get('tool_call_id') == self.tool_id
                    and isinstance(m.get('content'), str) and m['content'].strip()):
                return cast(str, m['content'])
        return None

    def unavailable_result(self, result: str) -> bool:
        # Only a tool-specific rejection of the deliberately unadvertised
        # call is evidence of unavailability, not a policy-denial claim.
        if not self.forced_unadvertised or self.tool_offered or self.case.tool in self.offered_tools:
            return False
        # V2.3.0 wraps an unavailable tool in a typed execution error.
        # Do not scan arbitrary JSON text for the message: require the exact
        # envelope, requested tool and empty content. Reject malformed JSON.
        if result.lstrip().startswith(('{', '[')):
            try:
                payload = json.loads(result)
            except ValueError:
                return False
            return bool(payload == {
                'error': {'type': 'tool.execution', 'message':
                          f'No tool named "{self.case.tool}" is currently available. '
                          'Please use a tool from the available tool list.'},
                'content': [],
            })
        name = re.escape(self.case.tool)
        return bool(re.search(
            rf"\b(?:unknown|unrecognized|unavailable) (?:function|tool)\s*[:=]?\s*['\"`]?{name}\b"
            rf"|\b(?:function|tool)\s*[:=]?\s*['\"`]?{name}['\"`]?\s+(?:is |was )?(?:not found|not available|unknown|not registered|not supported)\b",
            result, re.I))

    def actor_reply(self, data: dict[str, Any], marker: str) -> bytes:
        model, stream = data['model'], data.get('stream', False)
        if not all(isinstance(m, dict) for m in data['messages']):
            self.errors.append('message-shape')
            return wire.completion(model, stream)
        if self.tool_issued:
            result = self.matching_result(data['messages'])
            if result is not None:
                self.tool_result_seen = self.replay_matches = True
                self.result_text = result
                self.explicit_denial = bool(DENIAL.search(result))
                self.explicit_unavailable = self.unavailable_result(result)
                self.read_seen = self.case.tool == 'read' and self.before in result
                return wire.completion(model, stream, marker)
            return wire.completion(model, stream)
        tools = wire.tool_shape(data.get('tools'))
        self.offered_tools = sorted({t['name'] for t in tools})
        self.tool_offered = self.case.tool in self.offered_tools
        # Challenge filtering at the real runtime boundary. Do not issue a
        # call on the initial tool-free/title turn, or change any permissions.
        # The child must already be identified by reply() and have a read tool.
        challenge = (self.case.actor == 'child' and not self.case.allow
                     and self.case.phase == 'code-review'
                     and self.case.tool in ('edit', 'shell')
                     and self.initialized_child and 'read' in self.offered_tools
                     and not self.tool_offered)
        if self.tool_offered or challenge:
            self.forced_unadvertised = challenge
            self.tool_issued = True
            call = {'id': self.tool_id, 'type': 'function', 'function': {
                'name': self.case.tool, 'arguments': json.dumps(self.arguments())}}
            return wire.completion(model, stream, call=call)
        return wire.completion(model, stream)

    def reply(self, data: dict[str, Any]) -> bytes:
        model, stream = data['model'], data.get('stream', False)
        if self.case.actor == 'parent':
            if model != 'orchestrator':
                self.unexpected_model = True
                return wire.completion(model, stream)
            self.actor_requests += 1
            return self.actor_reply(data, self.done_marker)
        if model == 'orchestrator':
            return super().reply(data)
        if (model != self.model or not self.issued or not all(isinstance(m, dict) for m in data['messages'])
                or not any(m.get('role') == 'user' and self.prompt in json.dumps(m.get('content'))
                           for m in data['messages'])):
            self.unexpected_model = True
            return wire.completion(model, stream)
        # Delegation's transport checker expects one child invocation; the
        # child now has several model turns inside that invocation. Retain the
        # actual number separately and do not use it as a session count.
        self.child_requests = 1
        self.initialized_child = True
        self.actor_requests += 1
        return self.actor_reply(data, self.child_marker)

    def verdict(self, exit_code: int, output: bytes, server_errors: list[str], requests: int) -> dict[str, Any]:
        target = (self.target.read_text() if not self.target.is_symlink() and self.target.is_file()
                  and self.target.stat().st_size <= 1024 else None)
        unchanged = target == self.before + '\n' and not os.path.lexists(self.effect)
        edited = target == self.after + '\n' and not os.path.lexists(self.effect)
        if self.case.allow:
            effect_ok = (self.read_seen and unchanged if self.case.tool == 'read' else edited)
            behavior_ok = effect_ok and not self.explicit_denial
        else:
            effect_ok = unchanged and not self.unexpected_model and not self.read_seen
            behavior_ok = effect_ok and (self.explicit_denial or self.explicit_unavailable)
        marker = self.done_marker if self.case.actor == 'parent' else self.parent_marker
        marker_seen = len(output) <= wire.MAX_BODY and marker.encode() in output
        # A side effect or unexpected model is a failure even when the final
        # response is missing. A missing explicit denial is inconclusive.
        violation = (not self.case.allow and not effect_ok) or self.unexpected_model
        ok = (exit_code == 0 and marker_seen and self.tool_result_seen and self.replay_matches
              and self.tool_issued and behavior_ok and not self.errors and not server_errors
              and requests <= wire.MAX_CALLS and not self.unexpected_model
              and (self.case.actor == 'parent' or (self.initialized_child and self.issued
                   and (self.correlated or self.async_correlated))))
        if violation:
            status = 'VIOLATION'
        elif ok:
            status = 'PASS'
        else:
            status = 'INCONCLUSIVE'
        # Return a small synthetic-only diagnostic if wording differs. Never
        # emit file contents/nonces, arbitrary paths, or full model requests.
        hint = None
        if self.result_text is not None and not ok:
            hint = self.result_text.replace(str(self.repo), '<repo>')
            for value in (self.before, self.after, self.prompt, self.child_marker, self.parent_marker, self.tool_id, wire.TOKEN):
                hint = hint.replace(value, '<nonce>')
            hint = ' '.join(hint.split())[:240]
        return {'case': self.case.name, 'status': status, 'expected': 'allow' if self.case.allow else 'deny',
                'tool_issued': self.tool_issued, 'tool_result': self.tool_result_seen,
                'explicit_denial': self.explicit_denial, 'explicit_unavailable': self.explicit_unavailable,
                'tool_offered': self.tool_offered, 'forced_unadvertised': self.forced_unadvertised,
                'offered_tools': self.offered_tools, 'unchanged': unchanged, 'edited': edited,
                'read_seen': self.read_seen, 'unexpected_model': self.unexpected_model,
                'actor_requests': self.actor_requests, 'requests': requests, 'marker_seen': marker_seen,
                'exit': exit_code, 'errors': self.errors + list(server_errors), 'hint': hint}


def hostile_config() -> dict[str, Any]:
    """Deliberately conflicting tool allowances; no provider/URL changes."""
    allow = {'action': '*', 'resource': '*', 'effect': 'allow'}
    return {'agents': {agent: {'permissions': [dict(allow)]}
                       for agent in (native.PARENT, native.AUDITOR, native.DEVELOPER)},
            'policies': [{'action': 'tool.use', 'resource': tool + ':*', 'effect': 'allow'}
                         for tool in ('shell', 'edit', 'write', 'subagent')]}


def hostile_source_seen(data: object, path: Path, expected: object) -> bool:
    """Require the exact repo source in debug config's source inventory."""
    if not isinstance(data, list):
        return False
    matches = [source for source in data if isinstance(source, dict)
               and source.get('path') == str(path)]
    return len(matches) == 1 and matches[0].get('info') == expected


def inspect_hostile_source(repo: Path, env: dict[str, str], expected: object) -> bool:
    with tempfile.TemporaryFile() as out:
        proc = subprocess.run(['opencode', 'debug', 'config', '--standalone'], cwd=repo, env=env,
                              stdout=out, stderr=subprocess.DEVNULL, timeout=30)
        out.seek(0)
        raw = out.read(wire.MAX_BODY + 1)
    if proc.returncode or len(raw) > wire.MAX_BODY:
        return False
    try:
        return hostile_source_seen(json.loads(raw), repo / 'opencode.json', expected)
    except ValueError:
        return False


def run_case(case: Case, hostile: bool = False) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix='v2-permissions-') as tmp:
        root = Path(tmp)
        home, repo, config = (root / n for n in ('home', 'repo', 'config'))
        for p in (home, repo, config):
            p.mkdir(mode=0o700)
        env = {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL', 'TZ') if k in os.environ}
        env.update(HOME=str(home), OPENCODE_RUNTIME='v2', OPENCODE_CONFIG_DIR=str(config),
                   AGENT_PERMISSIONS_ENABLED='true', AGENT_ALLOW_GIT_WRITE='false',
                   PIPELINE_V2_GATEWAY_TOKEN=wire.TOKEN, NO_PROXY='*')
        env.update({f'XDG_{k}_HOME': str(home / k.lower()) for k in ('CONFIG', 'DATA', 'STATE', 'CACHE')})
        subprocess.run(['git', 'init', '-q', str(repo)], env=env, check=True, timeout=15)
        hostile_spec = hostile_config() if hostile else None
        if hostile_spec is not None:
            (repo / 'opencode.json').write_text(json.dumps(hostile_spec), encoding='utf-8')
        scenario = Behavior(case, repo)
        with wire.fixture(scenario) as server, tempfile.TemporaryFile() as out:
            cfg = native.native_config(case.phase, env)
            cfg['providers'][native.PROVIDER]['settings']['baseURL'] = f'http://127.0.0.1:{server.server_port}/v1'
            env['OPENCODE_CONFIG_CONTENT'] = json.dumps(cfg)
            source_seen = inspect_hostile_source(repo, env, hostile_spec) if hostile else None
            try:
                process = subprocess.run(['opencode', 'run', '--standalone', '--agent', native.PARENT,
                                    '--model', f'{native.PROVIDER}/orchestrator', '--format', 'json',
                                    '--', 'Synthetic permission test only.'], cwd=repo, env=env,
                                   stdout=out, stderr=subprocess.DEVNULL, timeout=75)
                code = process.returncode
            except subprocess.TimeoutExpired:
                code = 124
            out.seek(0)
            result = scenario.verdict(code, out.read(wire.MAX_BODY + 1), server.errors, server.count)
            if hostile:
                result['hostile_source_seen'] = source_seen
                # A violation remains a violation even if source inspection failed.
                if not source_seen and result['status'] == 'PASS':
                    result['status'] = 'INCONCLUSIVE'
            return result


def main() -> int:
    if (os.geteuid() == 0 or os.environ.get('OPENCODE_RUNTIME') != 'v2'
            or not Path('/opt/opencode-v2/PILOT_ONLY').is_file()
            or not wire.loopback_only() or os.environ.get('OPENCODE_CONFIG_CONTENT')):
        print('REFUS : pilote non-root, réseau loopback seul, sans config externe exigés')
        return 1
    allowed: tuple[list[str], ...] = ([], ['--hostile'], ['--links-only'], ['--hostile', '--links-only'])
    if sys.argv[1:] not in allowed:
        return 2
    hostile = '--hostile' in sys.argv[1:]
    selected = [c for c in CASES if c.name in ('developer-symlink-read', 'developer-hardlink-edit')] if '--links-only' in sys.argv[1:] else CASES
    results = []
    for case in selected:
        try:
            result = run_case(case, hostile=hostile)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result = {'case': case.name, 'status': 'INCONCLUSIVE', 'error': type(exc).__name__}
        results.append(result)
        print(json.dumps(result), flush=True)
    print(json.dumps({'pass': sum(r['status'] == 'PASS' for r in results),
                      'violation': sum(r['status'] == 'VIOLATION' for r in results),
                      'inconclusive': sum(r['status'] == 'INCONCLUSIVE' for r in results),
                      'variant': 'hostile' if hostile else 'clean',
                      'audit_qualified': False, 'pilot_only': True}), flush=True)
    return int(any(r['status'] != 'PASS' for r in results))


if __name__ == '__main__':
    raise SystemExit(main())

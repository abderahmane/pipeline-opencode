"""Candidate bounded multi-file gateway for R13 issue qualification.

Not a production admission or an issue runner. The caller supplies the trusted
transport explicitly. Existing production entrypoints remain fail-closed.
"""
from __future__ import annotations

import copy
import hashlib
from collections.abc import Callable
from typing import Any

from opencode_pipeline.operational_limits import setting

from .native_v2 import AUDITOR, DEVELOPER
from .v2_budget import Budget, Routes
from .v2_external_gateway import PORTS, ProbeQuota, Route, Transport, bootstrap_route
from .v2_external_live import GroqPacer, native_transport
from .v2_gateway import Gateway
from .v2_ledger import Ledger, digest
from .v2_output_guard import file_modes, manifest, validate_archive
from .v2_real_provider import EditBoundary
from .v2_session_audit import reconcile

# Bound the enumeration separately from the existing wire-size limit. Larger
# inventories require a reviewed partitioning strategy, not silent truncation.
MAX_ISSUE_PATHS = setting('v2_r13_issue_gateway.max_issue_paths', 128)
MAX_PATH_ENUM_BYTES = setting('v2_r13_issue_gateway.max_path_enum_bytes', 16_384)


def narrow_paths(body: dict[str, Any], boundary: EditBoundary) -> dict[str, Any]:
    """Narrow existing tool schemas without inventing new tools or path aliases."""
    if 'tools' not in body:
        return body
    tools = copy.deepcopy(body['tools'])
    for tool in tools:
        fn = tool['function']
        name = fn['name']
        schema = fn.get('parameters')
        props = schema.get('properties') if isinstance(schema, dict) else None
        path = props.get('path') if isinstance(props, dict) else None
        if not isinstance(path, dict) or path.get('type') != 'string':
            raise ValueError('issue-gateway-tool-schema')
        allowed = boundary.editable if name == 'edit' else boundary.readable
        canonical = sorted('/work/' + p for p in allowed)
        if 'enum' in path:
            existing = path['enum']
            if (not isinstance(existing, list) or not existing
                    or any(not isinstance(p, str) for p in existing)):
                raise ValueError('issue-gateway-tool-schema')
            canonical = sorted(set(canonical).intersection(existing))
        if not canonical:
            raise ValueError('issue-gateway-tool-schema-empty')
        path['enum'] = canonical
    return {**body, 'tools': tools}


def issue_gateway_candidate(*, role: str, route: Route, quota: ProbeQuota,
                            pacer: GroqPacer, budget: Budget, ledger: Ledger,
                            token: str, key: str, readable: frozenset[str],
                            editable: frozenset[str], confirmed: bool,
                            send: Transport) -> Gateway:
    """Build one role-scoped candidate, with no implicit provider or fallback.

    Inventory provenance, secret scanning, worktree enforcement, native session
    reconciliation and production admission remain responsibilities of a future
    qualified controller. No production caller is enabled by this function.
    """
    if role not in ('orchestrator', 'developer', 'auditor') or confirmed is not True:
        raise ValueError('issue-gateway-confirmation')
    expected = 'openai/gpt-oss-120b' if role == 'auditor' else 'openai/gpt-oss-20b'
    if (not bootstrap_route(route) or not route.qualified_dispatch or route.model != expected
            or pacer.path != quota.path):
        raise ValueError('issue-gateway-route')
    if (not isinstance(readable, frozenset) or not isinstance(editable, frozenset)
            or len(readable) > MAX_ISSUE_PATHS
            or any(not isinstance(p, str) for p in readable | editable)
            or sum(len(p.encode()) + 6 for p in readable) > MAX_PATH_ENUM_BYTES):
        raise ValueError('issue-gateway-inventory')
    boundary = EditBoundary(readable, editable, read_only=role != 'developer')
    upstream = native_transport(route, quota, confirmed=True, send=send,
                                run_id=budget.run_id, role=role, pacer=pacer)

    def post(body: dict[str, Any], credential: str, timeout: float) -> Any:
        return upstream(narrow_paths(body, boundary), credential, timeout)

    model = route.request_model
    app = Gateway(budget, Routes((model,), (model,), (model,)), token=token,
                  upstream_key=key, child_role='developer' if role == 'developer' else 'auditor',
                  ledger=ledger, post=boundary.wrap(post, forbidden=(token, key)))
    app.allowed = frozenset({role})
    app.title_alias = role
    app.buffered_responses = True
    quota.start_native_run(budget.run_id, route, role)
    return app


class DelegationBoundary(EditBoundary):
    """Parent may delegate one controller-approved task, never access files."""

    max_response_calls = 1

    def __init__(self, readable: frozenset[str], child: str, prompt: str,
                 issued: Callable[[], bool]):
        super().__init__(readable, frozenset(), read_only=True)
        self.agent = DEVELOPER if child == 'developer' else AUDITOR
        self.prompt = prompt
        self.issued = issued

    def allows_tool(self, name: str) -> bool:
        return name == 'subagent' and not self.issued()

    def check_call(self, name: str, args: Any) -> None:
        if (name != 'subagent' or not isinstance(args, dict)
                or set(args) != {'agent', 'description', 'prompt'}
                or args['agent'] != self.agent or args['prompt'] != self.prompt
                or not isinstance(args['description'], str)
                or not 1 <= len(args['description']) <= 256):
            raise ValueError('issue-delegation-boundary')

    def narrow(self, body: dict[str, Any]) -> dict[str, Any]:
        tools = copy.deepcopy(body.get('tools', []))
        for tool in tools:
            schema = tool['function'].get('parameters')
            props = schema.get('properties') if isinstance(schema, dict) else None
            if not isinstance(props, dict):
                raise ValueError('issue-delegation-schema')
            for key, value in (('agent', self.agent), ('prompt', self.prompt)):
                prop = props.get(key)
                if not isinstance(prop, dict) or prop.get('type') != 'string':
                    raise ValueError('issue-delegation-schema')
                if 'enum' in prop and (not isinstance(prop['enum'], list) or value not in prop['enum']):
                    raise ValueError('issue-delegation-schema')
                prop['enum'] = [value]
        return {**body, 'tools': tools} if 'tools' in body else body


class DelegationCandidate:
    """Account one bounded parent/child phase; no admission or session proof."""

    def __init__(self, app: Gateway, budget: Budget, ledger: Ledger, quota: ProbeQuota,
                 routes: dict[str, Route], run_ids: dict[str, str], child: str,
                 boundary: EditBoundary, prompt: str):
        self.app, self.budget, self.ledger, self.quota = app, budget, ledger, quota
        self.routes, self.run_ids, self.child = routes, run_ids, child
        self.boundary, self.prompt = boundary, prompt

    def verify_export(self, *, sessions: list[dict[str, Any]], messages: dict[str, list[dict[str, Any]]],
                      active: Any, root_prompt: str, baseline: bytes, exported: bytes,
                      required_reads: frozenset[str] = frozenset(),
                      expected_child_text: str | None = None,
                      private_volume: bool = False, refactor_noop: bool = False) -> dict[str, Any]:
        """Reconcile supplied native pages and exports before sealing local accounting.

        The trusted controller must acquire the pages and archives independently;
        this check does not attest their origin, test execution or publication.
        """
        if refactor_noop and self.child != 'developer':
            raise ValueError('issue-phase-refactor-scope')
        self.budget.cancel()
        if self.budget.summary()['active']:
            raise ValueError('issue-phase-active-budget')
        rows = self.ledger.rows()
        try:
            observed = reconcile(sessions, messages, rows, active, phase=self.ledger.phase)
            if not observed['consistent'] or observed['delegation_witness'] is None:
                raise ValueError('issue-phase-session')
            edits: list[dict[str, Any]] = []
            reads: set[str] = set()
            child_text = None
            for session in sessions:
                child = 'parentID' in session
                records = messages[session['id']]
                users = [r.get('text') for r in records if r['type'] == 'user']
                if users != [self.prompt if child else root_prompt]:
                    raise ValueError('issue-phase-prompt')
                if child:
                    final = next(r for r in records if r['type'] == 'assistant')
                    child_text = ''.join(p['text'] for p in final['content'] if p['type'] == 'text')
                # Native pages are newest-first; replay edits chronologically.
                for record in reversed(records):
                    if record['type'] != 'assistant':
                        continue
                    for part in record['content']:
                        if part['type'] != 'tool':
                            continue
                        name, args = part['name'], part['state']['input']
                        if child:
                            self.boundary.check_call(name, args)
                            if name == 'edit':
                                edits.append(args)
                            elif name == 'read':
                                reads.add(args['path'][6:])
                        else:
                            DelegationBoundary(self.boundary.readable, self.child, self.prompt,
                                               lambda: True).check_call(name, args)
            if (not child_text or not required_reads <= reads
                    or (expected_child_text is not None and child_text != expected_child_text)):
                raise ValueError('issue-phase-child-verdict')
            before, after = validate_archive(baseline), validate_archive(exported)
            original, current = manifest(before), manifest(after)
            if (set(original) != self.boundary.readable or set(current) != set(original)
                    or file_modes(before) != file_modes(after)):
                raise ValueError('issue-phase-inventory')
            # WorkVolume.LOAD deliberately creates every directory with 0700;
            # compare that exact transformation only for trusted volume exports.
            expected_dirs = {e.name: 0o700 if private_volume else e.mode
                             for e in before if e.data is None}
            if expected_dirs != {e.name: e.mode for e in after if e.data is None}:
                raise ValueError('issue-phase-directory-inventory')
            # This candidate admits only exact literal replacements, not fuzzy
            # matching or agent-created files. Independently replay every edit.
            replay = {e.name: e.data for e in before if e.data is not None}
            for args in edits:
                path = args['path'][6:]
                old, new = args['oldString'].encode(), args['newString'].encode()
                count = replay[path].count(old)
                replace_all = args.get('replaceAll', False)
                if not count or (not replace_all and count != 1):
                    raise ValueError('issue-phase-edit-replay')
                replay[path] = replay[path].replace(old, new, -1 if replace_all else 1)
            changed = {path for path, sha in current.items() if original[path] != sha}
            if ({path: hashlib.sha256(data).hexdigest() for path, data in replay.items()} != current
                    or (self.child == 'developer' and not changed
                        and not (refactor_noop and not edits and child_text == 'REFACTOR: NO_CHANGE' and reads))
                    or (self.child == 'auditor' and changed)):
                raise ValueError('issue-phase-unwitnessed-export')
        except (KeyError, TypeError, ValueError, AttributeError, StopIteration) as exc:
            if isinstance(exc, ValueError) and str(exc).startswith('issue-phase-'):
                raise
            raise ValueError('issue-phase-invalid-evidence') from exc
        if self.ledger.rows() != rows:
            raise ValueError('issue-phase-ledger-changed')
        accounting = self.seal()
        return {'status': 'CANDIDATE_EVIDENCE_PASS', 'scope': 'supplied-pages-and-archives',
                'baseline_sha256': hashlib.sha256(baseline).hexdigest(),
                'export_sha256': hashlib.sha256(exported).hexdigest(), 'ledger_sha256': digest(rows),
                'session_sha256': digest({'sessions': sessions, 'messages': messages, 'active': active}),
                'changed': sorted(changed), 'child_result_sha256': digest(child_text),
                'read_paths': sorted(reads), 'accounting': accounting, 'production_ready': False,
                'native_delegation_qualified': False, 'audit_independence_proven': False,
                'free_proven': False}

    def seal(self) -> dict[str, Any]:
        self.budget.cancel()
        budget = self.budget.summary()
        rows = self.ledger.rows()
        requests = {r['id']: r for r in rows if r['event'] == 'request'}
        results = {r['id']: r for r in rows if r['event'] == 'result'}
        if (not requests or len(rows) != 2 * len(requests) or requests.keys() != results.keys()
                or budget['calls'] != len(requests) or budget['active'] or budget['expired']
                or any(r.get('status') != 'ok' or r.get('http_status') != 200 for r in results.values())):
            raise ValueError('issue-delegation-accounting')
        counts = {role: 0 for role in self.routes}
        delegated = 0
        child_tools = 0
        for rid, request in requests.items():
            role = request.get('alias')
            if role not in counts or request.get('upstream_model') != role or request.get('canary_hit'):
                raise ValueError('issue-delegation-accounting')
            counts[role] += 1
            for tool in results[rid]['tools']:
                if role == 'orchestrator' and tool['name'] == 'subagent':
                    delegated += 1
                elif role == self.child and tool['name'] in (('read', 'edit') if self.child == 'developer' else ('read',)):
                    child_tools += 1
                else:
                    raise ValueError('issue-delegation-accounting')
        if (delegated != 1 or not child_tools or counts['orchestrator'] < 2
                or not counts[self.child] or any(budget['by_role'][r] != n or budget['ok_by_role'][r] != n
                                                for r, n in counts.items())):
            raise ValueError('issue-delegation-accounting')
        proofs = {role: self.quota.seal_native_run(self.run_ids[role], route, role, counts[role])
                  for role, route in self.routes.items()}
        return {'status': 'CANDIDATE_ACCOUNTING_PASS', 'calls': len(requests), 'roles': proofs,
                'production_ready': False, 'native_delegation_qualified': False,
                'audit_independence_proven': False, 'free_proven': False}


def delegation_gateway_candidate(*, child: str, prompt: str, quota: ProbeQuota, pacer: GroqPacer,
                                 budget: Budget, ledger: Ledger, token: str, key: str,
                                 readable: frozenset[str], editable: frozenset[str], confirmed: bool,
                                 send: Transport) -> DelegationCandidate:
    """Route distinct native aliases even when both use the same Groq model.

    Only a future confined controller may supply public/authorized inputs and
    reconcile the independent native session. Shared token is not role auth.
    """
    if (confirmed is not True or child not in ('developer', 'auditor')
            or not isinstance(prompt, str) or not 1 <= len(prompt.encode()) <= 16000
            or pacer.path != quota.path or budget.limits.concurrent != 1
            or ledger.run != budget.run_id or ledger.phase != ('tdd' if child == 'developer' else 'code-review')
            or budget.summary()['calls'] or ledger.rows()):
        raise ValueError('issue-delegation-confirmation')
    if (not isinstance(readable, frozenset) or not isinstance(editable, frozenset)
            or len(readable) > MAX_ISSUE_PATHS or any(not isinstance(p, str) for p in readable | editable)
            or sum(len(p.encode()) + 6 for p in readable) > MAX_PATH_ENUM_BYTES):
        raise ValueError('issue-gateway-inventory')
    child_boundary = EditBoundary(readable, editable, read_only=child == 'auditor')

    def issued() -> bool:
        return any(r['event'] == 'result' and r.get('status') == 'ok'
                   and any(t['name'] == 'subagent' for t in r.get('tools', [])) for r in ledger.rows())

    parent = DelegationBoundary(readable, child, prompt, issued)
    routes = {}
    for role in ('orchestrator', child):
        model = 'openai/gpt-oss-120b' if role == 'auditor' else 'openai/gpt-oss-20b'
        routes[role] = Route('freellmapi', 'groq', model, model, PORTS['freellmapi'], True)
    run_ids = {role: hashlib.sha256(f'{budget.run_id}:{role}'.encode()).hexdigest()[:24] for role in routes}
    posts = {role: native_transport(route, quota, confirmed=True, send=send, run_id=run_ids[role],
                                    role=role, pacer=pacer) for role, route in routes.items()}

    def parent_post(body: dict[str, Any], credential: str, timeout: float) -> Any:
        return posts['orchestrator'](parent.narrow({**body, 'model': routes['orchestrator'].request_model}),
                                     credential, timeout)

    def child_post(body: dict[str, Any], credential: str, timeout: float) -> Any:
        if not issued():
            raise ValueError('issue-delegation-not-issued')
        return posts[child](narrow_paths({**body, 'model': routes[child].request_model}, child_boundary),
                            credential, timeout)

    guarded = {'orchestrator': parent.wrap(parent_post, forbidden=(token, key)),
               child: child_boundary.wrap(child_post, forbidden=(token, key))}

    def post(body: dict[str, Any], credential: str, timeout: float) -> Any:
        role = body.get('model')
        if role not in guarded:
            raise ValueError('issue-delegation-route')
        return guarded[role](body, credential, timeout)

    app = Gateway(budget, Routes(('orchestrator',), ('developer',), ('auditor',)),
                  token=token, upstream_key=key, child_role=child, ledger=ledger, post=post)
    app.buffered_responses = True
    for role, route in routes.items():
        quota.start_native_run(run_ids[role], route, role)
    return DelegationCandidate(app, budget, ledger, quota, routes, run_ids, child, child_boundary, prompt)

"""Candidate bounded multi-file gateway for R13 issue qualification.

Not a production admission or an issue runner. The caller supplies the trusted
transport explicitly. Existing production entrypoints remain fail-closed.
"""
from __future__ import annotations

import copy
from typing import Any

from .v2_budget import Budget, Routes
from .v2_external_gateway import ProbeQuota, Route, Transport, bootstrap_route
from .v2_external_live import GroqPacer, native_transport
from .v2_gateway import Gateway
from .v2_ledger import Ledger
from .v2_real_provider import EditBoundary

# Bound the enumeration separately from the existing wire-size limit. Larger
# inventories require a reviewed partitioning strategy, not silent truncation.
MAX_ISSUE_PATHS = 128
MAX_PATH_ENUM_BYTES = 16_384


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

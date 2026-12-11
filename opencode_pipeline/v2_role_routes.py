"""Operator-owned per-role routing for the isolated FreeLLMAPI pilot.

The map cannot admit another gateway, provider, secret, or production issue.
Legacy DIRECT/OmniRoute paths are intentionally outside this selector.
"""
from __future__ import annotations

from .v2_budget import ROLES
from .v2_contract import parse_json
from .v2_external_gateway import Route, bootstrap_route


def select_role_route(raw: str, role: str, base: Route, *, bootstrap: bool) -> Route:
    if role not in ROLES:
        raise ValueError('role-route-role')
    if not raw:
        return base
    if not bootstrap or not bootstrap_route(base) or base.qualified_dispatch:
        raise ValueError('role-route-bootstrap-required')
    encoded = raw.encode()
    if len(encoded) > 4096:
        raise ValueError('role-route-size')
    data = parse_json(encoded)
    if not isinstance(data, dict) or set(data) != set(ROLES):
        raise ValueError('role-route-schema')
    routes: dict[str, Route] = {}
    for name in ROLES:
        row = data[name]
        if (not isinstance(row, dict) or set(row) != {'gateway', 'provider', 'model'}
                or row['gateway'] != 'freellmapi' or row['provider'] != 'groq'
                or not isinstance(row['model'], str)):
            raise ValueError('role-route-unreviewed')
        model = row['model']
        route = Route('freellmapi', 'groq', model, model, base.port)
        if not bootstrap_route(route):
            raise ValueError('role-route-unreviewed')
        routes[name] = route
    return routes[role]

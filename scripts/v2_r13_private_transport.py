"""Private-host dual-model FreeLLMAPI transport. Not production admission.

Use only an exclusively operated, digest-pinned instance. The readback is a
local gateway assertion, not attestation of Groq billing or upstream attempts.
No retries, credential logging, remote URL or implicit configuration changes.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import threading
from typing import Any

from opencode_pipeline.operational_limits import setting
from opencode_pipeline.v2_external_gateway import (
    BOOTSTRAP_MODELS,
    NATIVE_RESERVATION,
    Reply,
    Route,
    bootstrap_route,
    request,
)
from opencode_pipeline.v2_external_live import GROQ_NATIVE_OUTPUT, MAX_INPUT_BYTES
from scripts import v2_freellmapi_bootstrap as boot

MODELS = tuple(sorted(BOOTSTRAP_MODELS))
CALL_CAP = setting('v2_r13_private_transport.call_cap', 50)
TOKEN_CAP = CALL_CAP * NATIVE_RESERVATION


def caps() -> dict[str, Any]:
    return {'modelScope': list(MODELS), 'monthlyRequestCap': CALL_CAP,
            'monthlyTokenCap': TOKEN_CAP}


def require_private(admin: boot.Admin, *, exclusive: bool, confirm_free_only: bool) -> None:
    if (os.getenv('GITHUB_ACTIONS') == 'true' or exclusive is not True
            or confirm_free_only is not True or admin.port != 3001 or not admin.token):
        raise ValueError('private-transport-authorization')


def sole_key(entries: list[dict[str, Any]]) -> int:
    real = [row for row in entries if not row['keyless']]
    if len(real) != 1 or real[0]['platform'] != 'groq' or real[0]['enabled'] is not True:
        raise ValueError('private-transport-provider')
    if any(row['enabled'] for row in entries if row['keyless']):
        raise ValueError('private-transport-keyless')
    return int(real[0]['id'])


def readback(admin: boot.Admin) -> tuple[int, str]:
    """Validate both model rows, one eligible key, exact caps and no overrides."""
    entries = boot.rows(admin)
    chosen = sole_key(entries)
    active = [row for row in entries if row['enabled']]
    if (len(active) != 1 or active[0]['id'] != chosen or active[0]['platform'] != 'groq'
            or active[0]['keyless'] or any(active[0].get(k) != v for k, v in caps().items())
            or any(type(active[0].get(k)) is not int for k in ('monthlyRequestCap', 'monthlyTokenCap'))):
        raise ValueError('private-transport-caps')
    guards = admin.call('GET', '/api/settings/guardrails')
    if (not isinstance(guards, dict) or set(guards) != set(boot.GUARDRAILS)
            or any(type(guards[k]) is not int or guards[k] != v for k, v in boot.GUARDRAILS.items())):
        raise ValueError('private-transport-guardrails')
    unify = admin.call('GET', '/api/settings/unify')
    if (not isinstance(unify, dict) or unify.get('enabled') is not True
            or unify.get('overrides') != boot.EMPTY_OVERRIDES):
        raise ValueError('private-transport-overrides')
    models = admin.call('GET', '/api/models')
    if not isinstance(models, list) or any(not isinstance(row, dict) for row in models):
        raise ValueError('private-transport-models')
    for model in MODELS:
        target = [row for row in models if row.get('platform') == 'groq' and row.get('modelId') == model]
        if (len(target) != 1 or target[0].get('enabled') is not True
                or target[0].get('supportsTools') is not True or target[0].get('hasProvider') is not True
                or type(target[0].get('keyCount')) is not int or target[0]['keyCount'] != 1
                or target[0].get('keyId') not in (None, chosen)):
            raise ValueError('private-transport-models')
    data = admin.call('GET', '/api/settings/api-key')
    key = data.get('apiKey') if isinstance(data, dict) else None
    if not isinstance(key, str) or not re.fullmatch(r'freellmapi-[A-Za-z0-9_-]{16,256}', key):
        raise ValueError('private-transport-key')
    return chosen, key


def configure(admin: boot.Admin, *, exclusive: bool, confirm_free_only: bool,
              authorize_configuration: bool) -> None:
    """Explicit one-time configuration of a dedicated gateway, never on inference."""
    require_private(admin, exclusive=exclusive, confirm_free_only=confirm_free_only)
    if authorize_configuration is not True:
        raise ValueError('private-transport-configuration-authorization')
    entries = boot.rows(admin)
    real = [row for row in entries if not row['keyless']]
    if len(real) != 1 or real[0]['platform'] != 'groq' or not real[0]['enabled']:
        raise ValueError('private-transport-provider')
    chosen = real[0]['id']
    for row in entries:
        if row['keyless'] and row['enabled']:
            admin.call('PATCH', '/api/keys/' + str(row['id']), {'enabled': False})
    admin.call('PATCH', '/api/keys/' + str(chosen), caps())
    admin.call('PUT', '/api/settings/guardrails', boot.GUARDRAILS)
    readback(admin)


class PrivateTransport:
    """Bound to one administrative key and the reviewed two-model policy.

    Exclusive instance ownership is an operator prerequisite. The mutex only
    prevents races within this transport, not external administrator changes.
    The existing native gateway validates response identity and usage, paces
    requests and accounts for every reserved inference attempt.
    """

    def __init__(self, admin: boot.Admin, *, exclusive: bool, confirm_free_only: bool):
        require_private(admin, exclusive=exclusive, confirm_free_only=confirm_free_only)
        self._admin = admin
        self._id, self._key = readback(admin)
        self._lock = threading.Lock()
        self._failed = False

    @property
    def key(self) -> str:
        return self._key

    def __call__(self, route: Route, key: str, body: dict[str, Any] | None) -> Reply:
        if (not bootstrap_route(route) or not route.qualified_dispatch or not isinstance(key, str)
                or not hmac.compare_digest(key, self._key)):
            raise ValueError('private-transport-route-or-key')
        if body is not None and (not isinstance(body, dict) or body.get('model') != route.wire_model
                or body.get('stream') is not False or body.get('max_tokens') != GROQ_NATIVE_OUTPUT
                or len(json.dumps(body).encode()) > MAX_INPUT_BYTES):
            raise ValueError('private-transport-body')
        with self._lock:
            if self._failed:
                raise ValueError('private-transport-blocked')
            try:
                require_private(self._admin, exclusive=True, confirm_free_only=True)
                chosen, current = readback(self._admin)
                if chosen != self._id or not hmac.compare_digest(current, self._key):
                    raise ValueError('private-transport-identity-changed')
                reply = request(route, key, body)
                if reply.status != 200:
                    self._failed = True
                return reply
            except BaseException:
                self._failed = True
                raise

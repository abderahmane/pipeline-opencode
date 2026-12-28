"""Ephemeral, single-provider bootstrap for the reviewed FreeLLMAPI revision."""
from __future__ import annotations

import http.client
import json
import re
import secrets
import time
from typing import Any

from opencode_pipeline.v2_external_gateway import (
    BOOTSTRAP_MODELS,
    Route,
    bootstrap_route,
)

IMAGE = ('ghcr.io/tashfeenahmed/freellmapi@sha256:'
         '46faeda9902a9d6bcbf31d5a45d89b4f4b396e3a9657e135d5b5a69be1cd2b27')
MODEL = 'openai/gpt-oss-20b'
EMAIL = 'pilot@example.invalid'
GUARDRAILS = {'requestMaxTokensBudget': 32768, 'maxConsecutiveUpstreamFails': 1}
CAPS = {'modelScope': [MODEL], 'monthlyRequestCap': 6, 'monthlyTokenCap': 196608}
EMPTY_OVERRIDES: dict[str, list[Any]] = {'merges': [], 'splits': []}


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('bootstrap-duplicate-json-key')
        result[key] = value
    return result


def prepare(raw: str, route: Route, image: str) -> tuple[str, str]:
    if image != IMAGE or not bootstrap_route(route) or route.qualified_dispatch:
        raise ValueError('bootstrap-unreviewed-route-or-image')
    if len(raw.encode()) > 48000 or '\x00' in raw:
        raise ValueError('bootstrap-config-size')
    values: dict[str, str] = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        name, sep, value = line.partition('=')
        if not sep or name in values or name not in {'ENCRYPTION_KEY', 'FREEAPI_CONFIG_JSON', 'FREELLMAPI_UPDATE_CHECK'}:
            raise ValueError('bootstrap-config-key')
        values[name] = value
    if not re.fullmatch(r'[a-fA-F0-9]{64}', values.get('ENCRYPTION_KEY', '')) or values.get('FREELLMAPI_UPDATE_CHECK', 'off') != 'off':
        raise ValueError('bootstrap-config-encryption-or-update')
    spec = json.loads(values.get('FREEAPI_CONFIG_JSON', ''), object_pairs_hook=unique)
    if not isinstance(spec, dict) or set(spec) != {'keys'}:
        raise ValueError('bootstrap-config-schema')
    keys = spec['keys']
    if not isinstance(keys, list) or len(keys) != 1 or not isinstance(keys[0], dict):
        raise ValueError('bootstrap-single-key-required')
    row = keys[0]
    if (set(row) != {'platform', 'key', 'label'} or row['platform'] != 'groq'
            or not isinstance(row['key'], str) or not re.fullmatch(r'gsk_[A-Za-z0-9_-]{16,256}', row['key'])
            or not isinstance(row['label'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', row['label'])):
        raise ValueError('bootstrap-groq-key-required')
    password = secrets.token_hex(32)
    spec['admin'] = {'email': EMAIL, 'password': password}
    spec['routing'] = {'strategy': 'priority'}
    values['FREEAPI_CONFIG_JSON'] = json.dumps(spec, separators=(',', ':'))
    values.update(FREELLMAPI_UPDATE_CHECK='off', CATALOG_SYNC_DISABLED='1', MODEL_PROBE_ENABLED='0',
                  COOLDOWN_PROBE_DISABLED='1', BUILTIN_MODEL_DISCOVERY='manual',
                  HEALTH_CHECK_INTERVAL_MS='3600000', REQUEST_MAX_TOKENS_BUDGET='32768',
                  MAX_CONSECUTIVE_UPSTREAM_FAILS='1')
    return '\n'.join(f'{key}={value}' for key, value in values.items()), password


class Admin:
    """Only loopback requests; no redirects, proxy, or response logging."""
    def __init__(self, port: int):
        if port != 3001:
            raise ValueError('bootstrap-port')
        self.port = port
        self.token = ''

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        if not path.startswith('/api/') or not re.fullmatch(r'/api/[A-Za-z0-9_/-]+', path):
            raise ValueError('bootstrap-admin-path')
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            connection.request(method, path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError('bootstrap-admin-http')
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise ValueError('bootstrap-admin-size')
            return json.loads(raw, object_pairs_hook=unique)
        except http.client.HTTPException:
            raise ValueError('bootstrap-admin-transport') from None
        finally:
            connection.close()

    def login(self, password: str) -> None:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                ping = self.call('GET', '/api/ping')
                if isinstance(ping, dict) and ping.get('status') == 'ok':
                    break
            except (OSError, ValueError):
                pass
            time.sleep(2)
        else:
            raise ValueError('bootstrap-not-ready')
        result = self.call('POST', '/api/auth/login', {'email': EMAIL, 'password': password})
        token = result.get('token') if isinstance(result, dict) else None
        if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_.=-]{16,4096}', token):
            raise ValueError('bootstrap-admin-token')
        self.token = token


def rows(admin: Admin) -> list[dict[str, Any]]:
    data = admin.call('GET', '/api/keys')
    if not isinstance(data, list) or len(data) > 256:
        raise ValueError('bootstrap-key-list')
    seen: set[int] = set()
    for row in data:
        if (not isinstance(row, dict) or type(row.get('id')) is not int
                or not 1 <= row['id'] <= 2**53 - 1 or row['id'] in seen
                or not isinstance(row.get('platform'), str) or type(row.get('enabled')) is not bool
                or type(row.get('keyless')) is not bool):
            raise ValueError('bootstrap-key-schema')
        seen.add(row['id'])
    return data


def configure(admin: Admin, model: str = MODEL) -> str:
    if model not in BOOTSTRAP_MODELS:
        raise ValueError('bootstrap-unreviewed-route-or-image')
    caps = {**CAPS, 'modelScope': [model]}
    initial = rows(admin)
    real = [row for row in initial if not row['keyless']]
    if len(real) != 1 or real[0]['platform'] != 'groq' or not real[0]['enabled']:
        raise ValueError('bootstrap-unexpected-provider')
    chosen = real[0]['id']
    for row in initial:
        if row['keyless'] and row['enabled']:
            admin.call('PATCH', '/api/keys/' + str(row['id']), {'enabled': False})
    admin.call('PATCH', '/api/keys/' + str(chosen), caps)
    admin.call('PUT', '/api/settings/guardrails', GUARDRAILS)
    active = [row for row in rows(admin) if row['enabled']]
    if (len(active) != 1 or active[0]['id'] != chosen or active[0]['platform'] != 'groq'
            or active[0]['keyless'] or any(active[0].get(k) != v for k, v in caps.items())):
        raise ValueError('bootstrap-route-readback')
    guards = admin.call('GET', '/api/settings/guardrails')
    unify = admin.call('GET', '/api/settings/unify')
    if (not isinstance(guards, dict) or set(guards) != set(GUARDRAILS)
            or any(type(guards[k]) is not int or guards[k] != v for k, v in GUARDRAILS.items())):
        raise ValueError('bootstrap-guardrails-readback')
    # Pinned upstream 3251ddd: isUnifyEnabled() always returns true, even
    # after PUT enabled=false. The provider-qualified request ID bypasses
    # group expansion; a single scoped key and empty overrides are mandatory.
    if (not isinstance(unify, dict) or unify.get('enabled') is not True
            or unify.get('overrides') != EMPTY_OVERRIDES):
        raise ValueError('bootstrap-unify-readback')
    models = admin.call('GET', '/api/models')
    if not isinstance(models, list) or any(not isinstance(row, dict) for row in models):
        raise ValueError('bootstrap-model-readback')
    target = [row for row in models if row.get('platform') == 'groq' and row.get('modelId') == model]
    if (len(target) != 1 or target[0].get('enabled') is not True
            or target[0].get('supportsTools') is not True or target[0].get('hasProvider') is not True
            or type(target[0].get('keyCount')) is not int or target[0]['keyCount'] != 1
            or target[0].get('keyId') not in (None, chosen)):
        raise ValueError('bootstrap-model-readback')
    data = admin.call('GET', '/api/settings/api-key')
    key = data.get('apiKey') if isinstance(data, dict) else None
    if not isinstance(key, str) or not re.fullmatch(r'freellmapi-[A-Za-z0-9_-]{16,256}', key):
        raise ValueError('bootstrap-unified-key')
    return key

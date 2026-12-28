"""Explicit operator-selected HTTPS upstream for the real V2 pilot.

The agent still sees only pipeline-budget. No credentials or external URL are
read from the target repository. No provider discovery or fallback is implicit.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from .v2_budget import valid_id
from .v2_confinement import DIGEST
from .v2_contract import parse_json
from .v2_external_gateway import GATEWAYS
from .v2_failure_detail import CatalogHTTPError

PROXY_NAME = 'v2-provider-proxy'
PROXY_IP = '10.214.0.10'
GATEWAY_IP = '10.214.0.60'
PROXY_URL = 'http://' + PROXY_IP + ':3128'


def validate_config(row: Any) -> dict[str, str]:
    if (not isinstance(row, dict) or set(row) != {'provider', 'base_url', 'proxy_image'}
            or not all(isinstance(v, str) for v in row.values())
            or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', row['provider'])
            or not DIGEST.fullmatch(row['proxy_image'])):
        raise ValueError('direct-provider-config')
    if row['provider'].casefold() in GATEWAYS:
        raise ValueError('external-gateway-not-qualified')
    url = row['base_url']
    u = urlsplit(url)
    # Only canonical, operator-approved HTTPS DNS endpoints, no credentials,
    # redirect, IP literals, nonstandard port, query or fragment.
    if (u.scheme != 'https' or u.netloc != u.hostname or not u.hostname
            or not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}', u.hostname)
            or u.hostname.endswith(('.local', '.localhost', '.internal', '.test', '.invalid'))
            or u.query or u.fragment or not re.fullmatch(r'(?:/[A-Za-z0-9_-]+)+', u.path)
            or url != 'https://' + u.hostname + u.path):
        raise ValueError('direct-provider-url')
    return dict(row)


def load_config(path: Path, source: Path, out: Path) -> dict[str, str]:
    if (path.resolve() != path or any(path == p or p in path.parents for p in (source, out))):
        raise ValueError('direct-provider-config-location')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('direct-provider-config-permissions')
        raw = f.read(8193)
    if len(raw) > 8192:
        raise ValueError('direct-provider-config-size')
    return validate_config(parse_json(raw))


def upstream_model(config: dict[str, str], model: str) -> str:
    prefix, sep, identifier = model.partition('/')
    if not sep or prefix != config['provider'] or not valid_id(identifier):
        raise ValueError('direct-provider-model-mismatch')
    return identifier


def require_free(catalog: Any, model: str) -> None:
    """Require unambiguous explicit zero pricing; unknown is not free."""
    if not isinstance(catalog, dict) or not isinstance(catalog.get('data'), list):
        raise ValueError('direct-provider-price-unverified')
    matches = [r for r in catalog['data'] if isinstance(r, dict) and r.get('id') == model]
    cost = matches[0].get('cost') if len(matches) == 1 else None
    if not isinstance(cost, dict) or set(cost) != {'input', 'output', 'cache_read', 'cache_write'}:
        raise ValueError('direct-provider-price-unverified')
    try:
        if any(type(v) not in (int, float, str, Decimal) or Decimal(str(v)) != 0 for v in cost.values()):
            raise ValueError('direct-provider-price-unverified')
    except (InvalidOperation, TypeError) as exc:
        raise ValueError('direct-provider-price-unverified') from exc


def transport(config: dict[str, str], model: str) -> Callable[[dict, str, float], tuple[requests.Response, Callable[[], None]]]:
    """No anonymous request, no redirect, no ambient proxy, no paid fallback."""
    base = validate_config(config)['base_url']
    def post(body: dict, key: str, timeout: float) -> tuple[requests.Response, Callable[[], None]]:
        if body.get('model') != model or not key or timeout <= 0:
            raise ValueError('direct-provider-request')
        session = requests.Session()
        session.trust_env = False
        session.proxies = {'http': PROXY_URL, 'https': PROXY_URL}
        headers = {'Authorization': 'Bearer ' + key, 'Accept-Encoding': 'identity'}
        deadline = time.monotonic() + timeout
        bounds = (min(5, timeout), min(10, timeout))
        try:
            # Bounded authenticated metadata request before each inference.
            # Missing price metadata is a refusal, not permission to pay.
            with session.get(base + '/models', headers=headers, stream=True,
                             allow_redirects=False, timeout=bounds) as r:
                if r.status_code != 200:
                    raise CatalogHTTPError(r.status_code)
                raw = bytearray()
                for chunk in r.iter_content(8192):
                    raw.extend(chunk)
                    if time.monotonic() >= deadline:
                        raise TimeoutError('direct-provider-catalog-deadline')
                    if len(raw) > 2_000_000:
                        raise ValueError('direct-provider-catalog-size')
                # Preserve tiny nonzero values rather than rounding to zero.
                def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                    result = {}
                    for k, v in pairs:
                        if k in result:
                            raise ValueError('direct-provider-catalog-duplicate-key')
                        result[k] = v
                    return result
                def reject_constant(_: str) -> None:
                    raise ValueError('direct-provider-catalog-nonfinite')
                catalog = json.loads(raw, parse_float=Decimal, object_pairs_hook=unique,
                                     parse_constant=reject_constant)
                require_free(catalog, model)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('direct-provider-deadline')
            bounds = (min(5, remaining), min(10, remaining))
            response = session.post(base + '/chat/completions', json=body, headers=headers,
                                    stream=True, allow_redirects=False, timeout=bounds)
        except BaseException:
            session.close()
            raise
        return response, session.close
    return post

"""Real edit-only gateway entrypoint, with credentials loaded via Docker stdin."""
from __future__ import annotations

import ipaddress
import json
import time
from pathlib import Path
from wsgiref.simple_server import make_server

from opencode_pipeline.v2_budget import Budget, Limits
from opencode_pipeline.v2_ledger import Ledger
from opencode_pipeline.v2_real_provider import build_gateway
from opencode_pipeline.v2_direct_provider import transport
from scripts.v2_r10_gateway import Quiet

ROOT = Path('/tmp/r10-gateway')


def configure(row: dict):
    if set(row) - {'direct'} != {'bind', 'token', 'key', 'run', 'model', 'readable', 'editable', 'calls', 'seconds'}:
        raise ValueError('real-gateway-config')
    address = ipaddress.IPv4Address(row['bind'])
    if not address.is_private or address.is_loopback or address.is_unspecified or address.is_link_local:
        raise ValueError('real-gateway-bind')
    if (type(row['calls']) is not int or not 1 <= row['calls'] <= 24
            or type(row['seconds']) is not int or not 1 <= row['seconds'] <= 240
            or not isinstance(row['key'], str) or not 1 <= len(row['key']) <= 4096
            or any(c.isspace() for c in row['key'])):
        raise ValueError('real-gateway-limits')
    for k in ('readable', 'editable'):
        if (not isinstance(row[k], list) or not row[k] or len(row[k]) > 20000
                or any(not isinstance(p, str) for p in row[k]) or len(set(row[k])) != len(row[k])):
            raise ValueError('real-gateway-inventory')
    budget = Budget(ROOT / 'budget.db', row['run'], Limits(row['calls'], row['seconds'], 1))
    ledger = Ledger(ROOT / 'ledger.db', row['run'], 'tdd')
    options = {} if 'direct' not in row else {'transport': transport(row['direct'], row['model'])}
    gateway = build_gateway(budget, ledger, model=row['model'], token=row['token'], upstream_key=row['key'],
                            readable=frozenset(row['readable']), editable=frozenset(row['editable']), authorized=True, **options)
    return str(address), gateway


def main() -> None:
    ROOT.mkdir(mode=0o700, exist_ok=True)
    deadline = time.monotonic() + 40
    path = ROOT / 'token'
    while not path.is_file():
        if time.monotonic() >= deadline:
            raise TimeoutError('real-gateway-config-missing')
        time.sleep(.1)
    raw = path.read_bytes()
    path.unlink()
    if not 0 < len(raw) <= 2_000_000:
        raise ValueError('real-gateway-config-size')
    address, gateway = configure(json.loads(raw))
    with make_server(address, 8080, gateway, handler_class=Quiet) as server:
        (ROOT / 'ready').touch()
        server.serve_forever()


if __name__ == '__main__':
    main()

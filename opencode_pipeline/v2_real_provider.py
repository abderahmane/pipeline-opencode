"""R10.2-B real-provider boundary for a separately confined trusted gateway.

No service is started here. The caller must supply a private budget/ledger,
explicit provider authorization, and the exact admitted repository inventory.
The direct edit pilot permits only read/edit of named existing files. Native
subagent qualification is independent and cannot be bypassed by this layer.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from typing import Any

from .v2_budget import Budget, Routes
from .v2_confinement import classify_name
from .v2_contract import parse_json
from .v2_gateway import Gateway, ResponseCheck, _post
from .v2_ledger import Ledger, OutputWitness


class BufferedResponse:
    def __init__(self, raw: bytes):
        self.raw = raw
        self.status_code = 200

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        for pos in range(0, len(self.raw), chunk_size):
            yield self.raw[pos:pos+chunk_size]

    def close(self) -> None:
        pass


class StrictWitness(OutputWitness):
    def feed(self, value: dict[str, Any]) -> None:
        for choice in value['choices']:
            if not isinstance(choice, dict):
                raise ValueError('real-provider-choice')
            message = choice.get('delta', choice.get('message', {}))
            if not isinstance(message, dict) or 'function_call' in message:
                raise ValueError('real-provider-legacy-call')
            for call in message.get('tool_calls') or []:
                if not isinstance(call, dict) or call.get('type', 'function') != 'function':
                    raise ValueError('real-provider-call-type')
        super().feed(value)


class EditBoundary:
    """Filter advertised tools; validate a complete upstream reply before release."""

    max_response_calls = 128

    def __init__(self, readable: frozenset[str], editable: frozenset[str], *, read_only: bool = False):
        if (not readable or (not editable and not read_only) or (read_only and editable) or not editable <= readable
                or any(classify_name(p) != 'keep' for p in readable)):
            raise ValueError('real-provider-inventory')
        self.readable, self.editable = readable, editable

    def path(self, value: Any, *, editing: bool) -> None:
        if not isinstance(value, str) or not value.startswith('/work/'):
            raise ValueError('real-provider-path')
        if value[6:] not in (self.editable if editing else self.readable):
            raise ValueError('real-provider-path')

    def check_call(self, name: str, args: Any) -> None:
        if not isinstance(args, dict):
            raise ValueError('real-provider-arguments')
        if name == 'read':
            if set(args) - {'path', 'offset', 'limit'} or 'path' not in args:
                raise ValueError('real-provider-read-arguments')
            self.path(args['path'], editing=False)
            if any(type(args[k]) is not int or not 0 <= args[k] <= 100000 for k in ('offset', 'limit') if k in args):
                raise ValueError('real-provider-read-range')
        elif name == 'edit':
            if set(args) - {'path', 'oldString', 'newString', 'replaceAll'} or not {'path', 'oldString', 'newString'} <= set(args):
                raise ValueError('real-provider-edit-arguments')
            self.path(args['path'], editing=True)
            if (not isinstance(args['oldString'], str) or not args['oldString'] or not isinstance(args['newString'], str)
                    or len(args['oldString']) + len(args['newString']) > 512 * 1024
                    or ('replaceAll' in args and type(args['replaceAll']) is not bool)):
                raise ValueError('real-provider-edit-content')
        else:
            raise ValueError('real-provider-tool-forbidden')

    def allows_tool(self, name: str) -> bool:
        return name == 'read' or (name == 'edit' and bool(self.editable))

    def wrap(self, transport: Callable[..., Any] = _post, *, forbidden: tuple[str, ...] = ()) -> Callable[..., Any]:
        def post(body: dict[str, Any], key: str, timeout: float) -> tuple[Any, Any]:
            # Never send unsupported tool definitions upstream. Preserve actual
            # runtime advertisements only; do not invent schema or tool names.
            body = dict(body)
            if any(marker and marker in json.dumps(body, ensure_ascii=False) for marker in forbidden):
                raise ValueError('real-provider-secret-in-request')
            offered: set[str] = set()
            if 'tools' in body:
                filtered = []
                for tool in body['tools']:
                    if not isinstance(tool, dict) or tool.get('type') != 'function' or not isinstance(tool.get('function'), dict):
                        raise ValueError('real-provider-tool-shape')
                    name = tool['function'].get('name')
                    if self.allows_tool(name):
                        if name in offered:
                            raise ValueError('real-provider-tool-duplicate')
                        offered.add(name)
                        filtered.append(tool)
                body['tools'] = filtered
            for message in body['messages']:
                if not isinstance(message, dict):
                    raise ValueError('real-provider-message')
                for call in message.get('tool_calls') or []:
                    fn = call['function']
                    self.check_call(fn['name'], parse_json(fn['arguments'].encode()))
            # No caller-controlled tool choice or parallel execution.
            body.pop('tool_choice', None)
            body.pop('parallel_tool_calls', None)
            deadline = time.monotonic() + timeout
            response, close = transport(body, key, timeout)
            if response.status_code != 200:
                return response, close
            witness = StrictWitness()
            check = ResponseCheck(body.get('stream', False), witness)
            raw = bytearray()
            try:
                for chunk in response.iter_content(chunk_size=1024):
                    if time.monotonic() >= deadline:
                        raise TimeoutError('real-provider-deadline')
                    if chunk:
                        check.feed(chunk)
                        raw.extend(chunk)
                check.finish()
                witness.result()
                decoded = json.dumps(witness.calls, ensure_ascii=False) + ''.join(witness.text)
                if any(marker and (marker in decoded or marker.encode() in raw) for marker in forbidden):
                    raise ValueError('real-provider-secret-in-response')
                if len(witness.calls) > self.max_response_calls:
                    raise ValueError('real-provider-tool-count')
                for call in witness.calls.values():
                    if call['name'] not in offered:
                        raise ValueError('real-provider-unadvertised-tool')
                    self.check_call(call['name'], parse_json(call['arguments'].encode()))
                if time.monotonic() >= deadline:
                    raise TimeoutError('real-provider-deadline')
                return BufferedResponse(bytes(raw)), lambda: None
            finally:
                try:
                    response.close()
                finally:
                    close()
        return post


def build_gateway(budget: Budget, ledger: Ledger, *, model: str, token: str, upstream_key: str,
                  readable: frozenset[str], editable: frozenset[str], authorized: bool,
                  transport: Callable[..., Any] = _post) -> Gateway:
    if authorized is not True:
        raise ValueError('real-provider-authorization-required')
    policy = EditBoundary(readable, editable)
    # Exactly one configured upstream model, no fallback on paid requests.
    gateway = Gateway(budget, Routes((model,), (model,), (model,)), token=token, upstream_key=upstream_key,
                      child_role='developer', ledger=ledger, post=policy.wrap(transport, forbidden=(token, upstream_key)))
    gateway.allowed = frozenset(('developer',))
    gateway.title_alias = 'developer'
    return gateway

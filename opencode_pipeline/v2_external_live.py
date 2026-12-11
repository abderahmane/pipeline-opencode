"""Real external inference transport, restricted to the synthetic native harness.

No production admission. The existing V2 budget gateway still filters all tool
calls before release, and the external credential never enters OpenCode.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from .v2_contract import parse_json
from .v2_external_gateway import (
    NATIVE_RESERVATION,
    ProbeQuota,
    Route,
    Transport,
    catalog,
    request,
)
from .v2_real_provider import BufferedResponse

NATIVE_OUTPUT = 1024
MAX_INPUT_BYTES = 65536


def native_transport(route: Route, quota: ProbeQuota, *, confirmed: bool,
                     send: Transport = request) -> Callable[[dict[str, Any], str, float], tuple[BufferedResponse, Callable[[], None]]]:
    if confirmed is not True:
        raise ValueError('external-live-confirmation-required')

    def post(body: dict[str, Any], key: str, timeout: float) -> tuple[BufferedResponse, Callable[[], None]]:
        if body.get('model') != route.request_model or timeout <= 0:
            raise ValueError('external-live-route')
        # Upstream gets a bounded nonstreaming request; validate the whole reply
        # before emitting any bytes or tool call to the agent.
        if len(json.dumps(body).encode()) > MAX_INPUT_BYTES:
            raise ValueError('external-live-request-size')
        deadline = time.monotonic() + timeout
        outbound = dict(body)
        streaming = outbound.pop('stream', False)
        outbound.pop('stream_options', None)
        outbound.pop('max_completion_tokens', None)
        outbound.update(model=route.wire_model, stream=False, max_tokens=NATIVE_OUTPUT)
        if catalog(route, key, transport=send)['status'] != 'LISTED':
            raise ValueError('external-live-catalog')
        if time.monotonic() >= deadline:
            raise ValueError('external-live-deadline')
        slot = quota.reserve(route, native=True)
        report: dict[str, Any] = {'status': 'REFUSED'}
        try:
            if time.monotonic() >= deadline:
                raise ValueError('external-live-deadline')
            reply = send(route, key, outbound)
            if time.monotonic() >= deadline:
                raise ValueError('external-live-deadline')
            report['http'] = reply.status
            if reply.status != 200:
                raise ValueError('external-live-http')
            if reply.headers.get('x-fallback-attempts') not in (None, '0') or reply.headers.get('x-fallback-trail'):
                raise ValueError('external-live-fallback')
            if route.gateway == 'freellmapi':
                if reply.headers.get('x-routed-via') != route.identity:
                    raise ValueError('external-live-identity')
            elif (reply.headers.get('x-routed-via') not in (None, route.identity)
                  or reply.headers.get('x-omniroute-cache', '').upper() == 'HIT'
                  or reply.headers.get('x-omniroute-idempotent', '').lower() == 'true'):
                raise ValueError('external-live-cache-or-route')
            data = parse_json(reply.raw)
            if not isinstance(data, dict) or data.get('error') or data.get('model') not in (route.model, route.identity):
                raise ValueError('external-live-model')
            usage = data.get('usage')
            if not isinstance(usage, dict):
                raise ValueError('external-live-usage')
            p, c, t = (usage.get(k) for k in ('prompt_tokens', 'completion_tokens', 'total_tokens'))
            if (type(p) is not int or type(c) is not int or type(t) is not int
                    or min(p, c, t) < 0 or p + c != t or t > NATIVE_RESERVATION or c > NATIVE_OUTPUT
                    or any(usage.get(k, 0) != 0 for k in ('cost', 'total_cost'))):
                raise ValueError('external-live-usage')
            report['usage'] = {'total_tokens': t}
            choices = data.get('choices')
            if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
                raise ValueError('external-live-choice')
            choice = choices[0]
            message = choice.get('message')
            if (choice.get('index') != 0 or not isinstance(message, dict)
                    or message.get('role') != 'assistant' or choice.get('finish_reason') not in ('stop', 'tool_calls')
                    or message.get('function_call') is not None):
                raise ValueError('external-live-choice')
            # Only the ordinary OpenAI response fields cross the boundary. No
            # gateway metadata, arbitrary headers, reasoning trace or secret.
            msg: dict[str, Any] = {'role': 'assistant', 'content': message.get('content')}
            calls = message.get('tool_calls')
            if calls is not None:
                if not isinstance(calls, list) or not calls or any(not isinstance(x, dict) for x in calls):
                    raise ValueError('external-live-tool-shape')
                msg['tool_calls'] = calls
            if bool(calls) != (choice['finish_reason'] == 'tool_calls'):
                raise ValueError('external-live-finish')
            common = {'id': data.get('id'), 'created': data.get('created'), 'model': route.request_model}
            if not isinstance(common['id'], str) or type(common['created']) is not int:
                raise ValueError('external-live-response-id')
            used = {'prompt_tokens': p, 'completion_tokens': c, 'total_tokens': t}
            if streaming:
                if calls:
                    msg['tool_calls'] = [{**call, 'index': i} for i, call in enumerate(calls)]
                base = {**common, 'object': 'chat.completion.chunk'}
                frames = [{**base, 'choices': [{'index': 0, 'delta': msg, 'finish_reason': None}]},
                          {**base, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': choice['finish_reason']}]},
                          {**base, 'choices': [], 'usage': used}]
                raw = b''.join(b'data: ' + json.dumps(frame).encode() + b'\n\n' for frame in frames) + b'data: [DONE]\n\n'
            else:
                raw = json.dumps({**common, 'object': 'chat.completion', 'choices': [
                    {'index': 0, 'message': msg, 'finish_reason': choice['finish_reason']}], 'usage': used}).encode()
            if key.encode() in raw:
                raise ValueError('external-live-secret')
            report['status'] = 'SYNTHETIC_PASS' if route.gateway == 'freellmapi' else 'INCONCLUSIVE'
            return BufferedResponse(raw), lambda: None
        finally:
            quota.finish(slot, report, native=True)

    return post

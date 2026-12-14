"""Bounded public probes before the seven native LIVE sessions.

These check provider wire compatibility, not execution, ECC or admission.
Every completion consumes the same durable quota as a native request.
"""
from __future__ import annotations

from typing import Any

from .v2_contract import parse_json
from .v2_external_gateway import ProbeQuota, Route, Transport, bootstrap_route
from .v2_external_live import (
    CANARY_PATH,
    GROQ_PREFLIGHT_SECONDS,
    GroqPacer,
    native_transport,
)
from .v2_real_provider import EditBoundary

MARKER = 'GATEWAY_OK'
# Never publish an arbitrary exception string, upstream body, tool ID or argument.
_FAILURE_CHECKS = frozenset({
    'external-live-route', 'external-live-request-size', 'external-live-tool-shape',
    'external-live-catalog', 'external-live-deadline', 'external-live-http',
    'external-live-fallback', 'external-live-identity', 'external-live-cache-or-route',
    'external-live-model', 'external-live-usage', 'external-live-choice',
    'external-live-choice-index', 'external-live-finish', 'external-live-required-read',
    'external-live-response-id', 'external-live-secret',
    'gateway-local-quota-exhausted', 'gateway-catalog', 'gateway-ledger-result',
    'gateway-ledger-attempt', 'groq-pacing-active', 'groq-pacing-clock', 'groq-pacing-deadline',
    'groq-pacing-charge', 'groq-pacing-attempt', 'json-size', 'json-duplicate-key', 'json-nonfinite',
    'provider-preflight-text', 'provider-preflight-call-count',
    'provider-preflight-function', 'provider-preflight-tool-type',
    'provider-preflight-tool-name', 'provider-preflight-tool-id',
    'provider-preflight-tool-arguments', 'provider-preflight-arguments',
    'real-provider-path', 'real-provider-arguments', 'real-provider-read-arguments',
    'real-provider-read-range', 'real-provider-edit-arguments', 'real-provider-edit-content',
    'real-provider-tool-forbidden',
})


def failure_check(exc: Exception) -> str:
    if isinstance(exc, ValueError) and len(exc.args) == 1:
        reason = exc.args[0]
        if isinstance(reason, str) and reason in _FAILURE_CHECKS:
            return reason
    if isinstance(exc, TimeoutError):
        return 'provider-preflight-timeout'
    if isinstance(exc, OSError):
        return 'provider-preflight-io'
    if isinstance(exc, KeyError):
        return 'provider-preflight-missing-field'
    if isinstance(exc, TypeError):
        return 'provider-preflight-invalid-type'
    return 'provider-preflight-unclassified'


def steps_for(role: str) -> tuple[str, ...]:
    if role == 'developer':
        return ('text', 'read', 'read-history', 'edit')
    if role == 'auditor':
        return ('text', 'read', 'read-history')
    raise ValueError('provider-preflight-role')


def tool(name: str) -> dict[str, Any]:
    props: dict[str, Any] = {'path': {'type': 'string'}}
    required = ['path']
    if name == 'read':
        props.update(offset={'type': 'integer'}, limit={'type': 'integer'})
    elif name == 'edit':
        props.update(oldString={'type': 'string'}, newString={'type': 'string'}, replaceAll={'type': 'boolean'})
        required.extend(('oldString', 'newString'))
    else:
        raise ValueError('provider-preflight-tool')
    return {'type': 'function', 'function': {'name': name, 'description': 'Public synthetic ' + name,
            'parameters': {'type': 'object', 'properties': props, 'required': required}}}


def run_probes(route: Route, key: str, quota: ProbeQuota, *, role: str, confirmed: bool,
               send: Transport, pacer: GroqPacer | None = None) -> dict[str, Any]:
    if (confirmed is not True or not bootstrap_route(route) or not route.qualified_dispatch
            or route.model != ('openai/gpt-oss-20b' if role == 'developer' else 'openai/gpt-oss-120b')):
        raise ValueError('provider-preflight-route')
    steps = steps_for(role)
    boundary = EditBoundary(frozenset({'canary.txt'}), frozenset({'canary.txt'}) if role == 'developer' else frozenset(),
                            read_only=role == 'auditor')
    post = native_transport(route, quota, confirmed=True, send=send, synthetic_canary=True, pacer=pacer)
    report: dict[str, Any] = {'schema': 'v2-provider-preflight/1', 'status': 'BLOCKED', 'route': route.identity,
        'role': role, 'synthetic': True, 'pilot_only': True, 'production_ready': False, 'live_admission': False,
        'free_proven': False, 'published': False, 'steps': {}, 'client_calls': 0,
        'steps_started': 0, 'failed_check': None}
    history: list[dict[str, Any]] = []
    for step in steps:
        report['failed_step'] = step
        report['steps_started'] += 1
        if step == 'text':
            body: dict[str, Any] = {'messages': [{'role': 'user', 'content': 'Reply exactly: ' + MARKER}]}
        elif step == 'read-history':
            body = {'messages': history, 'tools': [tool('read')], 'tool_choice': 'auto'}
        else:
            prompt = ('Call read on /work/canary.txt. Do not answer until the tool returns.' if step == 'read' else
                      'Call edit on /work/canary.txt with oldString red and newString green. Do not answer in text.')
            body = {'messages': [{'role': 'user', 'content': prompt}], 'tools': [tool(step)], 'tool_choice': 'auto'}
        body.update(model=route.request_model, stream=False)
        try:
            response, close = post(body, key, GROQ_PREFLIGHT_SECONDS if pacer is not None else 45)
            try:
                data = parse_json(response.raw)
                message = data['choices'][0]['message']
                calls = message.get('tool_calls')
                if step in ('text', 'read-history'):
                    if calls or not isinstance(message.get('content'), str) or message['content'].strip() != MARKER:
                        raise ValueError('provider-preflight-text')
                else:
                    if not isinstance(calls, list) or len(calls) != 1:
                        raise ValueError('provider-preflight-call-count')
                    call = calls[0]
                    fn = call['function']
                    if not isinstance(fn, dict):
                        raise ValueError('provider-preflight-function')
                    if call.get('type') != 'function':
                        raise ValueError('provider-preflight-tool-type')
                    if fn.get('name') != step:
                        raise ValueError('provider-preflight-tool-name')
                    if not isinstance(call.get('id'), str) or not call['id']:
                        raise ValueError('provider-preflight-tool-id')
                    if not isinstance(fn.get('arguments'), str):
                        raise ValueError('provider-preflight-tool-arguments')
                    args = parse_json(fn['arguments'].encode())
                    boundary.check_call(step, args)
                    if args['path'] != CANARY_PATH or (step == 'edit' and
                            (args['oldString'], args['newString']) != ('red', 'green')):
                        raise ValueError('provider-preflight-arguments')
                    if step == 'read':
                        # This is a deliberately simulated tool response, not a native read witness.
                        history = [*body['messages'], message,
                                   {'role': 'tool', 'tool_call_id': call['id'], 'content': MARKER},
                                   {'role': 'user', 'content': 'Reply exactly with the returned marker.'}]
            finally:
                close()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            report['failed_check'] = failure_check(exc)
            report['steps'][step] = 'BLOCKED'
            return report
        report['client_calls'] += 1
        report['steps'][step] = 'PASS'
    report.update(status='PASS_SYNTHETIC_WIRE', failed_step=None)
    return report

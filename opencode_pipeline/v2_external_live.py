"""Real external inference transport, restricted to the synthetic native harness.

No production admission. The existing V2 budget gateway still filters all tool
calls before release, and the external credential never enters OpenCode.
"""
from __future__ import annotations

import copy
import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting

from .v2_contract import parse_json
from .v2_external_gateway import (
    NATIVE_RESERVATION,
    TIMEOUT,
    ProbeQuota,
    Route,
    Transport,
    bootstrap_route,
    catalog,
    request,
    retry_after_seconds,
)
from .v2_real_provider import BufferedResponse

NATIVE_OUTPUT = setting('v2_external_live.native_output', 1024)
GROQ_NATIVE_OUTPUT = setting('v2_external_live.groq_native_output', 4096)
MAX_INPUT_BYTES = setting('v2_external_live.max_input_bytes', 65536)
# Conservative host-local policy for the two pinned public Groq routes only.
# These are NOT verified limits for the operator's account. Token admission is
# an estimate, not provider tokenization or evidence of upstream attempts.
GROQ_WINDOW = setting('v2_external_live.groq_window', 62)
GROQ_MIN_GAP = setting('v2_external_live.groq_min_gap', 8)
GROQ_LOCAL_RPM = setting('v2_external_live.groq_local_rpm', 8)
GROQ_LOCAL_TPM = setting('v2_external_live.groq_local_tpm', 7000)
GROQ_PREFLIGHT_SECONDS = setting('v2_external_live.groq_preflight_seconds', 180)
GROQ_STAGE_SECONDS = setting('v2_external_live.groq_stage_seconds', 600)
GROQ_RELAY_SECONDS = setting('v2_external_live.groq_relay_seconds', 180)


class GroqPacer:
    """One shared rolling window across both pinned models on one runner.

    A completed call charges reported usage if valid, otherwise its estimate.
    An outstanding/uncertain process is never silently reclaimed. There is
    no automatic retry, refund, cross-runner or provider-quota claim.
    """

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.path, self.clock, self.sleep = path, clock, sleep
        with closing(sqlite3.connect(path, timeout=5)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS groq_pacing (id TEXT PRIMARY KEY, '
                       'started REAL NOT NULL, finished REAL, tokens INTEGER NOT NULL, blocked_until REAL NOT NULL)')

    @staticmethod
    def estimate(body: dict[str, Any], output_limit: int) -> int:
        # Approximation only; charge a full window for oversized requests,
        # never imply that the model/tokenizer will accept them.
        size = len(json.dumps(body, ensure_ascii=False).encode())
        return min(GROQ_LOCAL_TPM, output_limit + (size + 2) // 3 + 256)

    def acquire(self, attempt: str, charge: int, seconds: float) -> None:
        if type(charge) is not int or not 1 <= charge <= GROQ_LOCAL_TPM:
            raise ValueError('groq-pacing-charge')
        deadline = self.clock() + seconds
        while True:
            now = self.clock()
            if now >= deadline:
                raise ValueError('groq-pacing-deadline')
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                rows = db.execute('SELECT started,finished,tokens,blocked_until FROM groq_pacing '
                                  'WHERE finished IS NULL OR finished>? OR blocked_until>? '
                                  'ORDER BY started', (now - GROQ_WINDOW, now)).fetchall()
                if any(row[1] is None for row in rows):
                    raise ValueError('groq-pacing-active')
                if any(row[0] > now or row[1] > now for row in rows):
                    raise ValueError('groq-pacing-clock')
                current = [row for row in rows if row[1] > now - GROQ_WINDOW]
                wait = max((row[3] - now for row in rows), default=0.0)
                if current:
                    wait = max(wait, current[-1][0] + GROQ_MIN_GAP - now)
                # Wait until enough completed calls expire from the rolling window.
                total = sum(row[2] for row in current)
                count = len(current)
                for row in sorted(current, key=lambda r: r[1]):
                    if count < GROQ_LOCAL_RPM and total + charge <= GROQ_LOCAL_TPM:
                        break
                    wait = max(wait, row[1] + GROQ_WINDOW - now)
                    count -= 1
                    total -= row[2]
                if wait <= 0:
                    db.execute('INSERT INTO groq_pacing VALUES(?,?,NULL,?,0)', (attempt, now, charge))
                    return
            # Never hold a write lock while waiting. Recheck after waking.
            if now + wait >= deadline:
                raise ValueError('groq-pacing-deadline')
            self.sleep(wait)

    def finish(self, attempt: str, tokens: int | None, *, retry_after: int | None = None) -> None:
        now = self.clock()
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT started,tokens FROM groq_pacing WHERE id=? AND finished IS NULL',
                             (attempt,)).fetchone()
            if row is None or row[0] > now:
                raise ValueError('groq-pacing-attempt')
            charge = tokens if type(tokens) is int and 0 < tokens <= NATIVE_RESERVATION else row[1]
            blocked = now + max(GROQ_WINDOW, retry_after) if retry_after is not None else 0
            db.execute('UPDATE groq_pacing SET finished=?,tokens=?,blocked_until=? WHERE id=?',
                       (now, charge, blocked, attempt))


CANARY_PATH = '/work/canary.txt'
CANARY_ALIASES = ('canary.txt', './canary.txt')


def constrain_canary_tools(body: dict[str, Any]) -> None:
    """Narrow the advertised synthetic tools; never invent a tool or schema."""
    if 'tools' not in body:
        return
    tools = copy.deepcopy(body['tools'])
    for tool in tools:
        fn = tool.get('function', {})
        if fn.get('name') not in ('read', 'edit'):
            continue
        schema = fn.get('parameters', {})
        props = schema.get('properties', {}) if isinstance(schema, dict) else {}
        path = props.get('path') if isinstance(props, dict) else None
        if not isinstance(path, dict):
            raise ValueError('external-live-tool-shape')
        path.update(enum=[CANARY_PATH], description='Exact absolute path: /work/canary.txt')
    body['tools'] = tools


def canonical_canary_calls(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Translate only two literal aliases of the one public synthetic file.

    All other paths and tools are left to the unchanged strict EditBoundary.
    The canonical response is what the native agent, ledger and ECC see.
    """
    result = copy.deepcopy(calls)
    for call in result:
        fn = call.get('function')
        if not isinstance(fn, dict) or fn.get('name') not in ('read', 'edit'):
            continue
        raw = fn.get('arguments')
        if not isinstance(raw, str):
            continue
        args = parse_json(raw.encode())
        if isinstance(args, dict) and args.get('path') in CANARY_ALIASES:
            args['path'] = CANARY_PATH
            fn['arguments'] = json.dumps(args, ensure_ascii=False, sort_keys=True)
    return result


def append_user_cue(body: dict[str, Any], cue: str) -> None:
    """Modify only the upstream copy, never the native transcript."""
    messages = copy.deepcopy(body.get('messages', []))
    for message in reversed(messages):
        if message.get('role') != 'user':
            continue
        content = message.get('content')
        if isinstance(content, str):
            message['content'] = content + cue
        elif isinstance(content, list):
            content.append({'type': 'text', 'text': cue})
        else:
            raise ValueError('external-live-tool-shape')
        body['messages'] = messages
        return
    raise ValueError('external-live-tool-shape')


def cue_initial_read(body: dict[str, Any]) -> None:
    """Clarify the first phase without changing the native transcript or tools."""
    append_user_cue(body, '\n\nFirst phase only: Call read on /work/canary.txt. '
                    'Do not answer in text until the tool returns. Then follow the original task.')


def cue_developer_phase(body: dict[str, Any]) -> None:
    """Guide the public canary edit using only correlated tool history.

    The cues do not certify success, replace any tool result or widen access.
    """
    pending: dict[str, str] = {}
    completed: set[str] = set()
    for message in body.get('messages', []):
        if message.get('role') == 'assistant':
            for call in message.get('tool_calls') or []:
                fn = call.get('function', {})
                name, raw, call_id = fn.get('name'), fn.get('arguments'), call.get('id')
                if name in ('read', 'edit') and isinstance(raw, str) and isinstance(call_id, str):
                    args = parse_json(raw.encode())
                    if isinstance(args, dict) and args.get('path') == CANARY_PATH:
                        pending[call_id] = name
        elif message.get('role') == 'tool':
            call_id = message.get('tool_call_id')
            if isinstance(call_id, str) and call_id in pending:
                completed.add(pending.pop(call_id))
    if 'edit' in completed:
        phase = ('If the edit succeeded, finish the requested stage. Otherwise correct only '
                 'the same file /work/canary.txt using its actual tool result.')
    elif 'read' in completed:
        phase = ('Now call edit on /work/canary.txt using the actual read result and the stage task. '
                 'Use the exact same absolute path for the edit; do not choose a source or test file.')
    else:
        phase = ('First call read on /work/canary.txt and wait for its result. '
                 'Then call edit on /work/canary.txt to make only the requested change.')
    append_user_cue(body, '\n\nRestricted single-file ECC exercise: ' + phase +
                    ' No other file, directory, shell command or delegated action is authorized. '
                    'The controller executes the test; do not create a separate test or implementation file.')


def native_transport(route: Route, quota: ProbeQuota, *, confirmed: bool,
                     send: Transport = request, synthetic_canary: bool = False,
                     run_id: str | None = None, role: str | None = None,
                     require_initial_read: bool = False,
                     guide_edit: bool = False, pacer: GroqPacer | None = None) -> Callable[[dict[str, Any], str, float], tuple[BufferedResponse, Callable[[], None]]]:
    if confirmed is not True:
        raise ValueError('external-live-confirmation-required')
    if synthetic_canary and route.gateway != 'freellmapi':
        raise ValueError('external-live-route')
    if require_initial_read and (not synthetic_canary or not bootstrap_route(route)
                                 or role not in ('orchestrator', 'auditor')):
        raise ValueError('external-live-route')
    if guide_edit and (not synthetic_canary or not bootstrap_route(route) or role != 'developer'):
        raise ValueError('external-live-route')
    if pacer is not None and (not bootstrap_route(route) or not route.qualified_dispatch):
        raise ValueError('external-live-route')
    output_limit = GROQ_NATIVE_OUTPUT if bootstrap_route(route) else NATIVE_OUTPUT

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
        outbound.update(model=route.wire_model, stream=False, max_tokens=output_limit)
        if synthetic_canary:
            constrain_canary_tools(outbound)
        # Title requests have no tools. On the first actual read-only turn,
        # select only the read tool already advertised by the native client.
        # A later turn may produce its verdict; never synthesize tool results.
        force_read = (require_initial_read
                      and any(t.get('function', {}).get('name') == 'read' for t in outbound.get('tools', []))
                      and not any(m.get('role') == 'tool' for m in outbound.get('messages', [])))
        if force_read:
            # Both named and required were rejected in the hosted Groq pilot.
            # Leave tool selection to the model; the post-response read check
            # and independent native witness still make the read mandatory.
            outbound['tools'] = [t for t in outbound['tools'] if t['function'].get('name') == 'read']
            outbound['tool_choice'] = 'auto'
            cue_initial_read(outbound)
        guide_this_turn = (guide_edit and any(t.get('function', {}).get('name') == 'edit'
                                             for t in outbound.get('tools', [])))
        if guide_this_turn:
            cue_developer_phase(outbound)
        if (force_read or guide_this_turn) and len(json.dumps(outbound).encode()) > MAX_INPUT_BYTES:
            raise ValueError('external-live-request-size')
        if catalog(route, key, transport=send)['status'] != 'LISTED':
            raise ValueError('external-live-catalog')
        if time.monotonic() >= deadline:
            raise ValueError('external-live-deadline')
        slot = quota.reserve(route, native=True, run_id=run_id, role=role)
        report: dict[str, Any] = {'status': 'REFUSED'}
        paced = False
        retry_after: int | None = None
        try:
            if pacer is not None:
                pacer.acquire(slot.attempt, pacer.estimate(outbound, output_limit),
                              min(GROQ_WINDOW + 1, deadline - time.monotonic() - TIMEOUT))
                paced = True
            if time.monotonic() >= deadline:
                raise ValueError('external-live-deadline')
            reply = send(route, key, outbound)
            if time.monotonic() >= deadline:
                raise ValueError('external-live-deadline')
            report['http'] = reply.status
            if reply.status != 200:
                if reply.status == 429 and pacer is not None:
                    retry_after = retry_after_seconds(reply.headers.get('retry-after'))
                    if retry_after is None:
                        retry_after = GROQ_WINDOW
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
                    or min(p, c, t) < 0 or p + c != t or t > NATIVE_RESERVATION or c > output_limit
                    or any(usage.get(k, 0) != 0 for k in ('cost', 'total_cost'))):
                raise ValueError('external-live-usage')
            report['usage'] = {'total_tokens': t}
            choices = data.get('choices')
            if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
                raise ValueError('external-live-choice')
            choice = choices[0]
            message = choice.get('message')
            if choice.get('index') != 0:
                raise ValueError('external-live-choice-index')
            if (not isinstance(message, dict) or message.get('role') != 'assistant' or choice.get('finish_reason') not in ('stop', 'tool_calls')
                    or message.get('function_call') is not None):
                raise ValueError('external-live-choice')
            # Only the ordinary OpenAI response fields cross the boundary. No
            # gateway metadata, arbitrary headers, reasoning trace or secret.
            msg: dict[str, Any] = {'role': 'assistant', 'content': message.get('content')}
            calls = message.get('tool_calls')
            if calls is not None:
                if not isinstance(calls, list) or not calls or any(not isinstance(x, dict) for x in calls):
                    raise ValueError('external-live-tool-shape')
                if synthetic_canary:
                    calls = canonical_canary_calls(calls)
                msg['tool_calls'] = calls
            if bool(calls) != (choice['finish_reason'] == 'tool_calls'):
                raise ValueError('external-live-finish')
            if force_read and (not calls or not all(
                    isinstance(call.get('function'), dict) and call['function'].get('name') == 'read'
                    for call in calls)):
                raise ValueError('external-live-required-read')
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
            try:
                if paced and pacer is not None:
                    tokens = report['usage']['total_tokens'] if report['status'] == 'SYNTHETIC_PASS' else None
                    pacer.finish(slot.attempt, tokens, retry_after=retry_after)
            finally:
                quota.finish(slot, report, native=True)

    return post

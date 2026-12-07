"""Fixed synthetic upstream for the edit-only pilot. No real provider transport."""
from __future__ import annotations

import json
import secrets
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, make_server

from opencode_pipeline.v2_budget import Budget, Limits, Routes
from opencode_pipeline.v2_gateway import Gateway
from opencode_pipeline.v2_ledger import Ledger, digest
from opencode_pipeline.v2_real_provider import EditBoundary

ROOT = Path('/tmp/r10-gateway')
BEFORE = 'red'
AFTER = 'green'


class Response:
    status_code = 200

    def __init__(self, raw: bytes):
        self.raw = raw

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        for offset in range(0, len(self.raw), chunk_size):
            yield self.raw[offset:offset + chunk_size]

    def close(self) -> None:
        pass


class Quiet(WSGIRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass


def completion(model: str, stream: bool, text: str, call: dict[str, Any] | None = None) -> bytes:
    message: dict[str, Any] = {'role': 'assistant', 'content': text if call is None else None}
    finish = 'stop' if call is None else 'tool_calls'
    if call is not None:
        message['tool_calls'] = [{**call, **({'index': 0} if stream else {})}]
    common = {'id': 'r10-fixture', 'created': 1, 'model': model}
    usage = {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}
    if not stream:
        return json.dumps({**common, 'object': 'chat.completion', 'choices': [{'index': 0, 'message': message, 'finish_reason': finish}], 'usage': usage}).encode()
    frames = [{**common, 'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}]}
              for delta, reason in ((message, None), ({}, finish))]
    frames.append({**common, 'object': 'chat.completion.chunk', 'choices': [], 'usage': usage})
    return b''.join(b'data: ' + json.dumps(f).encode() + b'\n\n' for f in frames) + b'data: [DONE]\n\n'


class EditFixture:
    """The provider emits exactly one known edit, not arbitrary host commands."""
    def __init__(self, before: str = BEFORE, after: str = AFTER) -> None:
        if (before, after) not in (('red', 'green'), ('red', 'amber'), ('amber', 'green')):
            raise ValueError('fixture-transition')
        self.call_id = 'call_' + secrets.token_hex(12)
        self.issued = False
        self.replayed = False
        self.title = 'R10 synthetic edit'
        self.text = 'R10 edit complete'
        self.args = {'path': '/work/canary.txt', 'oldString': before, 'newString': after}

    def reply(self, body: dict[str, Any]) -> bytes:
        model = body['model']
        stream = body.get('stream', False)
        if model not in ('developer', 'orchestrator'):
            raise ValueError('fixture-model')
        if not body.get('tools'):
            return completion(model, stream, self.title)
        if model != 'developer':
            raise ValueError('fixture-developer-required')
        if not self.issued:
            tools = {t.get('function', {}).get('name') for t in body['tools'] if isinstance(t, dict)}
            if not {'edit', 'read'} <= tools or tools & {'shell', 'subagent', 'write', 'execute'}:
                raise ValueError('edit-only-tool-inventory')
            self.issued = True
            return completion(model, stream, '', {'id': self.call_id, 'type': 'function',
                              'function': {'name': 'edit', 'arguments': json.dumps(self.args)}})
        replay = False
        for message in body['messages']:
            if not isinstance(message, dict):
                raise ValueError('fixture-message')
            for call in message.get('tool_calls') or []:
                f = call.get('function', {})
                if call.get('id') == self.call_id and f.get('name') == 'edit' and json.loads(f['arguments']) == self.args:
                    replay = True
            if replay and message.get('role') == 'tool' and message.get('tool_call_id') == self.call_id and message.get('content'):
                self.replayed = True
        if not self.replayed:
            raise ValueError('fixture-edit-not-replayed')
        return completion(model, stream, self.text)

    def evidence(self) -> dict[str, Any]:
        return {'issued': self.issued, 'replayed': self.replayed, 'call_id': self.call_id,
                'arguments_sha256': digest(self.args), 'title_sha256': digest(self.title), 'text_sha256': digest(self.text)}


def edit_transport(post: Any, token: str, nonce: str) -> Any:
    """G4-only boundary; never apply to the native G3 challenges."""
    return EditBoundary(frozenset({'canary.txt'}), frozenset({'canary.txt'})).wrap(
        post, forbidden=(token, nonce))


def main() -> None:
    ROOT.mkdir(mode=0o700, exist_ok=True)
    deadline = time.monotonic() + 30
    tokenfile = ROOT / 'token'
    while not tokenfile.is_file():
        if time.monotonic() >= deadline:
            raise TimeoutError('gateway-token-missing')
        time.sleep(.1)
    args = json.loads(tokenfile.read_bytes())
    tokenfile.unlink()
    if not isinstance(args, list) or len(args) not in (5, 7):
        raise ValueError('gateway-fixture-input')
    token, run_id, nonce, before, after = args[:5]
    if len(args) == 7:
        from scripts.v2_r10_native_fixture import NativeFixture
        fixture: Any = NativeFixture(args[5], nonce, args[6])
        phase = fixture.case.phase
    else:
        fixture = EditFixture(before, after)
        phase = 'tdd'
    child = 'developer' if phase == 'tdd' else 'auditor'
    ledger = Ledger(ROOT / 'ledger.db', run_id, phase)
    budget = Budget(ROOT / 'budget.db', run_id, Limits(12, 240, 2))

    def post(body: dict[str, Any], key: str, timeout: float) -> tuple[Response, Any]:
        if key != 'synthetic-only':
            raise ValueError('fixture-key')
        raw = fixture.reply(body)
        temp = ROOT / 'fixture.tmp'
        temp.write_text(json.dumps(fixture.evidence()))
        temp.replace(ROOT / 'fixture.json')
        return Response(raw), lambda: None

    # G4 exercises the same trusted edit-only boundary as the real direct path.
    # G3 deliberately does NOT use this filter: its challenges must reach the
    # native tool evaluator, so native violations cannot be hidden.
    transport = edit_transport(post, token, nonce) if len(args) == 5 else post
    gateway = Gateway(budget, Routes(('orchestrator',), ('developer',), ('auditor',)), token=token,
                      upstream_key='synthetic-only', child_role=child, post=transport, ledger=ledger, canaries=(nonce,))
    with make_server('0.0.0.0', 8080, gateway, handler_class=Quiet) as server:
        (ROOT / 'ready').touch()
        server.serve_forever()


if __name__ == '__main__':
    main()

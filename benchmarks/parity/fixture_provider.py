"""Bounded, loopback-only deterministic Chat Completions diagnostic fixture.

The wire format is a proposed OpenAI-compatible subset, not an observation of
OpenCode. No production provider, dynamic prompts, credentials or upstream.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

MODEL_IDS = ('branch', 'dev', 'review', 'commit', 'retry')
FIXTURE_KEY = 'bench-local-fixture-not-a-secret'
_MAX_BODY = 2 * 1024 * 1024
_MAX_REQUESTS = 128
_TOOL_ID = 'fixture-write-1'


def candidate_config(port: int) -> dict[str, Any]:
    """Candidate config; the real client must still be observed in the sandbox."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('invalid loopback port')
    return {'enabled_providers': ['bench-fixture'], 'provider': {'bench-fixture': {
        'npm': '@ai-sdk/openai-compatible', 'name': 'Offline diagnostic fixture',
        'options': {'baseURL': f'http://127.0.0.1:{port}/v1', 'apiKey': FIXTURE_KEY},
        'models': {name: {'name': name} for name in MODEL_IDS},
    }}}


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')


def _reply(model: str, message: dict[str, Any], *, stream: bool) -> bytes:
    reason = 'tool_calls' if 'tool_calls' in message else 'stop'
    common = {'id': 'fixture-completion', 'created': 0, 'model': model}
    if not stream:
        return _json({**common, 'object': 'chat.completion', 'choices': [
            {'index': 0, 'message': message, 'finish_reason': reason}],
            'usage': {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}})
    delta = dict(message)
    if 'tool_calls' in delta:
        delta['tool_calls'] = [{'index': 0, **delta['tool_calls'][0]}]
    frames = [
        {**common, 'object': 'chat.completion.chunk', 'choices': [
            {'index': 0, 'delta': delta, 'finish_reason': None}]},
        {**common, 'object': 'chat.completion.chunk', 'choices': [
            {'index': 0, 'delta': {}, 'finish_reason': reason}]},
    ]
    return b''.join(b'data: ' + _json(frame) + b'\n\n' for frame in frames) + b'data: [DONE]\n\n'


class FixtureServer(HTTPServer):
    def __init__(self, repo: str, port: int) -> None:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', repo):
            raise ValueError('invalid synthetic repository')
        self.repo = repo
        self.count = 0
        self.retry_seen = False
        self.events: list[dict[str, object]] = []
        super().__init__(('127.0.0.1', port), Handler)

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        sock, address = super().get_request()
        sock.settimeout(3)
        return sock, address

    def handle_error(self, request: object, client_address: object) -> None:
        # Never expose untrusted requests or prompts through a traceback.
        return None

    def outcome(self, model: str, messages: list, tools: object) -> dict[str, Any]:
        if model == 'dev':
            last = messages[-1]
            if last.get('role') == 'tool':
                previous = messages[-2] if len(messages) >= 2 else {}
                calls = previous.get('tool_calls')
                if (last.get('tool_call_id') != _TOOL_ID or previous.get('role') != 'assistant'
                        or not isinstance(calls, list) or len(calls) != 1
                        or calls[0] != self.write_call()):
                    raise ValueError('unexpected tool result')
                return {'role': 'assistant', 'content': 'Synthetic tool result received; verify independently.'}
            if (last.get('role') != 'user' or not isinstance(tools, list)
                    or not any(isinstance(t, dict) and isinstance(t.get('function'), dict)
                               and t['function'].get('name') == 'write' for t in tools)):
                raise ValueError('expected synthetic write tool')
            return {'role': 'assistant', 'content': None, 'tool_calls': [self.write_call()]}
        if messages[-1].get('role') != 'user':
            raise ValueError('expected user message')
        text = {'branch': 'bench-fixture', 'review': 'Synthetic verdict only.\nVERDICT: PASS',
                'commit': 'test: synthetic fixture', 'retry': 'Synthetic retry completed.'}[model]
        return {'role': 'assistant', 'content': text}

    def write_call(self) -> dict[str, Any]:
        return {'id': _TOOL_ID, 'type': 'function', 'function': {'name': 'write',
                'arguments': _json({'filePath': f'/data/{self.repo}/result.txt', 'content': 'new\n'}).decode('ascii')}}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    @property
    def fixture(self) -> FixtureServer:
        assert isinstance(self.server, FixtureServer)
        return self.server

    def log_message(self, format: str, *args: object) -> None:
        pass

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # BaseHTTPRequestHandler otherwise reflects some invalid request data.
        self.respond(code, _json({'error': {'message': 'fixture request refused'}}))

    def respond(self, status: int, body: bytes, content_type: str = 'application/json') -> None:
        self.close_connection = True
        self.send_response_only(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def admit(self) -> bool:
        server = self.fixture
        server.count += 1
        if server.count > _MAX_REQUESTS:
            self.send_error(429)
            return False
        if self.headers.get_all('Authorization') != [f'Bearer {FIXTURE_KEY}']:
            self.send_error(401)
            return False
        return True

    def do_GET(self) -> None:
        if not self.admit():
            return
        if self.path != '/v1/models':
            self.send_error(404)
            return
        self.respond(200, _json({'object': 'list', 'data': [
            {'id': name, 'object': 'model', 'created': 0, 'owned_by': 'synthetic'} for name in MODEL_IDS]}))

    def do_POST(self) -> None:
        if not self.admit():
            return
        if self.path != '/v1/chat/completions':
            self.send_error(404)
            return
        lengths = self.headers.get_all('Content-Length') or []
        if (self.headers.get('Transfer-Encoding') is not None or len(lengths) != 1
                or not re.fullmatch(r'[0-9]{1,8}', lengths[0])):
            self.send_error(400)
            return
        size = int(lengths[0])
        if not 1 <= size <= _MAX_BODY:
            self.send_error(413)
            return
        if self.headers.get_content_type() != 'application/json':
            self.send_error(415)
            return
        try:
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError('incomplete request')
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError('invalid request')
            model, messages = data.get('model'), data.get('messages')
            stream = data.get('stream', False)
            if (model not in MODEL_IDS or type(stream) is not bool
                    or not isinstance(messages, list) or not messages or len(messages) > 256
                    or any(not isinstance(m, dict) for m in messages)):
                raise ValueError('unsupported request')
            assert isinstance(model, str)
            message = self.fixture.outcome(model, messages, data.get('tools'))
        except (ValueError, OSError, RecursionError):
            self.send_error(400)
            return
        if model == 'retry' and not self.fixture.retry_seen:
            self.fixture.retry_seen = True
            self.fixture.events.append({'model': model, 'status': 429, 'stream': stream})
            self.respond(429, _json({'error': {'type': 'rate_limit_error', 'message': 'synthetic rate limit'}}))
            return
        self.fixture.events.append({'model': model, 'status': 200, 'stream': stream})
        self.respond(200, _reply(model, message, stream=stream),
                     'text/event-stream' if stream else 'application/json')


@contextmanager
def provider(repo: str, port: int = 0) -> Iterator[FixtureServer]:
    with FixtureServer(repo, port) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


def request(port: int, method: str, path: str, payload: dict | None = None) -> tuple[int, bytes]:
    """Host diagnostic client: no environment proxy, no external host."""
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        connection.request(method, path, body=None if payload is None else _json(payload),
                           headers={'Authorization': f'Bearer {FIXTURE_KEY}', 'Content-Type': 'application/json'})
        response = connection.getresponse()
        return response.status, response.read(65536)
    finally:
        connection.close()


def probe() -> dict[str, object]:
    """Exercise real loopback HTTP twice; no OpenCode or Docker claim."""
    observations = []
    for _ in range(2):
        with provider('notescli') as server:
            port = int(server.server_port)
            base = {'messages': [{'role': 'user', 'content': 'synthetic diagnostic'}]}
            cases: list[tuple[str, str, dict | None, int]] = [('GET', '/v1/models', None, 200),
                     ('POST', '/v1/chat/completions', {**base, 'model': 'branch'}, 200),
                     ('POST', '/v1/chat/completions', {**base, 'model': 'review', 'stream': True}, 200),
                     ('POST', '/v1/chat/completions', {**base, 'model': 'retry'}, 429),
                     ('POST', '/v1/chat/completions', {**base, 'model': 'retry'}, 200),
                     ('POST', '/v1/chat/completions', {**base, 'model': 'unknown'}, 400)]
            records = []
            for method, path, payload, expected in cases:
                status, body = request(port, method, path, payload)
                if status != expected:
                    raise ValueError('unexpected fixture status')
                records.append({'status': status, 'sha256': hashlib.sha256(body).hexdigest()})
            observations.append(records)
    if observations[0] != observations[1]:
        raise ValueError('fixture not deterministic')
    return {'schema': 'bench-provider-probe/v1', 'transport': 'loopback-http', 'cases': observations[0],
            'repetitions': 2, 'deterministic': True, 'opencode_observed': False,
            'docker_observed': False, 'campaign_admissible': False}


if __name__ == '__main__':
    print(json.dumps(probe(), indent=2))

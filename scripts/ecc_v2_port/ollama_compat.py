"""R12.1 local-only compatibility transport for the admitted native candidate.

Never publish a port or discover an upstream from a request. No task, response,
credential or arbitrary upstream header is logged. A truncated/failed generation
is not a completed specialist result, even if the CLI exits successfully.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socket import socket
from typing import Any

DEFAULT_OUTPUT = 512
DEFAULT_FREQUENCY = 0.8
CONTEXT = 8192
# Coarse preflight bound, not a tokenizer; usage is also checked below.
MAX_REQUEST_BYTES = 64 * 1024
MAX_BODY = 4 * 1024**2
MAX_LINE = 1024**2
TOKEN = 'local-no-secret'


def settings(mode: str = 'ollama', output: int = DEFAULT_OUTPUT, frequency: float = DEFAULT_FREQUENCY) -> dict[str, Any]:
    if (mode not in ('ollama', 'openai-compatible') or type(output) is not int
            or not 64 <= output <= 4096 or type(frequency) not in (int, float)
            or not 0 <= frequency <= 2):
        raise ValueError('local-generation-limits')
    return {'mode': mode, 'output': output, 'frequency': frequency}


def rewrite(raw: bytes, model: str, output: int, frequency: float) -> tuple[bytes, bool, int]:
    if len(raw) > MAX_REQUEST_BYTES:
        raise ValueError('provider-input-size')
    body = json.loads(raw)
    if (not isinstance(body, dict) or body.get('model') != model
            or not isinstance(body.get('messages'), list)
            or type(body.get('stream', False)) is not bool
            or type(body.get('n', 1)) is not int or body.get('n', 1) != 1):
        raise ValueError('request-shape')
    caps = [output]
    for key in ('max_completion_tokens', 'max_tokens'):
        value = body.pop(key, None)
        if value is not None:
            if type(value) is not int or value < 1:
                raise ValueError('request-cap')
            caps.append(value)
    body['max_tokens'] = min(caps)
    body['frequency_penalty'] = frequency
    if body.get('stream'):
        body['stream_options'] = {'include_usage': True}
    # Do not let caller-supplied native options override the cap or context.
    if set(body) & {'options', 'num_predict', 'num_ctx', 'keep_alive'}:
        raise ValueError('native-options-refused')
    return json.dumps(body, allow_nan=False).encode(), body.get('stream', False), body['max_tokens']


class Completion:
    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.finished = False
        self.done = False
        self.usage_seen = False

    def frame(self, obj: object) -> None:
        if not isinstance(obj, dict) or 'error' in obj:
            raise ValueError('provider-frame')
        choices = obj.get('choices')
        if not isinstance(choices, list) or len(choices) > 1:
            raise ValueError('provider-choices')
        for choice in choices:
            if not isinstance(choice, dict) or choice.get('index', 0) != 0:
                raise ValueError('provider-choice')
            finish = choice.get('finish_reason')
            if finish is not None:
                if self.finished or finish not in ('stop', 'tool_calls'):
                    raise ValueError('provider-incomplete-generation')
                self.finished = True
        usage = obj.get('usage')
        if usage is not None:
            if not isinstance(usage, dict):
                raise ValueError('provider-usage')
            count = usage.get('completion_tokens')
            prompt = usage.get('prompt_tokens')
            if type(count) is not int or not 0 <= count <= self.cap:
                raise ValueError('provider-output-cap')
            if type(prompt) is not int or prompt < 0:
                raise ValueError('provider-input-usage')
            if prompt + count >= CONTEXT:
                raise ValueError('provider-context-exhausted')
            self.usage_seen = True

    def line(self, line: bytes) -> None:
        line = line.strip()
        if not line or line.startswith(b':'):
            return
        if self.done or not line.startswith(b'data:'):
            raise ValueError('provider-sse')
        data = line[5:].strip()
        if data == b'[DONE]':
            self.done = True
        else:
            self.frame(json.loads(data))

    def verify(self, stream: bool) -> None:
        if not self.finished or not self.usage_seen or (stream and not self.done):
            raise ValueError('provider-incomplete-stream')


class Witness:
    def __init__(self) -> None:
        self.lock = threading.Condition()
        self.serial = threading.Lock()
        self.failed = False
        self.active = 0
        self.completed = 0

    def begin(self) -> None:
        with self.lock:
            self.active += 1

    def end(self, ok: bool, generation: bool) -> None:
        with self.lock:
            self.active -= 1
            self.failed |= not ok
            self.completed += int(ok and generation)
            self.lock.notify_all()

    def verify(self) -> None:
        with self.lock:
            self.lock.wait_for(lambda: self.failed or not self.active, timeout=2)
            if self.failed or self.active or not self.completed:
                raise ValueError('local-generation-incomplete')


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 4

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        self.slots = threading.BoundedSemaphore(4)
        super().__init__(address, handler)

    def process_request(self, request: socket | tuple[bytes, socket], client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: socket | tuple[bytes, socket], client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request: socket | tuple[bytes, socket], client_address: Any) -> None:
        # Never emit raw requests, paths or exception details.
        pass


@contextmanager
def proxy(address: str, port: int, model: str, output: int = DEFAULT_OUTPUT,
          frequency: float = DEFAULT_FREQUENCY, *, fixture: bool = False) -> Iterator[tuple[int, Witness]]:
    settings('ollama', output, frequency)
    ip = ipaddress.IPv4Address(address)
    if (type(port) is not int or not 1 <= port <= 65535
            or (fixture and str(ip) != '127.0.0.1')
            or (not fixture and (not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified))):
        raise ValueError('local-generation-upstream')
    witness = Witness()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.0'

        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(15)

        def log_message(self, format: str, *args: object) -> None:
            pass

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            # Generic response; no echo of data or arbitrary request paths.
            super().send_error(code, 'Local compatibility request refused')

        def forward(self, generation: bool) -> None:
            witness.begin()
            ok = started = False
            conn = None
            try:
                expected = '/v1/chat/completions' if generation else '/v1/models'
                if (self.path != expected or self.headers.get('Authorization') != 'Bearer ' + TOKEN
                        or self.headers.get('Transfer-Encoding')):
                    raise ValueError('request-refused')
                lengths = self.headers.get_all('Content-Length') or []
                if len(lengths) > 1:
                    raise ValueError('request-length')
                size = int(lengths[0]) if lengths else 0
                if generation:
                    if not 0 < size <= MAX_BODY or self.headers.get_content_type() != 'application/json':
                        raise ValueError('request-size')
                    raw = self.rfile.read(size)
                    if len(raw) != size:
                        raise ValueError('request-incomplete')
                    body, stream, cap = rewrite(raw, model, output, frequency)
                    check = Completion(cap)
                else:
                    if size != 0:
                        raise ValueError('request-size')
                    body, stream = None, False
                headers = {'Authorization': 'Bearer ' + TOKEN, 'Content-Type': 'application/json',
                           'Accept-Encoding': 'identity'}
                if fixture:
                    for name in ('x-ecc-fixture-session', 'x-ecc-fixture-kind'):
                        if self.headers.get(name):
                            headers[name] = self.headers[name]
                # One inference at a time; no automatic retry by this transport.
                with witness.serial:
                    conn = http.client.HTTPConnection(str(ip), port, timeout=900)
                    conn.request(self.command, expected, body=body, headers=headers)
                    response = conn.getresponse()
                    ctype = response.getheader('Content-Type', '').split(';')[0].strip().lower()
                    if (response.status != 200 or response.getheader('Content-Encoding', 'identity') != 'identity'
                            or ctype != ('text/event-stream' if stream else 'application/json')):
                        raise ValueError('provider-response')
                    if stream:
                        self.send_response(200)
                        self.send_header('Content-Type', 'text/event-stream')
                        self.end_headers()
                        started = True
                        total = 0
                        while True:
                            line = response.readline(MAX_LINE + 1)
                            if not line:
                                break
                            total += len(line)
                            if len(line) > MAX_LINE or total > MAX_BODY:
                                raise ValueError('provider-response-size')
                            check.line(line)
                            self.wfile.write(line)
                            self.wfile.flush()
                        check.verify(True)
                    else:
                        raw = response.read(MAX_BODY + 1)
                        if len(raw) > MAX_BODY:
                            raise ValueError('provider-response-size')
                        parsed = json.loads(raw)
                        if generation:
                            check.frame(parsed)
                            check.verify(False)
                        elif not isinstance(parsed, dict) or not isinstance(parsed.get('data'), list):
                            raise ValueError('provider-models')
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/json')
                        self.send_header('Content-Length', str(len(raw)))
                        self.end_headers()
                        started = True
                        self.wfile.write(raw)
                        self.wfile.flush()
                    ok = True
            except (OSError, ValueError, TypeError, http.client.HTTPException):
                if not started:
                    try:
                        self.send_error(502)
                    except OSError:
                        pass
            finally:
                if conn is not None:
                    conn.close()
                witness.end(ok, generation)
                self.close_connection = True

        def do_POST(self) -> None:
            self.forward(True)

        def do_GET(self) -> None:
            self.forward(False)

    with Server(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, witness
        finally:
            server.shutdown()
            thread.join(timeout=5)

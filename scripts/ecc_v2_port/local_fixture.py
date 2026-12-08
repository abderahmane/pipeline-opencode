"""Fixed R11.2 offline provider: no external network or operator project."""
from __future__ import annotations

import hashlib
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, '/r111-input')
if __package__:
    from . import local_runner as runner
else:
    import local_runner as runner  # noqa: E402

PARENT = 'R112_PARENT_FIXED'
TOKEN = 'local-no-secret'
CASES = [('ecc-delegate', {'name': name, 'task': 'R112_CHILD_' + name})
         for name in ('plan', 'tdd', 'build-fix', 'code-review', 'security')]
CASES.insert(1, ('edit', {'path': '/tmp/ecc-local-work/app.py', 'oldString': 'return 1', 'newString': 'return 3'}))
CASES += [('changed-files', {'format': 'json'}), ('git-summary', {'includeDiff': False}), ('security-audit', {'type': 'code'})]


class Fixture:
    def __init__(self):
        self.parent = None
        self.children = {}
        self.calls = []
        self.requests = 0
        self.done = False
        self.errors = []
        self.lock = threading.Lock()

    def reply(self, data, sid, kind):
        with self.lock:
            self.requests += 1
            if self.requests > 100 or data.get('model') != 'probe' or not sid or not kind:
                raise ValueError('fixture request')
            messages = data['messages']
            user = '\n'.join(str(m.get('content', '')) for m in messages if m.get('role') == 'user')
            if kind != 'primary':
                return 'Offline auxiliary', None
            if PARENT in user:
                if self.parent is None:
                    self.parent = sid
                if self.parent != sid:
                    raise ValueError('ambiguous parent')
            if sid != self.parent:
                for name in runner.COMMANDS:
                    if 'R112_CHILD_' + name in user:
                        # A command root may receive auxiliary requests. The actual
                        # native child must also be observed by delegate().
                        self.children.setdefault(name, set()).add(sid)
                        return 'R112_CHILD_DONE_' + name, None
                return 'Offline auxiliary', None
            tools = {t['function']['name'] for t in data.get('tools', [])}
            if not tools:
                return 'Offline auxiliary', None
            if self.calls and not self.calls[-1]['replayed']:
                row = self.calls[-1]
                call = next((c for m in messages if m.get('role') == 'assistant'
                             for c in m.get('tool_calls') or [] if c.get('id') == row['id']), None)
                result = next((m.get('content') for m in messages if m.get('role') == 'tool'
                               and m.get('tool_call_id') == row['id']), None)
                if (not call or call['function']['name'] != row['native']
                        or json.loads(call['function']['arguments']) != row['args'] or not isinstance(result, str)):
                    raise ValueError('fixture result correlation')
                # Delegate's output must contain the actual specialist response,
                # not a placeholder or the entire session transcript.
                if row['name'] == 'ecc-delegate':
                    parsed = json.loads(result)
                    if (set(parsed) != {'notice', 'advice'}
                            or parsed['advice'] != 'R112_CHILD_DONE_' + row['args']['name']):
                        raise ValueError('fixture native context')
                if row['name'] == 'changed-files' and 'app.py' not in result:
                    raise ValueError('fixture memory result')
                row['result_sha256'] = hashlib.sha256(result.encode()).hexdigest()
                row['replayed'] = True
            if len(self.calls) == len(CASES):
                self.done = True
                return 'R112_DONE', None
            name, args = CASES[len(self.calls)]
            native = next((n for n in (name, name.replace('-', '_')) if n in tools), None)
            if not native:
                raise ValueError('fixture tool unavailable')
            cid = 'call_r112_' + str(len(self.calls) + 1)
            self.calls.append({'id': cid, 'name': name, 'native': native, 'args': args, 'replayed': False})
            return '', {'id': cid, 'type': 'function', 'function': {'name': native, 'arguments': json.dumps(args)}}


def response(stream, text, call):
    common = {'id': 'r112-fixed', 'created': 1, 'model': 'probe'}
    message = {'role': 'assistant', 'content': text if call is None else None}
    reason = 'tool_calls' if call else 'stop'
    if call:
        message['tool_calls'] = [call]
    usage = {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}
    if not stream:
        return json.dumps({**common, 'object': 'chat.completion', 'choices': [
            {'index': 0, 'message': message, 'finish_reason': reason}], 'usage': usage}).encode()
    if call:
        message['tool_calls'] = [{'index': 0, **call}]
    frames = [{**common, 'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': delta,
               'finish_reason': finish}]} for delta, finish in ((message, None), ({}, reason))]
    frames.append({**common, 'object': 'chat.completion.chunk', 'choices': [], 'usage': usage})
    return b''.join(b'data: ' + json.dumps(f).encode() + b'\n\n' for f in frames) + b'data: [DONE]\n\n'


def native_results(fixture, path):
    rows = {}
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get('sessionID') != fixture.parent:
            continue
        if row.get('type') == 'error':
            raise ValueError('native session error')
        if row.get('type') == 'tool_use':
            part = row['part']
            if part['id'] in rows:
                raise ValueError('duplicate native result')
            rows[part['id']] = part
    if set(rows) != {r['id'] for r in fixture.calls}:
        raise ValueError('native result inventory')
    for call in fixture.calls:
        part = rows[call['id']]
        if (part['tool'] != call['native'] or part['state']['status'] != 'completed'
                or part['state']['input'] != call['args'] or not call['replayed']
                or not isinstance(part['state'].get('output'), str)
                or hashlib.sha256(part['state']['output'].encode()).hexdigest() != call['result_sha256']):
            raise ValueError('native result mismatch')


def main():
    # No external interface may be up. This check is never enabled by run_local.
    import socket
    import struct
    import fcntl
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            flags = struct.unpack_from('H', fcntl.ioctl(sock, 0x8913, struct.pack('256s', name.encode())), 16)[0]
            if name != 'lo' and flags & 1:
                raise ValueError('offline interface')
    fixture = Fixture()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, body, content_type):
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != '/v1/models' or self.headers.get('Authorization') != 'Bearer ' + TOKEN:
                fixture.errors.append('GET')
                self.send_error(404)
                return
            self.send(b'{"object":"list","data":[{"id":"probe","object":"model"}]}', 'application/json')

        def do_POST(self):
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if (self.path != '/v1/chat/completions' or not 0 < size <= 2*1024**2
                        or self.headers.get('Authorization') != 'Bearer ' + TOKEN):
                    raise ValueError('fixture framing')
                data = json.loads(self.rfile.read(size))
                if (type(data.get('max_tokens')) is not int or not 1 <= data['max_tokens'] <= 512
                        or 'max_completion_tokens' in data or data.get('frequency_penalty') != 0.8):
                    raise ValueError('fixture generation cap')
                text, call = fixture.reply(data, self.headers.get('x-ecc-fixture-session'), self.headers.get('x-ecc-fixture-kind'))
                self.send(response(data.get('stream', False), text, call),
                          'text/event-stream' if data.get('stream') else 'application/json')
            except Exception as exc:
                fixture.errors.append(type(exc).__name__)
                self.send_error(400)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            runner.main(offline=True, fixture_port=server.server_port)
        finally:
            server.shutdown()
            thread.join(timeout=5)
    if fixture.errors or not fixture.done or len(fixture.calls) != len(CASES) or set(fixture.children) != set(runner.COMMANDS):
        raise ValueError('fixture provider evidence incomplete')
    native_results(fixture, Path('/tmp/ecc-native.log'))
    events = [json.loads(line) for line in Path('/tmp/ecc-local-events.ndjson').read_text().splitlines()]
    links = [row for row in events if row.get('event') == 'fixture-child']
    if (len(links) != len(runner.COMMANDS) or {row['name'] for row in links} != set(runner.COMMANDS)
            or len({row['childID'] for row in links}) != len(links)
            or any(row['childID'] not in fixture.children[row['name']] for row in links)):
        raise ValueError('fixture linked child identity')
    print('R112_NATIVE_PASS ' + json.dumps({'calls': len(fixture.calls), 'children': sorted(fixture.children), 'shim': True}), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('R112_FAILURE ' + type(exc).__name__ + ': ' + str(exc)[:200], flush=True)
        log = Path('/tmp/ecc-native.log')
        if log.is_file():
            # Fixed synthetic data only; preserve bounded native diagnostics.
            with log.open('rb') as stream:
                stream.seek(max(0, log.stat().st_size - 100000))
                print(stream.read(100000).decode(errors='replace'), flush=True)
        sys.exit(1)

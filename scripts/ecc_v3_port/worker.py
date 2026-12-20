"""Container-only worker for the V3 public synthetic native ECC matrix."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

INPUT = Path('/v3-input')
ROOT = Path('/tmp/ecc-v2-work')
CONFIG = Path('/tmp/v3-config')
EVENTS = Path('/tmp/v3-events.ndjson')
EXE = Path('/opt/opencode-v2-ecc-probe')
BINARY_SHA = '9e0cb0e096666f955c3f72d1b517fd2cb5cca65c2876e1012492d955fc974a7b'
TOKEN = 'v3-offline-fixture-not-a-secret'
PARENT_MESSAGE = 'V3 fixed offline native fixture parent only.'


def legacy() -> Any:
    folder = INPUT / 'legacy' if INPUT.is_dir() else Path(__file__).resolve().parent.parent / 'ecc_v2_port'
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))
    return importlib.import_module('native_smoke')


class CommandFixture:
    def __init__(self, spec: dict[str, Any]):
        self.spec = spec
        self.parent = legacy().Fixture([('v3-ecc-probe', {}, 'V3_PROBE_OK')], parent_message=PARENT_MESSAGE)
        self.target: str | None = None
        self.others: set[str] = set()
        self.requests = 0
        self.errors: list[str] = []

    @property
    def parent_id(self) -> str | None:
        return self.parent.parent_id

    @parent_id.setter
    def parent_id(self, value: str | None) -> None:
        self.parent.parent_id = value

    def reply(self, data: dict[str, Any], meta: dict[str, Any]) -> bytes:
        self.requests += 1
        sid, kind = meta.get('sessionID'), meta.get('kind')
        stream, messages = data.get('stream', False), data.get('messages')
        if (self.requests > 40 or data.get('model') != 'probe' or not isinstance(sid, str) or not sid
                or not isinstance(kind, str) or not kind or type(stream) is not bool or not isinstance(messages, list)):
            raise ValueError('V3 provider request identity')
        user = '\n'.join(str(m.get('content', '')) for m in messages if m.get('role') == 'user')
        system = '\n'.join(str(m.get('content', '')) for m in messages if m.get('role') in ('system', 'developer'))
        if kind != 'primary':
            return legacy().completion(stream, 'V3 auxiliary')
        if sid == self.parent_id or PARENT_MESSAGE in user:
            return self.parent.reply(data, meta)
        if self.spec['expected'] in user and self.spec['system'] in system:
            if self.target is not None or sid in self.others:
                self.errors.append('V3 ambiguous target request')
                return legacy().completion(stream, 'V3 fixture blocked')
            self.target = sid
            return legacy().completion(stream, self.spec['marker'])
        self.others.add(sid)
        return legacy().completion(stream, 'V3 command root acknowledgment')

    def linked(self, row: dict[str, Any]) -> bool:
        root, target = row.get('root'), row.get('target')
        return (not self.errors and self.target is not None and self.target == target
                and isinstance(root, str) and bool(root) and root != self.parent_id and target != self.parent_id
                and (root != target) == self.spec['child'] and self.others <= {root}
                and row.get('event') == 'v3-command' and row.get('agent') == self.spec['agent']
                and row.get('command') == self.spec['command'])


def no_network() -> None:
    import fcntl
    import socket
    import struct

    if os.getuid() != 1000:
        raise ValueError('V3 unprivileged fixture required')
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            flags = struct.unpack_from('H', fcntl.ioctl(sock, 0x8913, struct.pack('256s', name.encode())), 16)[0]
            if name != 'lo' and flags & 1:
                raise ValueError('V3 unexpected active interface')


def environment() -> dict[str, str]:
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/home/node', 'NO_PROXY': '*', 'no_proxy': '*',
           'OPENCODE_CONFIG_DIR': str(CONFIG), 'V3_ECC_OFFLINE': '1', 'ECC_FIXTURE_TOKEN': TOKEN,
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_TEMPLATE_DIR': ''}
    for key, relative in (('XDG_CONFIG_HOME', '.config'), ('XDG_DATA_HOME', '.local/share'),
                          ('XDG_STATE_HOME', '.local/state'), ('XDG_CACHE_HOME', '.cache')):
        path = Path('/home/node') / relative
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        env[key] = str(path)
    return env


def setup(env: dict[str, str]) -> None:
    ROOT.mkdir(mode=0o700)
    CONFIG.mkdir(mode=0o700)
    (ROOT / 'src').mkdir()
    (ROOT / 'coverage').mkdir()
    (ROOT / 'example.js').write_text('const answer = 1;\n')
    (ROOT / 'src/example.js').write_text('export const x = 1;\n')
    (ROOT / 'package.json').write_text(json.dumps({'name': 'ecc-fixture', 'scripts': {'test': 'true'},
        'dependencies': {'fixture-dependency': '1.0.0'}, 'devDependencies': {'jest': '1.0.0', 'eslint': '1.0.0'}}))
    (ROOT / 'package-lock.json').write_text('{}')
    (ROOT / 'coverage/coverage-summary.json').write_text(json.dumps({'total': {'lines': {'total': 10, 'covered': 9, 'pct': 90}}}))
    for args in (('init', '-q', '--template='), ('add', '.'),
                 ('-c', 'user.name=V3 Fixture', '-c', 'user.email=v3@invalid', '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture commit')):
        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', *args], cwd=ROOT, env=env, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    plugin = CONFIG / 'plugins/v3'
    shutil.copytree(INPUT / 'legacy', plugin)
    shutil.copyfile(INPUT / 'probe.mjs', plugin / 'index.js')


def config(spec: dict[str, Any], port: int) -> dict[str, Any]:
    cfg = spec['config']
    cfg['agents'].update({name: {'model': 'ecc-fixture/probe'} for name in ('title', 'summary', 'compaction')})
    return {**cfg, 'plugins': ['./plugins/v3'], 'providers': {'ecc-fixture': {
        'name': 'V3 loopback only', 'env': ['ECC_FIXTURE_TOKEN'],
        'package': '@opencode/ai/providers/openai-compatible', 'settings': {
            'baseURL': f'http://127.0.0.1:{port}/v1', 'encoding': 'none'}, 'models': {'probe': {'name': 'probe'}}}},
        'model': 'ecc-fixture/probe', 'small_model': 'ecc-fixture/probe', 'default_agent': 'v3-ecc-parent',
        'policies': [{'action': 'provider.use', 'resource': '*', 'effect': 'deny'},
                     {'action': 'provider.use', 'resource': 'ecc-fixture', 'effect': 'allow'}]}


def snapshot(root: Path) -> dict[str, tuple[str, int]]:
    result = {}
    for path in sorted(root.rglob('*')):
        name = path.relative_to(root)
        if name.parts[0] == '.git':
            continue
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            result[name.as_posix()] = ('directory', stat.S_IMODE(info.st_mode))
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 262144:
            result[name.as_posix()] = (hashlib.sha256(path.read_bytes()).hexdigest(), stat.S_IMODE(info.st_mode))
        else:
            raise ValueError('V3 fixture entry identity')
    return result


def exercise(spec: dict[str, Any], env: dict[str, str]) -> dict[str, Any]:
    before = snapshot(ROOT)
    mod = legacy()
    command = CommandFixture(spec) if spec['kind'] != 'tools' else None
    fixture = command.parent if command else mod.Fixture([case for case in mod.CASES if case[0] != 'shell'],
                                                        parent_message=PARENT_MESSAGE)
    errors: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def output(self, body: bytes, kind: str) -> None:
            self.send_response(200)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authorized(self) -> bool:
            return self.headers.get_all('Authorization') == ['Bearer ' + TOKEN]

        def do_GET(self) -> None:
            if self.path != '/v1/models' or not self.authorized():
                errors.append('catalog-request')
                self.send_error(404)
                return
            self.output(json.dumps({'object': 'list', 'data': [{'id': 'probe', 'object': 'model', 'created': 1,
                                                                 'owned_by': 'fixture'}]}).encode(), 'application/json')

        def do_POST(self) -> None:
            try:
                lengths = self.headers.get_all('Content-Length') or []
                if self.path != '/v1/chat/completions' or not self.authorized() or len(lengths) != 1 or self.headers.get('Transfer-Encoding') is not None:
                    raise ValueError('request-framing')
                size = int(lengths[0])
                if not 0 < size <= 2 * 1024**2:
                    raise ValueError('request-size')
                data = json.loads(self.rfile.read(size))
                meta = {'sessionID': self.headers.get('x-ecc-fixture-session'), 'kind': self.headers.get('x-ecc-fixture-kind')}
                body = (command or fixture).reply(data, meta)
                self.output(body, 'text/event-stream' if data.get('stream') else 'application/json')
            except Exception:
                errors.append('provider-request-refused')
                self.send_error(400)

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            (CONFIG / 'opencode.json').write_text(json.dumps(config(spec, server.server_port)))
            with Path('/tmp/v3-native.log').open('wb') as log:
                proc = subprocess.run([str(EXE), 'run', '--standalone', '--agent', 'v3-ecc-parent', '--model',
                    'ecc-fixture/probe', '--format', 'json', '--', PARENT_MESSAGE], cwd=ROOT, env=env,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=150, check=False)
        finally:
            server.shutdown()
            thread.join(timeout=5)
    native_log = Path('/tmp/v3-native.log')
    if native_log.stat().st_size > 2 * 1024**2 or not EVENTS.is_file() or EVENTS.stat().st_size > 2 * 1024**2:
        raise ValueError('V3 output evidence limit')
    text = native_log.read_text(errors='strict')
    events = [json.loads(line) for line in EVENTS.read_text().splitlines()]
    evidence = mod.native_call_evidence(text, fixture, fixture.parent_id)
    if proc.returncode != 0 or errors or fixture.errors or not fixture.done or fixture.marker not in text or not evidence['ok']:
        raise ValueError('V3 native execution evidence incomplete')
    proof: dict[str, Any] = {'native_log_sha256': hashlib.sha256(text.encode()).hexdigest(),
                             'parent': fixture.parent_id, 'verified': evidence['verified'], 'command': None}
    if command:
        rows = [row for row in events if row.get('event') == 'v3-command']
        if len(rows) != 1 or not command.linked(rows[0]) or fixture.other_primary_ids:
            raise ValueError('V3 command delegation evidence incomplete')
        proof.update(command=rows[0], target_provider_session=command.target,
                     expanded_sha256=hashlib.sha256(spec['expected'].encode()).hexdigest(),
                     system_sha256=hashlib.sha256(spec['system'].encode()).hexdigest())
    else:
        names = {row.get('tool') for row in events if row.get('event') == 'tool-result'}
        if names != {name.removeprefix('tool:') for name in spec['covers']} or fixture.other_primary_ids:
            raise ValueError('V3 tool evidence incomplete')
        before['example.js'] = (hashlib.sha256(b'const answer = 2; console.log(answer);\n').hexdigest(), before['example.js'][1])
    if before != snapshot(ROOT):
        raise ValueError('V3 unexpected fixture changes')
    return proof


def main() -> int:
    try:
        no_network()
        if hashlib.sha256(EXE.read_bytes()).hexdigest() != BINARY_SHA:
            raise ValueError('V3 native binary mismatch')
        spec = json.loads((INPUT / 'plan.json').read_text())
        env = environment()
        setup(env)
        proof = exercise(spec, env)
        result = {'schema': 'v3-ecc-native-case/1', 'case': spec['case'], 'covers': spec['covers'],
                  'source_manifest_sha256': spec['source_manifest_sha256'], 'status': 'PASS', 'synthetic': True,
                  'production_ready': False, 'real_inference_calls': 0, 'proof': proof,
                  'witness_sha256': hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()}
        print('V3_RESULT ' + json.dumps(result, sort_keys=True), flush=True)
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print('V3_BLOCKED ' + type(exc).__name__, flush=True)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

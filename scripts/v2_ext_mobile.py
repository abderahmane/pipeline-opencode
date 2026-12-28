"""Loopback-only mobile monitor for authenticated public synthetic ECC checkpoints.

Use an authenticated SSH tunnel. No arbitrary commands, LIVE, logs or credentials
are served. A pause is a one-way request checked between synthetic cases.
"""
from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import re
import stat
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, cast

from opencode_pipeline.v2_acceptance_resume import read_private
from scripts import v2_ext_ecc_catalog as catalogue
from scripts import v2_ext_runner_resume as resume

PAUSE = 'mobile-pause.json'
DOMAIN = b'OpenCode V3 mobile pause/1\0'

PAGE = b'''<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenCode V2 - Supervision</title><link rel="stylesheet" href="/style.css"></head>
<body><main><h1>OpenCode V2</h1><p>Qualification ECC synthetique</p>
<p class="notice">Journal authentifie, pas une preuve de production ni de presence du runner.</p>
<section><h2 id="count">Chargement...</h2><progress id="progress" value="0" max="52"></progress>
<p id="last"></p><p id="state" role="status"></p></section>
<button id="pause" disabled>Demander une pause apres le cas en cours</button>
<p>La reprise se fait depuis l'hote Linux. Aucun lancement LIVE ni publication a distance.</p>
<table><thead><tr><th>Cas</th><th>Etat</th></tr></thead><tbody id="cases"></tbody></table>
<p id="digest"></p></main><script src="/app.js"></script></body></html>'''
STYLE = b'''*{box-sizing:border-box}body{font:16px system-ui,sans-serif;margin:0;background:#f3f5f7;color:#17232e}main{max-width:680px;margin:auto;padding:24px 16px}h1{margin:0}h2{margin:0 0 12px}section,table{background:white;border:1px solid #cfd8df;border-radius:12px;padding:16px;width:100%}progress{width:100%;height:20px;accent-color:#247458}button{width:100%;font:inherit;font-weight:600;padding:14px;margin:18px 0 0;background:#172f46;color:white;border:0;border-radius:8px}button:disabled{opacity:.5}table{text-align:left;border-spacing:0;font-size:14px}td,th{padding:10px 4px;border-bottom:1px solid #e5e9ed;overflow-wrap:anywhere}.notice,#digest{font-size:13px;overflow-wrap:anywhere;color:#465766}'''
APP = b'''"use strict";
const el=id=>document.getElementById(id);let current=null,busy=false;
async function refresh(){if(busy)return;try{const r=await fetch('/api/status',{cache:'no-store'});if(!r.ok)throw Error();const s=await r.json();current=s;el('count').textContent=s.passed_launches+' / '+s.total_launches+' lancements valides';el('progress').max=s.total_launches;el('progress').value=s.passed_launches;el('last').textContent='Dernier cas : '+(s.last_case||'aucun');el('state').textContent=s.pause_requested?'Pause enregistree. Prise en compte au prochain controle du runner.':'Dernier etat : '+s.last_status;el('digest').textContent='Empreinte : '+s.checkpoint_sha256;const rows=s.cases.map(c=>{const tr=document.createElement('tr');for(const v of [c.case,c.status]){const td=document.createElement('td');td.textContent=v;tr.append(td);}return tr;});el('cases').replaceChildren(...rows);el('pause').disabled=s.pause_requested||s.last_status==='BLOCKED'||s.passed_launches===s.total_launches;}catch{current=null;el('pause').disabled=true;el('state').textContent='Journal indisponible ou non authentifie.';}}
el('pause').addEventListener('click',async()=>{if(!current||busy||!confirm('Demander une pause apres le cas en cours ?'))return;busy=true;el('pause').disabled=true;try{const r=await fetch('/api/pause',{method:'POST',headers:{'Content-Type':'application/json','X-V2-Action':'pause'},body:JSON.stringify({checkpoint_sha256:current.checkpoint_sha256})});if(!r.ok)throw Error();}catch{alert('Demande non confirmee. Verifiez le nouvel etat.');}finally{busy=false;await refresh();}});refresh();setInterval(refresh,3000);'''


def private_root(root: Path) -> Path:
    root = root.absolute()
    info = root.stat()
    if (root.resolve() != root or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError('V2 mobile private directory required')
    return root


def snapshot(root: Path, key: bytes) -> tuple[dict[str, Any], str]:
    raw = read_private(root / 'checkpoint.json', resume.MAX_BYTES)
    envelope = json.loads(raw)
    if not isinstance(envelope, dict) or set(envelope) != {'payload', 'mac'} or not isinstance(envelope['payload'], dict):
        raise ValueError('V2 mobile invalid envelope')
    state = envelope['payload']
    if not hmac.compare_digest(raw, resume.seal(state, key)):
        raise ValueError('V2 mobile checkpoint authentication')
    if (set(state) != {'schema', 'identity', 'attempts', 'synthetic', 'production_ready'}
            or state['schema'] != 'v3-synthetic-runner-checkpoint/1' or state['synthetic'] is not True
            or state['production_ready'] is not False or not isinstance(state['identity'], dict)
            or not isinstance(state['attempts'], list) or len(state['attempts']) > resume.MAX_ATTEMPTS):
        raise ValueError('V2 mobile checkpoint scope')
    return state, resume.sha(raw)


def pause_packet(root: Path, key: bytes, binding: dict[str, str]) -> bytes:
    payload = {'schema': 'v3-mobile-pause/1', 'directory': str(root), 'identity': binding,
               'action': 'pause-after-case'}
    return resume.canonical({'payload': payload, 'mac': hmac.digest(key, DOMAIN + resume.canonical(payload), 'sha256').hex()})


def has_pause(root: Path, key: bytes, binding: dict[str, str]) -> bool:
    root = private_root(root)
    try:
        raw = read_private(root / PAUSE, 8192)
    except FileNotFoundError:
        return False
    if not hmac.compare_digest(raw, pause_packet(root, key, binding)):
        raise ValueError('V2 mobile invalid pause request')
    return True


def pause_requested(journal: resume.Journal) -> bool:
    return has_pause(journal.path.parent, journal.key, journal.binding)


def status(root: Path, key: bytes) -> dict[str, Any]:
    root = private_root(root)
    state, digest = snapshot(root, key)
    inventory = catalogue.inventory()
    allowed = sorted(['command:' + n for n in inventory['commands']] + ['agent:' + n for n in inventory['agents']] + ['tools'])
    cases = dict.fromkeys(allowed, 'NOT_RUN')
    last = None
    for attempt in state['attempts']:
        case, verdict = attempt['case'], attempt['status']
        if case not in cases or verdict not in ('PASS', 'RUNNING', 'INTERRUPTED', 'BLOCKED'):
            raise ValueError('V2 mobile invalid attempt')
        cases[case] = verdict
        last = case
    return {'schema': 'v3-mobile-status/1', 'checkpoint_sha256': digest, 'total_launches': len(cases),
            'passed_launches': sum(v == 'PASS' for v in cases.values()), 'last_case': last,
            'last_status': cases[last] if last else 'NOT_RUN',
            'cases': [{'case': name, 'status': verdict} for name, verdict in cases.items()],
            'pause_requested': has_pause(root, key, state['identity']), 'synthetic': True,
            'production_ready': False, 'publication_authorized': False}


def request_pause(root: Path, key: bytes, expected: str) -> bool:
    root = private_root(root)
    state, digest = snapshot(root, key)
    if not resume.SHA.fullmatch(expected) or not hmac.compare_digest(digest, expected):
        return False
    if not has_pause(root, key, state['identity']):
        # Atomic replacement: the runner never reads a partial request. One-way
        # latch in this private run directory, intentionally not copied on resume.
        resume.replace_private(root / PAUSE, pause_packet(root, key, state['identity']))
    return True


def server(root: Path, key: bytes, token: str, port: int) -> HTTPServer:
    root = private_root(root)
    if len(key) != 32 or not re.fullmatch('[0-9a-f]{64}', token) or hmac.compare_digest(key.hex(), token):
        raise ValueError('V2 mobile independent 32-byte token required')
    expected_auth = 'Basic ' + base64.b64encode(('operator:' + token).encode()).decode('ascii')

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, _format: str, *args: Any) -> None:
            # No raw request/headers/paths are recorded.
            return

        def send(self, code: int, raw: bytes, kind: str = 'application/json') -> None:
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.send_header('Connection', 'close')
            if code == 401:
                self.send_header('WWW-Authenticate', 'Basic realm="OpenCode V2 private", charset="UTF-8"')
            self.end_headers()
            self.wfile.write(raw)
            self.close_connection = True

        def check(self) -> bool:
            if self.headers.get_all('Host') != [f'127.0.0.1:{cast(HTTPServer, self.server).server_port}']:
                self.send(403, b'{"error":"forbidden"}')
                return False
            auth = self.headers.get_all('Authorization') or []
            if len(auth) != 1 or not hmac.compare_digest(auth[0].encode('utf-8'), expected_auth.encode('ascii')):
                self.send(401, b'{"error":"authentication required"}')
                return False
            return True

        def do_GET(self) -> None:
            if not self.check():
                return
            assets = {'/': (PAGE, 'text/html; charset=utf-8'), '/style.css': (STYLE, 'text/css; charset=utf-8'),
                      '/app.js': (APP, 'text/javascript; charset=utf-8')}
            if self.path in assets:
                self.send(200, *assets[self.path])
            elif self.path == '/api/status':
                try:
                    raw = resume.canonical(status(root, key))
                except (OSError, ValueError, KeyError, TypeError):
                    self.send(409, b'{"error":"checkpoint unavailable"}')
                else:
                    self.send(200, raw)
            else:
                self.send(404, b'{"error":"not found"}')

        def do_POST(self) -> None:
            if not self.check():
                return
            if self.path != '/api/pause':
                self.send(404, b'{"error":"not found"}')
                return
            origin = f'http://127.0.0.1:{cast(HTTPServer, self.server).server_port}'
            if (self.headers.get_all('Origin') != [origin] or self.headers.get_all('X-V2-Action') != ['pause']
                    or self.headers.get_all('Content-Type') != ['application/json'] or self.headers.get_all('Transfer-Encoding')):
                self.send(403, b'{"error":"forbidden"}')
                return
            lengths = self.headers.get_all('Content-Length') or []
            if len(lengths) != 1 or not re.fullmatch('[0-9]{1,3}', lengths[0]) or not 1 <= int(lengths[0]) <= 256:
                self.send(400, b'{"error":"invalid request"}')
                return
            try:
                row = json.loads(self.rfile.read(int(lengths[0])))
                if not isinstance(row, dict) or set(row) != {'checkpoint_sha256'} or not isinstance(row['checkpoint_sha256'], str):
                    raise ValueError('invalid request')
                accepted = request_pause(root, key, row['checkpoint_sha256'])
            except (OSError, ValueError, KeyError, TypeError):
                accepted = False
            self.send(200 if accepted else 409, b'{"pause_requested":true}' if accepted else b'{"error":"refresh status"}')

    return HTTPServer(('127.0.0.1', port), Handler)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkpoint-dir', type=Path, required=True)
    parser.add_argument('--checkpoint-key-file', type=Path, required=True)
    parser.add_argument('--token-file', type=Path, required=True)
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    try:
        repo = Path(__file__).resolve().parent.parent
        if any(p.resolve().is_relative_to(repo) for p in (args.checkpoint_dir, args.checkpoint_key_file, args.token_file)):
            raise ValueError('V2 mobile files must be outside Git checkout')
        if not 1024 <= args.port <= 65535:
            raise ValueError('V2 mobile port')
        key = resume.load_key(args.checkpoint_key_file)
        token = read_private(args.token_file, 65).strip().decode('ascii')
        with server(args.checkpoint_dir, key, token, args.port) as http:
            print(f'V2 mobile: http://127.0.0.1:{args.port} (SSH tunnel only)', flush=True)
            http.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError):
        parser.exit(2, 'V2 mobile: invalid private configuration or unavailable listener\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

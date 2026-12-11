"""Native V2 command driver: one private loopback server and one session.

Use the installed CLI as an API client; the agent image needs no extra runtime.
The controller receives only a bounded final assistant response from that session.
"""
from __future__ import annotations

import json
import secrets
import shlex

RESULT = '/tmp/r1221-command-messages.json'


def launcher(prompt: str, agent: str, model: str, command: str) -> str:
    provider, _, identifier = model.partition('/')
    def arg(value: dict[str, object]) -> str:
        return shlex.quote(json.dumps(value, ensure_ascii=False))
    return r'''(
set -eu
umask 022
export NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost
export OPENCODE_SERVER_PASSWORD=''' + shlex.quote(secrets.token_hex(32)) + r'''
/usr/local/bin/opencode serve --hostname 127.0.0.1 --port 49374 >/tmp/r1221-command-server.log 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true' EXIT
api() { /usr/local/bin/opencode api --server http://127.0.0.1:49374 "$@"; }
ready=0
for i in $(seq 1 40); do
    if api GET /api/model >/dev/null 2>&1; then ready=1; break; fi
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.25
done
[ "$ready" = 1 ] || { echo ecc-native-command-server >&2; exit 71; }
api session.create --data '{"title":"ECC native command"}' >/tmp/r1221-command-session.json
sid=$(grep -oE '"id"[[:space:]]*:[[:space:]]*"ses_[A-Za-z0-9_-]+"' /tmp/r1221-command-session.json | sed -n 's/.*"\(ses_[A-Za-z0-9_-]*\)"$/\1/p')
case "$sid" in ses_*) ;; *) echo ecc-native-command-session >&2; exit 72;; esac
case "$sid" in *[!A-Za-z0-9_-]*) exit 72;; esac
api session.switchAgent --param "sessionID=$sid" --data ''' + arg({'agent': agent}) + r''' >/dev/null
api session.switchModel --param "sessionID=$sid" --data ''' + arg({'model': {'providerID': provider, 'id': identifier}}) + r''' >/dev/null
api session.command --param "sessionID=$sid" --data ''' + arg({'name': command, 'text': prompt}) + r''' >/dev/null
api POST "/api/experimental/session/$sid/wait" --data '{}' >/dev/null
api GET "/api/session/$sid/message?limit=20" >''' + RESULT + '\n)'


def text_events(raw: bytes, agent: str, model: str) -> bytes:
    page = json.loads(raw)
    rows = page.get('data') if isinstance(page, dict) else None
    if not isinstance(rows, list) or not rows or any(not isinstance(r, dict) for r in rows) or rows[0].get('type') != 'idle' or rows[0].get('outcome') != 'succeeded':
        raise ValueError('ecc-native-command-not-succeeded')
    row = next((r for r in rows if r.get('type') == 'assistant'), None)
    provider, _, identifier = model.partition('/')
    identity = row.get('model', {}) if row else {}
    if not row or row.get('agent') != agent or not isinstance(identity, dict) or identity.get('providerID') != provider or identity.get('id') != identifier or row.get('finish') != 'stop':
        raise ValueError('ecc-native-command-identity')
    content = row.get('content')
    if not isinstance(content, list) or any(not isinstance(p, dict) for p in content):
        raise ValueError('ecc-native-command-content')
    texts = [p['text'] for p in content if p.get('type') == 'text' and isinstance(p.get('text'), str)]
    return b''.join((json.dumps({'type': 'text', 'part': {'text': t}})+'\n').encode() for t in texts)

"""Native V2 command driver: one private loopback server and one session.

Use the installed CLI as an API client; the agent image needs no extra runtime.
The controller receives only a bounded final assistant response from that session.
"""
from __future__ import annotations

import json
import secrets
import shlex
from collections import Counter
from typing import Any

from .operational_limits import setting
from .v2_failure_detail import CommandOutcomeError, agent_output_diagnostic
from .v2_ledger import digest
from .v2_session_audit import active_empty, terminal_succeeded

RESULT = '/tmp/r1221-command-messages.json'
SAMPLE = '/tmp/r1221-command-sample'
MAX_FIXTURE_SAMPLES = 60
CONTROLLER_TASK = 'pipeline-task'


def register_task(cfg: str, agent: str) -> str:
    """Pass a plain task through the same native session API as ECC.

    This is controller-local, not an ECC catalogue command. Preserve the
    selected agent, model, permissions and guard; no new tools or policies.
    """
    row = json.loads(cfg)
    if row.get('default_agent') != agent or agent not in row['agents']:
        raise ValueError('native-task-agent-profile')
    if row.get('commands', {}) != {}:
        raise ValueError('native-task-command-conflict')
    row['commands'] = {CONTROLLER_TASK: {
        'description': 'Controller task',
        'template': '$ARGUMENTS',
        'agent': agent,
    }}
    return json.dumps(row, sort_keys=True)


def _root_ledger_matches(rows: list[dict[str, Any]], ledger: list[dict[str, Any]]) -> bool:
    """Match root text and tools with completed host attempts.

    Title requests are excluded only by the existing exact title protocol
    fingerprint; the independent reader must still attribute the title and
    reconcile every child/root event before any qualification can pass.
    """
    observed: Counter[str] = Counter()
    observed_tools: Counter[tuple[str, str, str]] = Counter()
    for row in rows:
        if row.get('type') != 'assistant':
            continue
        if (row.get('agent') != 'pipeline-orchestrator'
                or row['model']['providerID'] != 'pipeline-budget'
                or row['model']['id'] != 'orchestrator'):
            return False
        parts = row['content']
        text = ''.join(part['text'] for part in parts if part['type'] == 'text')
        observed[digest(text)] += 1
        for part in parts:
            if part['type'] == 'tool':
                observed_tools[(part['id'], part['name'], digest(part['state']['input']))] += 1
    requests: dict[str, dict[str, Any]] = {}
    completed: set[str] = set()
    witnessed: Counter[str] = Counter()
    witnessed_tools: Counter[tuple[str, str, str]] = Counter()
    for event in ledger:
        rid = event['id']
        if event['event'] == 'request':
            if rid in requests:
                return False
            requests[rid] = event
            continue
        if (event['event'] != 'result' or rid not in requests or rid in completed
                or event.get('status') != 'ok'):
            return False
        completed.add(rid)
        request = requests[rid]
        if request['alias'] != 'orchestrator':
            continue
        tools = event['tools']
        if request.get('has_tools') is False and request.get('title_prompt_sha256') and not tools:
            continue
        witnessed[event['text_sha256']] += 1
        for tool in tools:
            witnessed_tools[(tool['id'], tool['name'], tool['arguments_sha256'])] += 1
    return (bool(observed) and set(requests) == completed and observed == witnessed
            and observed_tools == witnessed_tools and all(n == 1 for n in observed_tools.values()))


def fixture_command_observation(raw: bytes, active: bytes, expected: str, *,
                                ledger: list[dict[str, Any]] | None = None) -> tuple[bool, dict[str, Any]]:
    """Observe only fixed predicates; the independent store/ledger audit remains mandatory."""
    checks = {'active_empty': False, 'terminal': False, 'notification': False, 'final_response': False}
    if ledger is not None:
        checks.update(marker_match=False, ledger_match=False, post_notification=False)
    rows: Any = None
    try:
        rows = json.loads(raw)['data']
        checks['active_empty'] = active_empty(json.loads(active))
        checks['terminal'] = terminal_succeeded(rows, allow_notification=True)
        checks['notification'] = isinstance(rows, list) and any(
            isinstance(row, dict) and row.get('type') == 'synthetic' for row in rows)
        if checks['terminal']:
            events = text_events(raw, 'pipeline-orchestrator', 'pipeline-budget/orchestrator')
            final = ''.join(json.loads(line)['part']['text'] for line in events.splitlines())
            checks['final_response'] = final == expected
            if ledger is not None:
                checks['marker_match'] = final == expected
                checks['ledger_match'] = _root_ledger_matches(rows, ledger)
                # The newest assistant must be newer than the completed note
                # when the fixture supplied an ordinary, non-marker response.
                # The independent audit still checks the notification's child,
                # exact tool identities, title and full ledger reconciliation.
                types = [row['type'] for row in rows]
                checks['post_notification'] = ('synthetic' in types
                                               and types.index('assistant') < types.index('synthetic'))
                checks['final_response'] = (bool(final) and checks['ledger_match']
                                            and (checks['marker_match'] or checks['post_notification']))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        checks['final_response'] = False
    ready = all(checks[key] for key in ('active_empty', 'terminal', 'notification', 'final_response'))
    return ready, {**command_diagnostic(rows), 'settlement_checks': checks}


def fixture_command_ready(raw: bytes, active: bytes, expected: str) -> bool:
    return fixture_command_observation(raw, active, expected)[0]


def _native_readiness(seconds: int) -> str:
    # GET only, with the server's guard initially disarmed. Never expose
    # raw OpenCode logs: they may contain credentials or repository data.
    return r'''proof=/tmp/r1221-native-http.jsonl
boot_end=$(($(date +%s)+READY_SECONDS))
ready=0
while [ "$(date +%s)" -lt "$boot_end" ]; do
    kill -0 "$pid" 2>/dev/null || break
    if { [ -e "$proof" ] || [ -L "$proof" ]; } &&
       { [ ! -f "$proof" ] || [ -L "$proof" ] ||
         { [ -s "$proof" ] && [ "$(cat "$proof")" != '{"event":"setup"}' ]; }; }; then
        echo native-command-guard-proof >&2
        exit 70
    fi
    # Bounded metadata request against this very server (no standalone).
    if timeout 10 /usr/local/bin/opencode api --server http://127.0.0.1:49374 GET /api/model >/tmp/r1221-command-ready.log 2>&1; then
        if [ -f "$proof" ] && [ ! -L "$proof" ] &&
           [ "$(cat "$proof")" = '{"event":"setup"}' ] && kill -0 "$pid" 2>/dev/null; then
            ready=1
            break
        fi
        # A successful API with missing guard evidence is not admission.
        echo native-command-guard-proof >&2
        exit 70
    fi
    sleep 1
done
if [ "$ready" != 1 ]; then
    echo native-command-server-startup >&2
    # Fixed categories only. No log contents or values are transmitted.
    for category in native-guard-log-open native-guard-options native-guard-model native-guard-session-hooks native-guard-tool-hook native-guard-report; do
        if grep -Fq "$category" /tmp/r1221-command-server.log /tmp/r1221-command-ready.log 2>/dev/null; then
            printf '%s\n' "$category" >&2
        fi
    done
    if grep -Eiq 'models\.opencode\.ai|models\.dev|catalog' /tmp/r1221-command-server.log /tmp/r1221-command-ready.log 2>/dev/null; then echo native-preflight-catalog >&2; fi
    if grep -Eiq 'ECONNRESET|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ETIMEDOUT|fetch failed|network error|timeout' /tmp/r1221-command-server.log /tmp/r1221-command-ready.log 2>/dev/null; then echo native-preflight-network >&2; fi
    if grep -Eiq 'unauthorized|authentication failed|HTTP.?401|HTTP.?403|invalid api key' /tmp/r1221-command-server.log /tmp/r1221-command-ready.log 2>/dev/null; then echo native-preflight-auth >&2; fi
    if grep -Eiq 'configinvaliderror|configvalidationerror|EACCES|EROFS|permission denied|certificate verify|SQLITE|ENOSPC' /tmp/r1221-command-server.log /tmp/r1221-command-ready.log 2>/dev/null; then echo native-preflight-config >&2; fi
    exit 70
fi
# Recheck proof immediately before arming. No preflight file is deleted;
# evidence and budget belong to the same live server process.
[ -f "$proof" ] && [ ! -L "$proof" ] && [ "$(cat "$proof")" = '{"event":"setup"}' ] &&
    kill -0 "$pid" 2>/dev/null || { echo native-command-guard-proof >&2; exit 70; }
(umask 077; set -C; printf '%s' 1 > /tmp/r1221-preflight-attempt; printf '%s' ready > /tmp/r1221-native-armed)
'''.replace('READY_SECONDS', str(seconds))


def launcher(prompt: str, agent: str, model: str, command: str, *, settle_fixture: bool = False, native_guard_gate: bool = False) -> str:
    provider, _, identifier = model.partition('/')
    def arg(value: dict[str, object]) -> str:
        return shlex.quote(json.dumps(value, ensure_ascii=False))
    script = r'''(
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
'''
    if command == CONTROLLER_TASK:
        script = script.replace('ECC native command', 'Controller task', 1)
    if native_guard_gate:
        if settle_fixture or provider not in ('opencode', 'openrouter'):
            raise ValueError('native-command-gate-profile')
        # One server, one guard proof, one session. Never start a separate
        # standalone runtime, and never allow inference before the proof.
        script = script.replace(
            '/usr/local/bin/opencode serve',
            'export PIPELINE_NATIVE_REQUIRE_ARM=1\n'
            '[ ! -e /tmp/r1221-native-armed ] && [ ! -L /tmp/r1221-native-armed ] && '
            '[ ! -e /tmp/r1221-native-http.jsonl ] && [ ! -L /tmp/r1221-native-http.jsonl ] '
            '|| { echo native-command-guard-proof >&2; exit 70; }\n'
            '/usr/local/bin/opencode serve', 1)
        old = script[script.index('ready=0\n'):script.index('api session.create')]
        gate = _native_readiness(setting('v2_native_provider.command_ready_seconds', 60))
        script = script.replace(old, gate, 1)
    if not settle_fixture:
        return script + r'''api GET "/api/session/$sid/message?limit=20" >''' + RESULT + '\n)'
    return script + r'''
# Keep the same server alive while the trusted host observes completion.
# Only metadata reads follow the initial wait: never resubmit the command.
for i in $(seq 1 ''' + str(MAX_FIXTURE_SAMPLES) + r'''); do
    sample=''' + SAMPLE + r'''-$i
    api GET "/api/session/$sid/message?limit=20" >"$sample.messages"
    api GET /api/session/active >"$sample.active"
    touch "$sample.ready"
    while [ ! -f "$sample.accept" ] && [ ! -f "$sample.retry" ]; do
        sleep 0.25
    done
    if [ -f "$sample.accept" ]; then
        mv "$sample.messages" ''' + RESULT + r'''
        exit 0
    fi
    rm -f "$sample.messages" "$sample.active" "$sample.ready" "$sample.retry"
    sleep 0.25
done
echo ecc-native-command-settlement >&2
exit 73
)'''


def command_diagnostic(rows: Any) -> dict[str, Any]:
    """Summarize terminal shape; never emit messages, identifiers or error text."""
    items = rows if isinstance(rows, list) else []
    first = items[0] if items and isinstance(items[0], dict) else {}
    valid = [row for row in items if isinstance(row, dict)]
    assistants = [row for row in valid if row.get('type') == 'assistant']

    def label(value: Any, allowed: tuple[str, ...]) -> str:
        if value is None:
            return 'missing'
        return value if isinstance(value, str) and value in allowed else 'other'

    errors = [row.get('error') for row in valid if row.get('error') is not None]
    categories = agent_output_diagnostic(json.dumps(errors).encode())['categories']
    return {'row_count': len(items),
            'first_type': label(first.get('type'), ('idle', 'assistant', 'user', 'synthetic', 'error')),
            'first_outcome': label(first.get('outcome'), ('succeeded', 'failed', 'cancelled', 'aborted', 'interrupted', 'pending', 'running')),
            'assistant_count': len(assistants), 'idle_count': sum(row.get('type') == 'idle' for row in valid),
            'error_count': len(errors), 'error_categories': categories,
            'assistant_finish': label(assistants[0].get('finish') if assistants else None,
                                      ('stop', 'tool-calls', 'length', 'error'))}


def text_events(raw: bytes, agent: str, model: str) -> bytes:
    page = json.loads(raw)
    raw_rows: Any = page.get('data') if isinstance(page, dict) else None
    rows = raw_rows if isinstance(raw_rows, list) else []
    if not terminal_succeeded(rows, allow_notification=agent == 'pipeline-orchestrator'):
        raise CommandOutcomeError(command_diagnostic(raw_rows))
    row = next((r for r in rows if isinstance(r, dict) and r.get('type') == 'assistant'), None)
    provider, _, identifier = model.partition('/')
    identity = row.get('model', {}) if row else {}
    if not row or row.get('agent') != agent or not isinstance(identity, dict) or identity.get('providerID') != provider or identity.get('id') != identifier or row.get('finish') != 'stop':
        raise ValueError('ecc-native-command-identity')
    content = row.get('content')
    if not isinstance(content, list) or any(not isinstance(p, dict) for p in content):
        raise ValueError('ecc-native-command-content')
    texts = [p['text'] for p in content if p.get('type') == 'text' and isinstance(p.get('text'), str)]
    return b''.join((json.dumps({'type': 'text', 'part': {'text': t}})+'\n').encode() for t in texts)

"""Separate network-disabled reader for the direct edit-only synthetic session.

The snapshot is untrusted and normalized without extracting it on the host.
The real agent image, not a Python substitute, reads the copied session store.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import secrets
import subprocess
import tarfile
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import urlencode

from .operational_limits import setting
from .v2_docker import DockerError, WorkVolume
from .v2_failure_detail import (
    AgentExit,
    SessionIdentityError,
    SessionReconciliationError,
    agent_output_diagnostic,
)
from .v2_ledger import digest
from .v2_output_guard import (
    MAX_ARCHIVE,
    MAX_ENTRIES,
    MAX_FILE,
    MAX_TOTAL,
    validate_archive,
)
from .v2_run_state import RunJournal
from .v2_session_audit import active_empty, collect_pages
from .v2_staging import scan_archive
from .v2_test_sandbox import failed

WAIT = r'''
mkdir -p /home/agent/data /home/agent/state /home/agent/config /home/agent/cache
set +e
/usr/local/bin/opencode run --standalone --agent "$3" --model "$4" --format json -- "$2"
rc=$?
set -e
printf '%s' "$rc" > /tmp/r10-cli-exit
while [ ! -f /tmp/r10-release ]; do sleep 1; done
exit "$rc"
'''
# A metadata-only native invocation verifies that the trusted plugin is loaded
# before starting any task. Its request hook refuses inference in preflight.
NATIVE_WAIT = WAIT.replace(
    '/usr/local/bin/opencode run --standalone --agent "$3" --model "$4" --format json -- "$2"\nrc=$?',
    r'''preflight_attempt=0
preflight_ok=0
preflight_log=$(mktemp /tmp/r1221-preflight.XXXXXX) || exit 70
while [ "$preflight_attempt" -lt "$PIPELINE_NATIVE_PREFLIGHT_ATTEMPTS" ]; do
    preflight_attempt=$((preflight_attempt+1))
    PIPELINE_NATIVE_PREFLIGHT=1 /usr/local/bin/opencode api --standalone GET /api/model >"$preflight_log" 2>&1
    rc=$?
    proof=/tmp/r1221-native-http.jsonl
    if [ "$rc" = 0 ]; then
        if [ ! -f "$proof" ]; then
            printf '%s\n' 'native-guard-setup evidence-missing' >&2
        elif [ -L "$proof" ] || [ "$(cat "$proof")" != '{"event":"setup"}' ]; then
            printf '%s\n' 'native-guard-setup evidence-invalid' >&2
        else
            preflight_ok=1
        fi
        break
    fi
    printf 'native-guard-setup preflight-exit=%s\n' "$rc" >&2
    # Emit only fixed categories, never the raw metadata command output.
    for category in native-guard-log-open native-guard-options native-guard-model native-guard-session-hooks native-guard-tool-hook native-guard-report; do
        if grep -Fq "$category" "$preflight_log"; then printf '%s\n' "$category" >&2; fi
    done
    if grep -Eiq 'ECONNRESET|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ETIMEDOUT|fetch failed|network error|socket hang up' "$preflight_log"; then
        printf '%s\n' native-preflight-network >&2
    fi
    if grep -Eiq 'configinvaliderror|configvalidationerror|invalid configuration|permission denied|EACCES|EROFS|certificate verify|native-guard-options|native-guard-log-open' "$preflight_log"; then
        printf '%s\n' native-preflight-config >&2
        break
    fi
    if grep -Eiq 'models\.opencode\.ai|models\.dev|catalog' "$preflight_log"; then printf '%s\n' native-preflight-catalog >&2; fi
    if grep -Eiq 'unauthorized|authentication failed|HTTP.?401|HTTP.?403|invalid api key' "$preflight_log"; then printf '%s\n' native-preflight-auth >&2; fi
    # Never replay a denied guard, inference or malformed evidence.
    # The API metadata operation ran without a task; the preflight hook forbids inference.
    if { [ -e "$proof" ] || [ -L "$proof" ]; } && { [ ! -f "$proof" ] || [ -L "$proof" ] || { [ -s "$proof" ] && [ "$(cat "$proof")" != '{"event":"setup"}' ]; }; }; then
        printf '%s\n' 'native-guard-setup evidence-invalid' >&2
        break
    fi
    if [ "$preflight_attempt" -ge "$PIPELINE_NATIVE_PREFLIGHT_ATTEMPTS" ]; then break; fi
    # Only empty/setup-only metadata evidence is removed. The next process
    # must load the same trusted guard and produce a fresh exclusive setup event.
    rm -f "$proof" /tmp/r107-ecc-events.jsonl || break
    sleep "$PIPELINE_NATIVE_PREFLIGHT_RETRY_DELAY"
done
rm -f "$preflight_log"
if [ "$preflight_ok" = 1 ] &&
    printf '%s' "$preflight_attempt" > /tmp/r1221-preflight-attempt &&
    rm -f /tmp/r1221-native-http.jsonl /tmp/r107-ecc-events.jsonl; then
    (umask 022; /usr/local/bin/opencode run --standalone --agent "$3" --model "$4" --format json -- "$2")
    rc=$?
else
    rc=70
fi''')
READ_STORE = r'''set -eu
mkdir -p /home/agent/data /home/agent/state
[ ! -d /work/data ] || cp -R /work/data/. /home/agent/data/
[ ! -d /work/state ] || cp -R /work/state/. /home/agent/state/
touch /tmp/r10-reader-ready
while [ ! -f /tmp/r10-reader-release ]; do sleep 1; done
'''


def normalize_snapshot(raw: bytes, forbidden: tuple[bytes, ...]) -> bytes:
    if len(raw) > MAX_ARCHIVE or not raw or len(raw) % 512 or any(v and v in raw for v in forbidden):
        raise ValueError('snapshot-content-or-size')
    result = io.BytesIO()
    seen: set[str] = set()
    total = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as src, tarfile.open(fileobj=result, mode='w:', format=tarfile.USTAR_FORMAT) as dst:
        for m in src:
            name = m.name
            if (name in seen or len(seen) >= MAX_ENTRIES or name.split('/')[0] not in ('data', 'state')
                    or not (m.isfile() or m.isdir()) or m.linkname or m.issparse() or m.pax_headers
                    or m.size < 0 or m.size > MAX_FILE or m.mode & 0o7000):
                raise ValueError('snapshot-entry')
            seen.add(name)
            total += m.size
            if total > MAX_TOTAL:
                raise ValueError('snapshot-total')
            entry = tarfile.TarInfo(name)
            entry.mode = 0o700 if m.isdir() else 0o644
            entry.type, entry.size = m.type, m.size
            dst.addfile(entry, src.extractfile(m) if m.isfile() else None)
        if len(raw) - src.offset < 1024 or any(raw[src.offset:]):
            raise ValueError('snapshot-trailer')
    normalized = result.getvalue()
    entries = validate_archive(normalized)
    if not any(e.data is not None and e.name.startswith('data/') for e in entries):
        raise ValueError('snapshot-empty')
    return normalized


def direct_reconcile(sessions: list[dict[str, Any]], messages: list[dict[str, Any]], active: Any,
                     evidence: dict[str, Any], *, agent: str = 'pipeline-edit', model: str = 'developer', real_prompt: str | None = None,
                     read_only_text: str | None = None, cycle_stage: str | None = None) -> dict[str, Any]:
    if read_only_text is not None:
        from .v2_external_roles import role_spec
        spec = role_spec(model)
        if cycle_stage is not None:
            from .v2_live_cycle import stage_spec

            stage = stage_spec(cycle_stage)
            if stage.role != model or stage.expected is None:
                raise ValueError('external-role-evidence')
            expected = (stage.agent, stage.prompt, stage.expected)
        else:
            expected = (spec.agent, spec.prompt, spec.expected)
        if (agent, real_prompt, read_only_text) != expected:
            raise ValueError('external-role-evidence')
        request_rows = [r for r in evidence['ledger'] if r.get('event') == 'request']
        result_rows = [r for r in evidence['ledger'] if r.get('event') == 'result']
        if (not request_rows or any(r.get('alias') != model for r in request_rows)
                or len(request_rows) != len(result_rows)
                or len({r['id'] for r in request_rows}) != len(request_rows)
                or {r['id'] for r in request_rows} != {r['id'] for r in result_rows}):
            raise ValueError('external-role-evidence')
    if len(sessions) != 1 or not active_empty(active):
        raise ValueError('direct-session-inventory')
    session = sessions[0]
    def identity(row: dict[str, Any]) -> bool:
        value = row.get('model')
        return (row.get('agent') == agent and isinstance(value, dict)
                and value.get('id') == model and value.get('providerID') == 'pipeline-budget')
    session_model = session.get('model')
    checks = {'root': 'parentID' not in session, 'agent': session.get('agent') == agent,
              'model': isinstance(session_model, dict) and session_model.get('id') == model,
              'provider': isinstance(session_model, dict) and session_model.get('providerID') == 'pipeline-budget',
              'session_succeeded': session.get('outcome') == 'succeeded',
              'idle_first': bool(messages and messages[0].get('type') == 'idle'),
              'idle_succeeded': bool(messages and messages[0].get('outcome') == 'succeeded')}
    if not all(checks.values()):
        raise SessionIdentityError(checks)
    calls: Counter[tuple[str, str, str]] = Counter()
    texts: Counter[str] = Counter()
    for row in messages:
        if row.get('type') == 'synthetic':
            raise ValueError('unexpected-subagent')
        if row.get('type') != 'assistant':
            continue
        if not identity(row):
            raise ValueError('direct-assistant-identity')
        texts[digest(''.join(p['text'] for p in row['content'] if p['type'] == 'text'))] += 1
        for part in row['content']:
            if part['type'] == 'tool':
                args = part['state']['input']
                if read_only_text is not None and (not isinstance(args, dict) or args.get('path') != '/work/canary.txt'):
                    raise ValueError('external-role-tool-path')
                calls[(part['id'], part['name'], digest(args))] += 1
    expected_calls: Counter[tuple[str, str, str]] = Counter()
    expected_texts: Counter[str] = Counter()
    for row in evidence['ledger']:
        if row['event'] == 'result':
            if row['status'] != 'ok':
                raise ValueError('direct-ledger-result')
            expected_texts[row['text_sha256']] += 1
            for tool in row['tools']:
                expected_calls[(tool['id'], tool['name'], tool['arguments_sha256'])] += 1
    if calls != expected_calls or texts - expected_texts:
        raise ValueError('direct-ledger-mismatch')
    extra = expected_texts - texts
    if real_prompt is None:
        if len(calls) != 1 or sum(calls.values()) != 1:
            raise ValueError('direct-ledger-mismatch')
        if extra and (sum(extra.values()) != 1 or extra[digest(session.get('title'))] != 1
                      or digest(session.get('title')) != evidence['fixture']['title_sha256']):
            raise ValueError('direct-unattributed-response')
    else:
        # Real runs may read several files and edit several times, but every
        # call must be independently observed, unique, and from the allowed set.
        required = 'read' if read_only_text is not None else 'edit'
        allowed = ('read',) if read_only_text is not None else ('read', 'edit')
        if (not calls or not any(k[1] == required for k in calls)
                or any(k[1] not in allowed or n != 1 for k, n in calls.items())
                or len({k[0] for k in calls}) != len(calls)):
            raise ValueError('direct-real-tool-inventory')
        if read_only_text is not None and texts[digest(read_only_text)] != 1:
            raise ValueError('external-role-result')
        if extra:
            title = digest(session.get('title'))
            if sum(extra.values()) != 1 or extra[title] != 1:
                raise ValueError('direct-unattributed-response')
            requests = {r['id']: r for r in evidence['ledger'] if r['event'] == 'request'}
            matches = [r for r in evidence['ledger'] if r['event'] == 'result'
                       and r.get('text_sha256') == title and not r.get('tools')
                       and requests.get(r['id'], {}).get('title_prompt_sha256') == digest(real_prompt)]
            if len(matches) != 1:
                raise ValueError('direct-unattributed-response')
    report: dict[str, Any] = {'status': 'PASS', 'sessions': 1, 'tools': sum(calls.values()),
                             'independent_reader': True,
                             'scope': 'copied-agent-store-and-trusted-gateway-ledger', 'qualified': False}
    if cycle_stage is not None:
        report['cycle_stage'] = cycle_stage
        if read_only_text is not None:
            report['model_result_sha256'] = digest(read_only_text)
    return report


class _NativeCreate(TypedDict, total=False):
    native_ip: bool | int


def agent_snapshot(volume: WorkVolume, image: str, network: str, cfg: str, prompt: str, token: str,
                   timeout: int, forbidden: tuple[bytes, ...], *, agent: str = 'pipeline-edit', model: str = 'pipeline-budget/developer', role: str = 'developer', ecc_observation: dict[str, Any] | None = None, native_calls: int | None = None, native_evidence: dict[str, Any] | None = None, parallel_slot: int | None = None, ecc_profile: str | None = None, ecc_disabled_hooks: str = "", native_command: str | None = None, external_readonly: bool = False, external_command_fixture: bool = False, external_cycle_stage: str | None = None, fixture_parent_marker: str | None = None, fixture_ledger: Callable[[], list[dict[str, Any]]] | None = None) -> tuple[int, bytes, bytes]:
    native = native_calls is not None
    from .v2_ecc_commands import names, roles
    permitted = (agent == 'pipeline-edit' and role == 'developer') or (role == 'auditor' and agent in roles())
    if native and (not permitted or model.partition('/')[0] not in ('opencode','openrouter') or native_evidence is None):
        raise ValueError('agent-profile-not-allowed')
    if external_command_fixture:
        from scripts.v2_external_ecc import validate_profile

        if (native or external_readonly or ecc_observation is not None or native_command is None
                or agent != 'pipeline-orchestrator' or model != 'pipeline-budget/orchestrator'):
            raise ValueError('external-ecc-command-profile')
        validate_profile(json.loads(cfg), native_command, prompt, role)
        if (fixture_parent_marker is None or not re.fullmatch(r'V2_PARENT_RESULT_[a-f0-9]{24}', fixture_parent_marker)
                or fixture_ledger is None):
            raise ValueError('external-ecc-command-profile')
    elif fixture_parent_marker is not None or fixture_ledger is not None:
        raise ValueError('external-ecc-command-profile')
    external_live_command = external_cycle_stage is not None and native_command is not None
    base_cfg = cfg
    if external_cycle_stage is not None:
        from .v2_live_cycle import stage_spec
        from .v2_live_ecc import base_profile, command_for, command_text
        from .v2_pilot_profile import edit_config

        stage_specification = stage_spec(external_cycle_stage)
        is_readonly = stage_specification.role != 'developer'
        if external_live_command:
            if native_command != command_for(external_cycle_stage):
                raise ValueError('external-cycle-agent-profile')
            command_text(cfg, external_cycle_stage)
            base_cfg = base_profile(external_cycle_stage)
        if (native or external_command_fixture
                or external_readonly != is_readonly or agent != stage_specification.agent
                or model != 'pipeline-budget/' + stage_specification.role
                or prompt != stage_specification.prompt or role != ('auditor' if is_readonly else 'developer')
                or (not is_readonly and base_cfg != json.dumps(edit_config({'OPENCODE_RUNTIME': 'v2'}), sort_keys=True))):
            raise ValueError('external-cycle-agent-profile')
    if external_readonly:
        from .v2_external_roles import role_config, role_spec
        alias = model.removeprefix('pipeline-budget/')
        spec = role_spec(alias)
        expected_prompt = spec.prompt
        if external_cycle_stage is not None:
            from .v2_live_cycle import stage_spec

            expected_prompt = stage_spec(external_cycle_stage).prompt
        if (native or role != 'auditor' or model != 'pipeline-budget/' + alias
                or agent != spec.agent or prompt != expected_prompt or base_cfg != role_config(alias)
                or ecc_observation is not None or (native_command is not None and not external_live_command)):
            raise ValueError('agent-profile-not-allowed')
    elif not native and (agent, model) not in (('pipeline-edit', 'pipeline-budget/developer'), ('pipeline-orchestrator', 'pipeline-budget/orchestrator')):
        raise ValueError('agent-profile-not-allowed')
    if native_command is not None and not (native or external_command_fixture or external_live_command):
        raise ValueError('ecc-native-command-not-registered')
    if role not in ('developer', 'auditor') or (agent == 'pipeline-edit' and role != 'developer'):
        raise ValueError('agent-container-role')
    name = volume.name + '-agent'
    launcher = 'set -eu\nIFS= read -r PIPELINE_V2_GATEWAY_TOKEN\nexport PIPELINE_V2_GATEWAY_TOKEN\nexport OPENCODE_CONFIG_CONTENT="$1"\n' + WAIT
    if ecc_observation is not None:
        from .v2_ecc_hooks import configure, stage
        if agent != 'pipeline-edit' or role != 'developer' or ecc_observation:
            raise ValueError('ecc-hook-agent-profile')
        cfg = configure(cfg, **({'native': True} if native else {}))
        launcher = 'set -eu\n' + stage() + launcher
    shared_command_server = False
    session_command = native_command
    if native_calls is not None:
        import shlex

        from . import v2_native_provider as provider
        # Register ECC first, then the native guard; keep both trusted packages.
        cfg = provider.configure(cfg)
        shared_command_server = setting('v2_native_provider.command_startup_mode', 2) == 2
        if shared_command_server and native_command is None:
            from .v2_command_api import CONTROLLER_TASK, register_task
            cfg = register_task(cfg, agent)
            session_command = CONTROLLER_TASK
        launcher = 'set -eu\n' + (stage() + ('export ECC_HOOK_PROFILE='+ecc_profile+'\n' if ecc_profile in ('minimal','standard','strict') else '') + 'export ECC_DISABLED_HOOKS='+shlex.quote(ecc_disabled_hooks)+'\n' if ecc_observation is not None else '') + provider.stage(model, native_calls, timeout) + 'export OPENCODE_CONFIG_CONTENT="$1"\n' + (WAIT if shared_command_server else NATIVE_WAIT)
    if native_command is not None:
        if native_command not in names() or native_command not in json.loads(cfg).get('commands', {}):
            raise ValueError('ecc-native-command-not-registered')
    # Plain native tasks and ECC commands share the same guard/server lifecycle.
    # Only the original, explicitly requested ECC command is catalogue-checked.
    if session_command is not None:
        from .v2_command_api import launcher as command_launcher
        entry = '(umask 022; /usr/local/bin/opencode run --standalone --agent "$3" --model "$4" --format json -- "$2")'
        if external_command_fixture or external_live_command or shared_command_server:
            entry = '/usr/local/bin/opencode run --standalone --agent "$3" --model "$4" --format json -- "$2"'
        if launcher.count(entry) != 1:
            raise ValueError('ecc-native-command-launcher-mismatch')
        launcher = launcher.replace(entry, command_launcher(prompt, agent, model, session_command,
                                                             settle_fixture=external_command_fixture, native_guard_gate=shared_command_server), 1)
    create_options: _NativeCreate = {'native_ip': parallel_slot or True} if native else {}
    volume.create(name, image, role, network, '/bin/sh', ['-c', launcher, 'r10-agent', cfg, prompt, agent, model, *([session_command] if session_command else [])], stdin=True, **create_options)
    docker = volume.docker
    deadline = time.monotonic() + timeout
    def collect_native(require_success: bool = False) -> dict[str, Any]:
        if native_calls is None:
            return {}
        try:
            raw = docker.command('exec', name, 'cat', provider.EVENTS, limit=2*1024**2, timeout=10)
            if any(v and v in raw for v in forbidden):
                raise ValueError('native-guard-evidence')
            return provider.diagnostic(raw, calls=native_calls, require_success=require_success)
        except Exception:
            if require_success:
                raise
            return {'available': False}
    sample_index = 1
    settlement_diagnostic: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(docker.result, 'start', '-ai', name, data=token.encode()+b'\n', timeout=timeout, limit=8*1024**2, merge_stderr=True)
        try:
            while time.monotonic() < deadline and not pending.done():
                try:
                    code, result = docker.result('exec', name, 'cat', '/tmp/r10-cli-exit',
                                                 timeout=min(10, max(.1, deadline-time.monotonic())))
                except subprocess.TimeoutExpired:
                    # A single slow Docker exec is not the run deadline.
                    continue
                if code == 0:
                    if not re.fullmatch(rb'(?:0|[1-9][0-9]{0,2})', result) or int(result) > 255:
                        raise ValueError('agent-exit-marker-invalid')
                    if result != b'0':
                        # The attached stream is still open until the launcher
                        # receives release. Capture its bounded output before rm.
                        reason = ('ecc-native-command-settlement'
                                  if fixture_parent_marker is not None and result == b'73' else 'agent-cli-exit')
                        exc = AgentExit(reason, int(result))
                        exc.command_diagnostic = settlement_diagnostic
                        if native:
                            exc.gateway_diagnostic = collect_native()
                        try:
                            docker.command('exec', name, 'touch', '/tmp/r10-release', timeout=5)
                            _, raw = pending.result(timeout=max(1, min(10, deadline-time.monotonic())))
                            exc.agent_diagnostic = agent_output_diagnostic(raw)
                        except Exception:
                            # Diagnostic collection must not replace the original failure.
                            exc.agent_diagnostic = {'output_received': False}
                        raise exc
                    break
                if fixture_parent_marker is not None:
                    from .v2_command_api import (
                        MAX_FIXTURE_SAMPLES,
                        SAMPLE,
                        fixture_command_observation,
                    )

                    if sample_index <= MAX_FIXTURE_SAMPLES:
                        sample = f'{SAMPLE}-{sample_index}'
                        code, _ = docker.result('exec', name, 'test', '-f', sample+'.ready', timeout=5)
                        if code == 0:
                            raw = docker.command('exec', name, 'cat', sample+'.messages', limit=8*1024**2, timeout=10)
                            active = docker.command('exec', name, 'cat', sample+'.active', limit=65536, timeout=10)
                            if any(v and (v in raw or v in active) for v in forbidden):
                                raise ValueError('reader-output-limit-or-token')
                            ready, settlement_diagnostic = fixture_command_observation(
                                raw, active, fixture_parent_marker, ledger=fixture_ledger() if fixture_ledger is not None else None)
                            docker.command('exec', name, 'touch', sample+('.accept' if ready else '.retry'), timeout=5)
                            sample_index = MAX_FIXTURE_SAMPLES + 1 if ready else sample_index + 1
                time.sleep(.25)
            else:
                if pending.done():
                    early_code, raw = pending.result()
                    exc = AgentExit('agent-process-exit' if early_code else 'agent-release-missing', early_code)
                    exc.command_diagnostic = settlement_diagnostic
                    exc.agent_diagnostic = agent_output_diagnostic(raw)
                    raise exc
                raise subprocess.TimeoutExpired('agent-snapshot', timeout)
            # Native operation uses real HTTP observations, ECC hooks and the
            # export/test guard, not the synthetic gateway/session reconciliation.
            if native:
                try:
                    if native_evidence is None:
                        raise ValueError('native-guard-evidence')
                    native_evidence.update(collect_native(require_success=True))
                    attempts = docker.command('exec', name, 'cat', '/tmp/r1221-preflight-attempt', limit=16, timeout=5)
                    if not re.fullmatch(rb'[1-5]', attempts):
                        raise ValueError('native-guard-evidence')
                    native_evidence['preflight_attempts'] = int(attempts)
                except Exception:
                    exc = AgentExit('native-guard-evidence', 0)
                    exc.gateway_diagnostic = collect_native()
                    raise exc from None
                first = b''
            else:
                first = docker.command('exec', name, '/bin/sh', '-c', 'cd /home/agent; tar -cf - data state', limit=MAX_ARCHIVE, timeout=30)
                second = docker.command('exec', name, '/bin/sh', '-c', 'cd /home/agent; tar -cf - data state', limit=MAX_ARCHIVE, timeout=30)
                first, second = normalize_snapshot(first, forbidden), normalize_snapshot(second, forbidden)
                if first != second:
                    raise ValueError('snapshot-mutated')
            if ecc_observation is not None:
                from .v2_ecc_hooks import EVENTS, observe
                if native:
                    try:
                        one = docker.command('exec', name, 'cat', EVENTS, limit=65536, timeout=10)
                        if any(v and v in one for v in forbidden):
                            raise ValueError('ecc-hook-secret-evidence')
                        from .v2_ecc_hooks import observe_native
                        ecc_observation.update(observe_native(one))
                    except (ValueError, RuntimeError, subprocess.SubprocessError):
                        ecc_observation.update(status='OBSERVED_INCOMPLETE')
                else:
                    one = docker.command('exec', name, 'cat', EVENTS, limit=65536, timeout=10)
                    two = docker.command('exec', name, 'cat', EVENTS, limit=65536, timeout=10)
                    if one != two or any(v and v in one for v in forbidden):
                        raise ValueError('ecc-hook-evidence-mutated')
                    ecc_observation.update(observe(one))
            command_output = None
            if session_command is not None:
                from .v2_command_api import RESULT, text_events
                messages = docker.command('exec', name, 'cat', RESULT, limit=8*1024**2, timeout=10)
                if any(v and v in messages for v in forbidden):
                    raise ValueError('ecc-native-command-secret-output')
                command_output = text_events(messages, agent, model)
            docker.command('exec', name, 'touch', '/tmp/r10-release')
            rc, raw = pending.result(timeout=max(1, deadline-time.monotonic()))
            if docker.stopped(name) != rc or rc:
                raise DockerError('agent-not-stopped')
            return rc, command_output if command_output is not None else raw, first
        finally:
            docker.remove(name)


def independent_read(volume: WorkVolume, image: str, cfg: str, snapshot: bytes, evidence: dict[str, Any],
                     scanner: Path, scanner_sha: str, forbidden: tuple[bytes, ...], *, native_phase: str | None = None, parent_only: bool = False, real_prompt: str | None = None,
                     external_role: str | None = None, expected_command_text: str | None = None,
                     cycle_stage: str | None = None,
                     delegation_check: Callable[[list[dict[str, Any]], dict[str, list[dict[str, Any]]], Any], dict[str, Any]] | None = None) -> dict[str, Any]:
    if delegation_check is not None and (native_phase not in ('tdd', 'code-review') or parent_only or external_role is not None or cycle_stage is not None):
        raise ValueError('issue-reader-delegation-scope')
    if cycle_stage is not None:
        from .v2_live_cycle import stage_spec

        stage = stage_spec(cycle_stage)
        if expected_command_text is not None:
            from .v2_live_ecc import command_text

            if expected_command_text != command_text(cfg, cycle_stage):
                raise ValueError('external-cycle-reader')
        if (native_phase is not None or parent_only
                or real_prompt != stage.prompt or external_role != (stage.role if stage.expected is not None else None)):
            raise ValueError('external-cycle-reader')
    if expected_command_text is not None and cycle_stage is None and (native_phase is None or parent_only or external_role is not None):
        raise ValueError('external-ecc-command-reader')
    if external_role is not None and (native_phase is not None or parent_only):
        raise ValueError('external-role-reader')
    if scan_archive(snapshot, scanner, scanner_sha)['status'] != 'PASS':
        raise ValueError('snapshot-secret-scan')
    rid = secrets.token_hex(12)
    docker = volume.docker
    with RunJournal(volume.journal.root / rid, rid) as journal:
        try:
            reader = WorkVolume(docker, journal, volume.helper, volume.seccomp, snapshot)
            name = reader.name + '-reader'
            reader.create(name, image, 'reader', 'none', '/bin/sh', ['-c', READ_STORE])
            journal.transition('RUNNING')
            try:
                docker.command('start', name)
                for _ in range(40):
                    if docker.result('exec', name, 'test', '-f', '/tmp/r10-reader-ready', timeout=3)[0] == 0:
                        break
                    time.sleep(.25)
                else:
                    raise ValueError('reader-not-ready')
                total = 0
                def get(route: str) -> Any:
                    nonlocal total
                    raw = docker.command('exec', name, '/bin/sh', '-c', 'export OPENCODE_CONFIG_CONTENT="$1"; export PIPELINE_V2_GATEWAY_TOKEN=offline-reader-placeholder; exec opencode api --standalone GET "$2"', 'reader', cfg, route, limit=8*1024**2, timeout=15)
                    total += len(raw)
                    if total > 8*1024**2 or any(v and v in raw for v in forbidden):
                        raise ValueError('reader-output-limit-or-token')
                    return json.loads(raw)
                def pages(route: str) -> list[dict[str, Any]]:
                    return collect_pages(lambda cursor: get(route+'?'+urlencode({'limit':20, **({'cursor':cursor} if cursor is not None else {})})))
                sessions = pages('/api/session')
                count = 2 if native_phase is not None and not parent_only else 1
                if len(sessions) != count or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', s['id']) for s in sessions):
                    raise ValueError('reader-session-id')
                messages = {}
                for session in sessions:
                    route = '/api/session/' + session['id']
                    if get(route).get('data') != session:
                        raise ValueError('reader-detail')
                    messages[session['id']] = pages(route+'/message')
                active = get('/api/session/active')
                if count == 2:
                    from .v2_session_audit import reconcile
                    assert native_phase is not None
                    report = reconcile(sessions, messages, evidence['ledger'], active, phase=native_phase)
                    if report['consistent'] is not True:
                        raise SessionReconciliationError(report)
                    report.update(status='PASS', independent_reader=True, sessions=2)
                    if expected_command_text is not None:
                        from scripts.v2_external_ecc import command_witness

                        report['ecc_command'] = command_witness(sessions, messages, expected_command_text)
                elif external_role is not None:
                    from .v2_external_roles import role_spec
                    spec = role_spec(external_role)
                    expected = spec.expected
                    if cycle_stage is not None:
                        from .v2_live_cycle import stage_spec

                        cycle_expected = stage_spec(cycle_stage).expected
                        if cycle_expected is None:
                            raise ValueError('external-cycle-reader')
                        expected = cycle_expected
                    report = direct_reconcile(sessions, messages[sessions[0]['id']], active, evidence,
                                              agent=spec.agent, model=external_role, real_prompt=real_prompt,
                                              read_only_text=expected, cycle_stage=cycle_stage)
                else:
                    report = direct_reconcile(sessions, messages[sessions[0]['id']], active, evidence,
                                              agent='pipeline-orchestrator' if parent_only else 'pipeline-edit',
                                              model='orchestrator' if parent_only else 'developer', real_prompt=real_prompt,
                                              cycle_stage=cycle_stage)
                if cycle_stage is not None and expected_command_text is not None:
                    from scripts.v2_external_ecc import command_witness

                    from .v2_live_ecc import command_for

                    report['ecc_command'] = command_witness(sessions, messages, expected_command_text)
                    report['ecc_command']['name'] = command_for(cycle_stage)
                docker.command('exec', name, 'touch', '/tmp/r10-reader-release')
                docker.command('wait', name, timeout=15)
                if docker.stopped(name) != 0:
                    raise ValueError('reader-exit')
            finally:
                docker.remove(name)
            journal.transition('EXITED')
            journal.transition('EXPORTING')
            if delegation_check is not None:
                # Complete pages come only from the stopped, network-disabled reader.
                report['issue_export'] = delegation_check(sessions, messages, active)
                if report['issue_export'].get('status') != 'CANDIDATE_EVIDENCE_PASS':
                    raise ValueError('issue-reader-export-unverified')
            journal.transition('VERIFIED', evidence_sha256=hashlib.sha256(snapshot).hexdigest())
            reader.remove_verified()
            return report
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            failed(journal)
            raise

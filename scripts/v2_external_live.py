"""Opt-in LIVE synthetic native OpenCode/ECC test on a dedicated Linux Docker host.

Only a public canary is staged. A loopback external gateway must already be
configured by the operator. No GitLab access, repository checkout or publication.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import secrets
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

from opencode_pipeline.v2_budget import Budget, Limits
from opencode_pipeline.v2_confinement import seccomp_digest
from opencode_pipeline.v2_contract import parse_json
from opencode_pipeline.v2_direct_sessions import agent_snapshot, independent_read
from opencode_pipeline.v2_docker import Docker, WorkVolume
from opencode_pipeline.v2_ecc_hooks import reconcile
from opencode_pipeline.v2_external_gateway import (
    GATEWAYS,
    PORTS,
    PUBLIC_ERROR_CLASSES,
    ProbeQuota,
    Reply,
    Route,
    Transport,
    catalog,
    native_call_limit,
    request,
    retry_after_seconds,
)
from opencode_pipeline.v2_external_handoff import Handoff
from opencode_pipeline.v2_external_live import (
    CANARY_ALIASES,
    CANARY_PATH,
    GROQ_RELAY_SECONDS,
    GROQ_STAGE_SECONDS,
    GroqPacer,
    native_transport,
)
from opencode_pipeline.v2_external_roles import (
    readonly_gateway,
    role_config,
    role_spec,
)
from opencode_pipeline.v2_failure_detail import (
    AgentExit,
    agent_output_diagnostic,
    failure_detail,
    gateway_rows_diagnostic,
    safe_diagnostics,
    transport_diagnostic,
)
from opencode_pipeline.v2_ledger import Ledger
from opencode_pipeline.v2_live_cycle import Campaign, check_route, verify_archive
from opencode_pipeline.v2_live_ecc import command_for, command_profile, command_text
from opencode_pipeline.v2_output_guard import inspect_export, validate_archive
from opencode_pipeline.v2_pilot_profile import edit_config
from opencode_pipeline.v2_real_provider import build_gateway
from opencode_pipeline.v2_recovery import durable
from opencode_pipeline.v2_run_state import RunJournal
from opencode_pipeline.v2_staging import scan_archive
from opencode_pipeline.v2_test_sandbox import failed, scan_output
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts import v2_actions_prepare as prep
from scripts import v2_github_live as hosted_live
from scripts import v2_qualified_runtime as qualified
from scripts.v2_r10_gateway import EditFixture, completion

PROMPT = ('Synthetic public test. The file /work/canary.txt contains exactly red. '
          'Use the edit tool on that file to replace red with green. Then stop.')
# Relay has a single Unix-socket destination and no external network. It has
# no key and no writable mounts. Each TCP connection is closed on bounded EOF.
RELAY = r'''
import socket,socketserver,selectors,time
class Handler(socketserver.BaseRequestHandler):
 def handle(self):
  with socket.socket(socket.AF_UNIX) as upstream, selectors.DefaultSelector() as sel:
   upstream.settimeout(5); upstream.connect('/relay.sock')
   self.request.settimeout(10); upstream.settimeout(10)
   sel.register(self.request,selectors.EVENT_READ,upstream)
   sel.register(upstream,selectors.EVENT_READ,self.request)
   deadline=time.monotonic()+120; total=0
   while sel.get_map() and time.monotonic()<deadline:
    ready=sel.select(max(0,deadline-time.monotonic()))
    if not ready: break
    for item,_ in ready:
     data=item.fileobj.recv(65536)
     if not data:
      sel.unregister(item.fileobj)
      try:item.data.shutdown(socket.SHUT_WR)
      except OSError:pass
     else:
      total+=len(data)
      if total>10000000:return
      item.data.sendall(data)
class Server(socketserver.ThreadingTCPServer):
 daemon_threads=True
 def handle_error(self,*args):pass
with Server(('0.0.0.0',8080),Handler) as s:s.serve_forever()
'''


class Quiet(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def get_stderr(self) -> io.StringIO:
        return io.StringIO()


class UnixServer(WSGIServer):
    address_family = socket.AF_UNIX

    def __init__(self, address: str, handler: type[WSGIRequestHandler]) -> None:
        # WSGIServer inherits TCPServer's tuple-only type stub, but the
        # runtime accepts a Unix socket path when address_family is AF_UNIX.
        super().__init__(address, handler)  # type: ignore[arg-type]

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = 'localhost', 0
        self.setup_environ()

    def get_request(self) -> tuple[socket.socket, Any]:
        conn, _ = self.socket.accept()
        conn.settimeout(10)
        return conn, ('local', 0)

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass


def fixture_transport(route: Route) -> Transport:
    fixture = EditFixture()

    def send(selected: Route, key: str, body: dict[str, Any] | None) -> Reply:
        if selected != route or key != 'synthetic-fixture-only':
            raise ValueError('external-fixture-route')
        if body is None:
            return Reply(200, {}, json.dumps({'data': [{'id': route.request_model}]}).encode())
        data = json.loads(fixture.reply({**body, 'model': 'developer', 'stream': False}))
        data['model'] = route.model
        headers = {'x-routed-via': route.identity, 'x-fallback-attempts': '0'}
        return Reply(200, headers, json.dumps(data).encode())

    return send


def readonly_fixture_transport(route: Route, role: str) -> Transport:
    spec = role_spec(role)
    call = {'id': 'call_' + secrets.token_hex(12), 'type': 'function',
            'function': {'name': 'read', 'arguments': json.dumps({'path': CANARY_PATH})}}
    issued = False

    def send(selected: Route, key: str, body: dict[str, Any] | None) -> Reply:
        nonlocal issued
        if selected != route or key != 'synthetic-fixture-only':
            raise ValueError('external-fixture-route')
        if body is None:
            return Reply(200, {}, json.dumps({'data': [{'id': route.request_model}]}).encode())
        if not body.get('tools'):
            raw = completion(route.model, False, 'Synthetic role qualification')
        elif {t['function']['name'] for t in body['tools']} != {'read'}:
            raise ValueError('external-fixture-role-tools')
        elif not issued:
            issued = True
            raw = completion(route.model, False, '', call)
        elif any(m.get('role') == 'tool' and m.get('tool_call_id') == call['id']
                 and 'green' in str(m.get('content')) for m in body['messages']):
            raw = completion(route.model, False, spec.expected)
        else:
            raise ValueError('external-fixture-read-not-replayed')
        return Reply(200, {'x-routed-via': route.identity, 'x-fallback-attempts': '0'}, raw)

    return send


def relay_start(docker: Docker, image: str, rid: str, seccomp: Path, path: Path, *, paced: bool = False) -> tuple[str, str]:
    network, name = 'pl2-' + rid + '-external-net', 'pl2-' + rid + '-external-relay'
    docker.command('network', 'create', '--internal', '--label', 'pl2.run=' + rid, network)
    try:
        net = docker.inspect('network', 'inspect', network)
        if net.get('Internal') is not True or net.get('Containers') or net.get('EnableIPv6'):
            raise ValueError('external-relay-network')
        docker.command('create', '--name', name, '--label', 'pl2.run=' + rid, '--pull', 'never',
                       '--network', network, '--network-alias', 'pipeline-budget', '--read-only', '--init',
                       '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
                       '--security-opt', 'seccomp=' + str(seccomp), '--ipc', 'none', '--user', '1000:1000',
                       '--pids-limit', '64', '--memory', '256m', '--memory-swap', '256m', '--cpus', '1',
                       '--log-driver', 'none', '--mount', f'type=bind,src={path},dst=/relay.sock,readonly',
                       '--entrypoint', 'python3', image, '-c',
                       RELAY.replace('time.monotonic()+120', f'time.monotonic()+{GROQ_RELAY_SECONDS}') if paced else RELAY)
        row = docker.inspect('inspect', name)
        host = row['HostConfig']
        opts = host.get('SecurityOpt') or []
        profiles = [value[8:] for value in opts if value.startswith('seccomp=')]
        if (len(profiles) != 1 or len(opts) != 2
                or not any(value in ('no-new-privileges', 'no-new-privileges:true') for value in opts)
                or seccomp_digest(json.loads(profiles[0])) != seccomp_digest(json.loads(seccomp.read_text()))):
            raise ValueError('external-relay-seccomp')
        mounts = row['Mounts']
        if (row['Image'] != image or row['Config']['User'] != '1000:1000' or host['Privileged']
                or host['ReadonlyRootfs'] is not True or host['CapDrop'] != ['ALL'] or host.get('CapAdd')
                or host.get('PortBindings') or host.get('Devices') or host.get('DeviceRequests')
                or host.get('PublishAllPorts') or host.get('VolumesFrom')
                or (host.get('LogConfig') or {}).get('Type') != 'none'
                or host.get('PidMode') not in ('', 'private')
                or host['NetworkMode'] != network or set(row['NetworkSettings']['Networks']) != {network}
                or len(mounts) != 1 or mounts[0].get('Source') != str(path)
                or mounts[0].get('Destination') != '/relay.sock' or mounts[0].get('RW') is not False):
            raise ValueError('external-relay-attestation')
        docker.command('start', name)
        # Check only the local relay listener; no upstream call.
        for _ in range(10):
            code, _raw = docker.result('exec', name, 'python3', '-c',
                                      "import socket; socket.create_connection(('127.0.0.1',8080),1).close()", timeout=3)
            if code == 0:
                return network, name
            time.sleep(.2)
        raise ValueError('external-relay-not-ready')
    except BaseException:
        relay_close(docker, network, name)
        raise


def relay_close(docker: Docker, network: str, name: str) -> None:
    if docker.result('inspect', name, timeout=10)[0] == 0:
        docker.remove(name)
    docker.command('network', 'rm', network, timeout=30)


# Never publish exception text: it may contain environment values or paths.
_RUNTIME_CODES = frozenset({
    'ambient-provider-or-docker-credentials', 'docker-not-local', 'inspect-shape',
    'image-identity-or-volumes', 'image-platform-or-identity', 'capture-limit',
    'historical-lock-pin-mismatch', 'historical-lock-evidence-mismatch',
    'historical-image-evidence-mismatch', 'historical-image-not-qualified', 'historical-registry-invalid',
    'scanner-identity', 'scanner-untrusted-mode', 'scanner-digest-mismatch',
    'scanner-report-missing-or-invalid', 'scanner-report-shape', 'scanner-verdict-mismatch',
    'gateway-ledger-directory', 'gateway-ledger-file', 'external-live-input-scan',
    'container-residual', 'unsupported-file-mode', 'root-alias',
} | qualified.ERRORS | {'docker-command-failed:' + op for op in ('context', 'pull', 'image', 'create', 'cp', 'inspect', 'rm')}
  | {prefix + role for prefix in ('historical-registry-image-mismatch-', 'historical-image-mismatch-')
     for role in ('agent', 'gateway', 'helper', 'test', 'ecc')})


def runtime_failure(exc: BaseException) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        return 'runtime-command-timeout'
    if isinstance(exc, FileNotFoundError):
        return 'runtime-file-or-executable-not-found'
    if isinstance(exc, PermissionError):
        return 'runtime-permission-denied'
    if isinstance(exc, OSError):
        return 'runtime-os-error'
    if isinstance(exc, subprocess.SubprocessError):
        return 'runtime-subprocess-error'
    code = str(exc)
    return code if code in _RUNTIME_CODES else 'runtime-error-unclassified'


def tool_path_classes(calls: Any) -> list[str]:
    """Classify without publishing the path, tool arguments or unknown names."""
    classes: list[str] = []
    if not isinstance(calls, list):
        return classes
    for call in calls[:16]:
        fn = call.get('function') if isinstance(call, dict) else None
        if not isinstance(fn, dict) or fn.get('name') not in ('read', 'edit'):
            classes.append('other-tool')
            continue
        raw = fn.get('arguments')
        try:
            args = parse_json(raw.encode()) if isinstance(raw, str) else None
        except (ValueError, RecursionError):
            args = None
        path = args.get('path') if isinstance(args, dict) else None
        if path == CANARY_PATH:
            category = 'canonical-canary'
        elif path in CANARY_ALIASES:
            category = 'relative-canary'
        elif isinstance(path, str):
            category = 'other-absolute' if path.startswith('/') else 'other-relative'
        else:
            category = 'missing-or-invalid'
        classes.append(category)
    return classes


def response_shape(route: Route, raw: bytes) -> dict[str, Any]:
    """Fixed fields only; never return the model's text, arguments or identifiers."""
    try:
        data = parse_json(raw)
    except (ValueError, RecursionError):
        return {'valid_json': False}
    if not isinstance(data, dict):
        return {'valid_json': True, 'object': False}
    shape: dict[str, Any] = {'valid_json': True, 'object': True,
        'error_present': bool(data.get('error')),
        'model_matches': data.get('model') in (route.model, route.identity),
        'id_is_string': isinstance(data.get('id'), str),
        'created_is_integer': type(data.get('created')) is int}
    usage = data.get('usage')
    shape['usage_present'] = isinstance(usage, dict)
    if isinstance(usage, dict):
        shape['tokens'] = {k: usage[k] for k in ('prompt_tokens', 'completion_tokens', 'total_tokens')
                           if type(usage.get(k)) is int and 0 <= usage[k] <= 10**9}
        shape['nonzero_cost'] = any(usage.get(k, 0) != 0 for k in ('cost', 'total_cost'))
    choices = data.get('choices')
    shape['single_choice'] = isinstance(choices, list) and len(choices) == 1
    if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
        choice = choices[0]
        reason = choice.get('finish_reason')
        shape['finish_reason'] = reason if reason in ('stop', 'tool_calls', 'length', 'content_filter', 'function_call') else 'other'
        message = choice.get('message')
        shape['assistant_message'] = isinstance(message, dict) and message.get('role') == 'assistant'
        if isinstance(message, dict):
            shape['tool_calls_present'] = bool(message.get('tool_calls'))
            if shape['tool_calls_present']:
                shape['tool_path_classes'] = tool_path_classes(message.get('tool_calls'))
    return shape


def observe_transport(send: Transport, events: list[dict[str, Any]]) -> Transport:
    """Observe the existing calls only; never store headers, payloads or secrets."""
    def observed(route: Route, key: str, body: dict[str, Any] | None) -> Reply:
        event: dict[str, Any] = {'kind': 'catalog' if body is None else 'completion'}
        # A bounded diagnostic must not alter or retry a request.
        if len(events) < 32:
            events.append(event)
        try:
            reply = send(route, key, body)
        except Exception as exc:
            event.update(transport_diagnostic(exc))
            raise
        if type(reply.status) is int and 100 <= reply.status <= 599:
            event['http_status'] = reply.status
        if body is not None and reply.status == 429 and route.gateway == 'freellmapi':
            delay = retry_after_seconds(reply.headers.get('retry-after'))
            if delay is not None:
                event['retry_after_seconds'] = delay
        if body is not None and reply.status == 400 and reply.error_class in PUBLIC_ERROR_CLASSES:
            choice = body.get('tool_choice')
            choice_kind = ('named' if isinstance(choice, dict) else choice
                           if choice in ('auto', 'none', 'required') else 'other' if choice is not None else 'absent')
            tools = body.get('tools')
            shape: dict[str, Any] = {'tool_choice': choice_kind, 'tool_count': min(len(tools), 1000) if isinstance(tools, list) else 0}
            tokens = body.get('max_tokens')
            if type(tokens) is int and 0 <= tokens <= 32768:
                shape['max_tokens'] = tokens
            event['error_class'] = reply.error_class
            event['request_shape'] = shape
        if body is not None and reply.status == 200:
            event['route_matches'] = reply.headers.get('x-routed-via') == route.identity
            event['fallback_reported'] = (reply.headers.get('x-fallback-attempts') not in (None, '0')
                                          or bool(reply.headers.get('x-fallback-trail')))
            event['response_shape'] = response_shape(route, reply.raw)
        return reply
    return observed


def reconcile_run_quota(quota: ProbeQuota, rid: str, route: Route, role: str,
                        rows: list[dict[str, Any]], budget: dict[str, Any]) -> dict[str, Any]:
    requests = [row for row in rows if row.get('event') == 'request']
    results = [row for row in rows if row.get('event') == 'result']
    ids = {row.get('id') for row in requests}
    calls = len(requests)
    if (not calls or len(rows) != calls * 2 or len(results) != calls or len(ids) != calls
            or None in ids or {row.get('id') for row in results} != ids
            or any(row.get('alias') != role or row.get('upstream_model') != route.request_model for row in requests)
            or any(row.get('status') != 'ok' for row in results)
            or budget.get('active') != 0 or budget.get('expired') is not False or budget.get('cancelled') is not True
            or budget.get('calls') != calls or budget.get('by_model') != {route.request_model: calls}
            or budget.get('by_role', {}).get(role) != calls or budget.get('ok_by_role', {}).get(role) != calls):
        raise ValueError('external-live-quota-reconciliation')
    return quota.seal_native_run(rid, route, role, calls)


def run(route: Route, key: str, out: Path, *, confirmed: bool, fixture: bool = False,
        pilot_role: str = 'developer', campaign_id: str | None = None,
        cycle_id: str | None = None, cycle_stage: str | None = None,
        native_ecc: bool = False, qualification: qualified.Qualification | None = None) -> dict[str, Any]:
    if native_ecc and (cycle_id is None or cycle_stage is None):
        raise ValueError('live-ecc-requires-cycle')
    if (cycle_id is None) != (cycle_stage is None) or (cycle_id is not None and campaign_id is not None):
        raise ValueError('live-cycle-arguments')
    hosted_cycle = cycle_id is not None and os.getenv('GITHUB_ACTIONS') == 'true'
    if cycle_id is not None and fixture:
        raise ValueError('live-cycle-trusted-host-required')
    if hosted_cycle:
        if not native_ecc:
            raise ValueError('github-live-native-ecc-required')
        hosted_live.require()
    if (cycle_id is not None) != (qualification is not None):
        raise ValueError('live-cycle-qualified-resources-required')
    rid = secrets.token_hex(12)
    cycle_spec = check_route(cycle_stage, rid, route) if cycle_stage is not None else None
    if cycle_spec is not None and cycle_spec.role != pilot_role:
        raise ValueError('live-cycle-role')
    if campaign_id is not None and (fixture or os.getenv('GITHUB_ACTIONS') == 'true'):
        raise ValueError('handoff-trusted-host-required')
    spec = role_spec(pilot_role) if pilot_role != 'developer' else None
    if spec is not None and (route.gateway != 'freellmapi' or (not fixture and not route.qualified_dispatch)):
        raise ValueError('external-role-route')
    if confirmed is not True or sys.platform != 'linux' or out.resolve() != out or out.exists():
        raise ValueError('external-live-authorization-or-host')
    os.umask(0o077)
    out.mkdir(mode=0o700)
    report: dict[str, Any] = {'schema': 'v2-external-native-pilot/1', 'status': 'BLOCKED', 'gateway': route.gateway,
        'route': route.identity, 'pilot_role': pilot_role, 'synthetic': True, 'pilot_only': True, 'production_ready': False,
        'live_admission': False, 'free_proven': False, 'upstream_attempts_proven': False, 'published': False,
        'transport_mode': 'FIXTURE' if fixture else 'LIVE_SYNTHETIC'}
    if spec is not None:
        report.update(ecc_agent=spec.agent, audit_independence_proven=False,
                      role_scope='synthetic-read-only-not-ecc-command')
    stage = 'catalog'
    runtime: dict[str, str] = {}
    events: list[dict[str, Any]] = []
    native_step = 'not-started'
    ledger: Ledger | None = None
    command_name = command_for(cycle_stage) if native_ecc and cycle_stage is not None else None
    command_expansion: str | None = None
    source = (readonly_fixture_transport(route, pilot_role) if spec is not None else fixture_transport(route)) if fixture else request
    send = observe_transport(source, events)
    if hosted_cycle:
        send = hosted_live.guarded_transport(send)
    scoped_canary = not fixture and route.gateway == 'freellmapi'
    prompt = (PROMPT + ' Use the exact absolute path /work/canary.txt in every tool call. '
              'Do not inspect directories or other files. The original text is known; edit it directly.'
              if scoped_canary else PROMPT)
    if spec is not None:
        prompt = spec.prompt
    if cycle_spec is not None:
        prompt = cycle_spec.prompt
        report.update(cycle_id=cycle_id, cycle_stage=cycle_stage, role_scope='fixed-public-live-staged-session')
    try:
        # The final cycle has no fallback to historical resources. Legacy
        # single-role/fixture/handoff paths remain deliberately historical.
        if qualification is None:
            if catalog(route, key, transport=send)['status'] != 'LISTED':
                raise ValueError('external-live-catalog')
        stage = 'pinned-runtime'
        runtime['runtime_step'] = 'docker-context'
        docker = Docker()
        if qualification is not None:
            runtime['runtime_step'] = 'qualified-evidence'
            current = qualified.load(qualification, docker)
            images, seccomp, scanner = current.images, current.seccomp, current.scanner
            scanner_sha = current.scanner_sha256
            ecc_source = current.ecc_source
            report['qualified_runtime'] = current.identity
            if catalog(route, key, transport=send)['status'] != 'LISTED':
                raise ValueError('external-live-catalog')
        else:
            runtime['runtime_step'] = 'historical-evidence'
            old, _, refs = prep.historical()
            images = prep.restore_pinned(docker, refs, old, diagnostics=runtime)
            runtime.clear()
            runtime.update(runtime_step='scanner-restore-and-verify', runtime_role='ecc')
            seccomp = prep.OLD / 'seccomp.json'
            scanner = out / 'gitleaks'
            scanner_sha = old['scanner_sha256']
            prep.copy_scanner(docker, images['ecc'], scanner, scanner_sha)
            ecc_source = out / 'ecc-source.zip'
        recipe: dict[str, str] | None = None
        if command_name is not None:
            from scripts.ecc_v2_port.real_guidance import guidance

            runtime['runtime_step'] = 'ecc-source-verify'
            recipe = guidance(ecc_source, command_name)
        runtime.clear()
        runtime['runtime_step'] = 'quota-initialization'
        quota_dir = out / 'fixture-quota' if fixture else Path.home() / '.opencode-v2-gateway-probes'
        quota = hosted_live.campaign_quota(quota_dir) if hosted_cycle else ProbeQuota(quota_dir)
        pacer = GroqPacer(quota.path) if cycle_spec is not None else None
        session_seconds = GROQ_STAGE_SECONDS if pacer is not None else 240
        campaign = Campaign(quota, cycle_id) if cycle_id is not None else None
        handoff = Handoff(quota, campaign_id) if campaign_id is not None else None
        audit_input = handoff.claim(rid, route, pilot_role) if handoff is not None else None
        token = secrets.token_urlsafe(48)
        forbidden = (key.encode(), token.encode())
        runtime['runtime_step'] = 'synthetic-input-pack'
        src = out / 'synthetic'
        src.mkdir(mode=0o700)
        canary = src / 'canary.txt'
        canary.write_text(cycle_spec.before if cycle_spec is not None else ('green' if spec is not None else 'red'))
        # pack_tree only admits regular files with Git-compatible modes.
        # The synthetic public file remains inside a private 0700 directory.
        canary.chmod(0o644)
        raw, baseline = pack_tree(src, exclude_generated=True)
        if audit_input is not None:
            # Use the exact developer export as the mounted input, not a
            # newly manufactured green canary. Both manifests are fixed.
            raw = audit_input
        if campaign is not None and cycle_stage is not None:
            raw = campaign.claim(cycle_stage, rid, route, raw)
        runtime['runtime_step'] = 'synthetic-input-scan'
        if scan_archive(raw, scanner, scanner_sha)['status'] != 'PASS':
            raise ValueError('external-live-input-scan')
        stage = 'native-session'
        native_step = 'journal-and-volume'
        with RunJournal(out / rid, rid) as journal:
            volume = WorkVolume(docker, journal, images['helper'], seccomp, raw)
            native_step = 'budget-and-ledger'
            call_limit = hosted_live.campaign_budget() if hosted_cycle else native_call_limit(route)
            budget = Budget(journal.root / 'budget.db', rid, Limits(call_limit, session_seconds, 1))
            ledger = Ledger(journal.root / 'ledger.db', rid, 'code-review' if spec is not None else 'tdd')
            native_step = 'trusted-gateway'
            quota.start_native_run(rid, route, pilot_role)
            transport = native_transport(route, quota, confirmed=confirmed, send=send,
                                         synthetic_canary=scoped_canary, run_id=rid, role=pilot_role,
                                         require_initial_read=cycle_spec is not None and spec is not None,
                                         guide_edit=scoped_canary and cycle_spec is not None and spec is None,
                                         pacer=pacer)
            if spec is None:
                app = build_gateway(budget, ledger, model=route.request_model, token=token, upstream_key=key,
                                    readable=frozenset({'canary.txt'}), editable=frozenset({'canary.txt'}),
                                    authorized=True, transport=transport)
            else:
                app = readonly_gateway(pilot_role, budget, ledger, model=route.request_model,
                                       token=token, key=key, transport=transport)
            # FreeLLMAPI already validates bounded complete replies. Seal the
            # host witness before delivery; leave OmniRoute unchanged.
            app.buffered_responses = route.gateway == 'freellmapi'
            # Unix path stays short enough for AF_UNIX; the private directory is
            # not mounted. Only its socket is exposed to the trusted relay.
            native_step = 'unix-relay-server'
            try:
                with tempfile.TemporaryDirectory(prefix='v2-live-', dir='/tmp') as temp:
                    path = Path(temp) / 'relay.sock'
                    with UnixServer(str(path), Quiet) as server:
                        server.set_app(app)
                        path.chmod(0o666)
                        thread = threading.Thread(target=server.serve_forever, daemon=True)
                        thread.start()
                        try:
                            native_step = 'relay-start'
                            network, relay = relay_start(docker, images['helper'], rid, seccomp, path,
                                                         paced=pacer is not None)
                            try:
                                cfg = (json.dumps(edit_config({'OPENCODE_RUNTIME': 'v2'}), sort_keys=True)
                                       if spec is None else role_config(pilot_role))
                                if recipe is not None and cycle_stage is not None:
                                    cfg = command_profile(cfg, cycle_stage, recipe)
                                    command_expansion = command_text(cfg, cycle_stage)
                                observed: dict[str, Any] = {}
                                journal.transition('RUNNING')
                                native_step = 'opencode-agent'
                                cycle_options: dict[str, Any] = ({'external_cycle_stage': cycle_stage}
                                                                  if cycle_stage is not None else {})
                                if command_name is not None:
                                    cycle_options['native_command'] = command_name
                                if spec is None:
                                    code, output, snapshot = agent_snapshot(volume, images['agent'], network,
                                        cfg, prompt, token, session_seconds, forbidden, ecc_observation=observed, **cycle_options)
                                else:
                                    code, output, snapshot = agent_snapshot(volume, images['agent'], network,
                                        cfg, prompt, token, session_seconds, forbidden, agent=spec.agent, role='auditor',
                                        model='pipeline-budget/' + pilot_role, external_readonly=True, **cycle_options)
                                journal.transition('EXITED')
                                if code:
                                    exc = AgentExit('external-live-agent-exit', code)
                                    exc.agent_diagnostic = agent_output_diagnostic(output)
                                    raise exc
                                native_step = 'agent-output-scan'
                                scan_output(output, scanner, scanner_sha, forbidden=forbidden)
                            finally:
                                relay_close(docker, network, relay)
                        finally:
                            budget.cancel()
                            server.shutdown()
                            thread.join(timeout=60)
                stage = 'independent-evidence'
                native_step = 'session-reader'
                rows = {'ledger': ledger.rows()}
                reader_options: dict[str, Any] = ({'cycle_stage': cycle_stage} if cycle_stage is not None else {})
                if command_expansion is not None:
                    reader_options['expected_command_text'] = command_expansion
                session = independent_read(volume, images['agent'], cfg, snapshot, rows, scanner,
                                           scanner_sha, forbidden, real_prompt=prompt,
                                           external_role=pilot_role if spec is not None else None, **reader_options)
                native_step = 'ecc-reconciliation'
                hooks = reconcile(observed, rows) if spec is None else {'status': 'NOT_APPLICABLE', 'scope': 'read-only'}
                journal.transition('EXPORTING')
                native_step = 'export-guard'
                exported = volume.export()
                guard = inspect_export(exported, baseline['manifest'], baseline_modes=baseline['modes'])
                expected_bytes = cycle_spec.after.encode() if cycle_spec is not None else b'green'
                if cycle_spec is not None:
                    verify_archive(exported, cycle_spec.after)
                if (guard.get('ok') is not True or guard.get('changed') != (['canary.txt'] if spec is None else []) or guard.get('removed')
                        or {e.name: e.data for e in validate_archive(exported) if e.data is not None} != {'canary.txt': expected_bytes}
                        or any(v in exported for v in forbidden)
                        or scan_archive(exported, scanner, scanner_sha)['status'] != 'PASS'):
                    raise ValueError('external-live-export')
                native_step = 'quota-reconciliation'
                budget_summary = budget.summary()
                run_quota = reconcile_run_quota(quota, rid, route, pilot_role, rows['ledger'], budget_summary)
                report.update(run_quota=run_quota, status=('FIXTURE_NATIVE_PASS' if fixture else
                                      'SYNTHETIC_NATIVE_PASS' if route.gateway == 'freellmapi' else 'INCONCLUSIVE'),
                              native_session=session, ecc_hooks=hooks, budget=budget_summary,
                              quota=quota.summary(route),
                              provider_identity=('SIMULATED' if fixture else 'GATEWAY_REPORTED_MATCH'
                                                 if route.gateway == 'freellmapi' else 'UPSTREAM_NOT_PROVEN'),
                              export_sha256=hashlib.sha256(exported).hexdigest())
                if spec is None:
                    report['canary_edit'] = 'PASS'
                else:
                    report.update(canary_read='PASS', readonly_export='PASS')
                proof = json.dumps(report, sort_keys=True).encode()
                durable(journal.root / 'evidence.json', proof)
                journal.transition('VERIFIED', evidence_sha256=hashlib.sha256(proof).hexdigest())
                native_step = 'verified-volume-removal'
                volume.remove_verified()
                if handoff is not None:
                    native_step = 'handoff-commit'
                    report['handoff'] = handoff.complete(rid, route, pilot_role, exported, audit_input=audit_input)
                if campaign is not None and cycle_stage is not None:
                    native_step = 'live-cycle-commit'
                    report['cycle'] = campaign.complete(cycle_stage, rid, route, exported, session=session,
                                                        evidence_sha256=hashlib.sha256(proof).hexdigest())
            except BaseException:
                failed(journal)
                raise
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, sqlite3.Error) as exc:
        report.update(status='BLOCKED', failed_stage=stage)
        if stage == 'pinned-runtime':
            runtime.setdefault('runtime_reason', runtime_failure(exc))
            report.update(runtime)
        if stage in ('native-session', 'independent-evidence'):
            report['native_step'] = native_step
            detail = failure_detail(exc)
            if ledger is not None:
                try:
                    detail['gateway'] = gateway_rows_diagnostic(ledger.rows())
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    detail['gateway'] = {'available': False}
            report['failure_detail'] = safe_diagnostics(detail)
            if 'identity_checks' in detail:
                report['failure_detail']['identity_checks'] = detail['identity_checks']
            report['upstream_http'] = events
    finally:
        # Only the explicit metadata report is uploaded. No raw model output,
        # key, Docker config, session store or private ledger is published.
        durable(out / 'summary.json', json.dumps(report, sort_keys=True).encode())
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('gateway', choices=sorted(GATEWAYS))
    parser.add_argument('--provider', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--request-model', required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--confirm-isolated-free-account', action='store_true')
    parser.add_argument('--pilot-role', choices=('developer', 'auditor', 'orchestrator'), default='developer')
    parser.add_argument('--fixture', action='store_true', help='Offline mock upstream; no real gateway or credentials')
    args = parser.parse_args()
    key = os.environ.pop('V2_GATEWAY_API_KEY', '')
    if args.fixture:
        if key or args.confirm_isolated_free_account:
            parser.error('fixture mode refuses credentials and LIVE authorization')
        key = 'synthetic-fixture-only'
    elif not key or not args.confirm_isolated_free_account:
        parser.error('explicit authorization and gateway key required')
    try:
        route = Route(args.gateway, args.provider, args.model, args.request_model, PORTS[args.gateway])
        report = run(route, key, args.out, confirmed=True, fixture=args.fixture, pilot_role=args.pilot_role)
        print(json.dumps(report, sort_keys=True))
        return 0 if report['status'] in ('SYNTHETIC_NATIVE_PASS', 'FIXTURE_NATIVE_PASS') else 2
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        print('external-native-live-refused', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

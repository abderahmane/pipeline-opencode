"""Opt-in real OpenCode edit-only pilot. No V1 fallback and no native G3 waiver."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any, TypedDict, cast

from .operational_limits import ENV, overrides
from .v2_budget import Limits, valid_id
from .v2_confinement import canonical_component, seccomp_digest
from .v2_direct_provider import GATEWAY_IP, PROXY_IP, PROXY_NAME, validate_config
from .v2_direct_sessions import agent_snapshot, independent_read
from .v2_docker import Docker, DockerError, WorkVolume
from .v2_failure_detail import AgentExit, gateway_rows_diagnostic
from .v2_gateway_run import TOKEN_LOAD
from .v2_image_lock import load_lock, load_runtime_manifest
from .v2_output_guard import inspect_export, validate_archive
from .v2_pilot_profile import edit_config
from .v2_recovery import durable
from .v2_run_state import RunJournal
from .v2_staging import scan_archive
from .v2_test_sandbox import failed, scan_output

LOAD = TOKEN_LOAD.replace('read(4096)', 'read(2000001)')
READ = '''import json,sys,pathlib
from opencode_pipeline.v2_ledger import Ledger
print(json.dumps(Ledger(pathlib.Path('/tmp/r10-gateway/ledger.db'),sys.argv[1],'tdd').rows()))'''


class _SnapshotOptions(TypedDict, total=False):
    ecc_profile: str
    ecc_disabled_hooks: str
    native_command: str


def ledger_proof(rows: list[dict], model: str, calls: int) -> dict[str, Any]:
    if not isinstance(rows, list) or not 2 <= len(rows) <= 2*calls:
        raise ValueError('real-ledger-count')
    attempts: dict[str, dict] = {}
    ids: set[str] = set()
    edits = 0
    for row in rows:
        rid = row['id']
        if row['event'] == 'request':
            if rid in attempts or row.get('alias') != 'developer' or row.get('upstream_model') != model or row.get('canary_hit'):
                raise ValueError('real-ledger-request')
            attempts[rid] = {'done': False}
        elif row['event'] == 'result':
            if rid not in attempts or attempts[rid]['done'] or row.get('status') != 'ok' or row.get('http_status') != 200:
                raise ValueError('real-ledger-result')
            attempts[rid]['done'] = True
            for tool in row['tools']:
                if tool['id'] in ids or tool['name'] not in ('read', 'edit'):
                    raise ValueError('real-ledger-tool')
                ids.add(tool['id'])
                edits += tool['name'] == 'edit'
        else:
            raise ValueError('real-ledger-event')
    if not edits or not all(r['done'] for r in attempts.values()):
        raise ValueError('real-ledger-incomplete')
    return {'ledger': rows}


def direct_proxy(docker: Docker, network: str, image: str, *, gateway_id: str | None = None) -> dict:
    """Only the pinned operator proxy may join this dedicated internal bridge."""
    ext = docker.inspect('network', 'inspect', network)
    if (ext.get('Driver') != 'bridge' or ext.get('Scope') != 'local'
            or ext.get('Internal') is not True or ext.get('EnableIPv6') is not False):
        raise DockerError('real-direct-internal-network')
    proxy = docker.inspect('inspect', PROXY_NAME)
    networks = proxy.get('NetworkSettings', {}).get('Networks', {})
    endpoint = networks.get(network, {})
    host = proxy.get('HostConfig', {})
    expected = {proxy['Id']} | ({gateway_id} if gateway_id else set())
    if (proxy.get('Image') != image or proxy.get('State', {}).get('Running') is not True
            or endpoint.get('IPAddress') != PROXY_IP or len(networks) != 2
            or set(ext.get('Containers') or {}) != expected
            or host.get('Privileged') is not False or host.get('PortBindings')
            or host.get('PublishAllPorts') or host.get('Devices')
            or host.get('NetworkMode') == 'host'):
        raise DockerError('real-direct-proxy-attestation')
    other = next(n for n in networks if n != network)
    outside = docker.inspect('network', 'inspect', other)
    if (outside.get('Driver') != 'bridge' or outside.get('Scope') != 'local'
            or outside.get('Internal') is not False
            or set(outside.get('Containers') or {}) != {proxy['Id']}):
        raise DockerError('real-direct-proxy-egress')
    docker.image(image)
    return cast(dict[str, Any], endpoint)


class RealGatewayRun:
    def __init__(self, docker: Docker, image: str, run: str, token: str, key: str, model: str,
                 egress: str, seccomp: Path, readable: tuple[str, ...], editable: tuple[str, ...],
                 calls: int, seconds: int, *, direct: dict[str, str] | None = None):
        if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', egress) or egress in ('host', 'bridge', 'none', 'default')
                or not valid_id(model)):
            raise ValueError('real-gateway-parameters')
        Limits(calls, seconds, 1)
        self.docker, self.run, self.model, self.calls = docker, run, model, calls
        self.name, self.network = 'pl2-' + run + '-real-gateway', 'pl2-' + run + '-net'
        self.egress = egress
        if direct is not None:
            direct = validate_config(direct)
            endpoint = direct_proxy(docker, egress, direct['proxy_image'])
        else:
            # Require an operator-controlled Docker bridge containing the trusted
            # OmniRoute service. No host networking, published ports or agent egress.
            ext = docker.inspect('network', 'inspect', egress)
            if ext.get('Driver') != 'bridge' or ext.get('Scope') != 'local':
                raise DockerError('real-egress-network')
            omni = docker.inspect('inspect', 'omniroute')
            endpoint = omni.get('NetworkSettings', {}).get('Networks', {}).get(egress)
            if not endpoint or omni.get('State', {}).get('Running') is not True or omni['Id'] not in (ext.get('Containers') or {}):
                raise DockerError('real-omniroute-network')
            # Reject ambiguity: another container may not claim the same service alias.
            for cid in ext.get('Containers', {}):
                if cid != omni['Id']:
                    other = docker.inspect('inspect', cid)
                    aliases = other.get('NetworkSettings', {}).get('Networks', {}).get(egress, {}).get('Aliases') or []
                    if 'omniroute' in aliases or other.get('Name') == '/omniroute':
                        raise DockerError('real-omniroute-alias')
        docker.image(image)
        docker.command('network', 'create', '--internal', '--label', 'pl2.run=' + run, self.network)
        try:
            internal = docker.inspect('network', 'inspect', self.network)
            if internal.get('Internal') is not True or internal.get('Containers'):
                raise DockerError('gateway-network')
            policy = overrides()
            policy_env = ENV + '=' + json.dumps(policy, sort_keys=True, separators=(',', ':'))
            docker.command('create', '--name', self.name, '--label', 'pl2.run=' + run, '--pull', 'never',
                           '--network', self.network, '--network-alias', 'pipeline-budget', '--read-only', '--init',
                           '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true', '--security-opt', 'seccomp=' + str(seccomp),
                           '--sysctl', 'net.ipv4.ip_forward=0', '--sysctl', 'net.ipv6.conf.all.forwarding=0',
                           '--ipc', 'none', '--user', '1000:1000', '--pids-limit', '64', '--memory', '256m',
                           '--memory-swap', '256m', '--cpus', '1', '--log-driver', 'none',
                           '--tmpfs', '/tmp:rw,nosuid,nodev,size=67108864,mode=1777',
                           *(['--env', policy_env] if policy else []),
                           '--entrypoint', 'python3', image, '-m', 'scripts.v2_real_gateway')
            docker.command('start', self.name)
            if direct is None:
                docker.command('network', 'connect', egress, self.name)
            else:
                docker.command('network', 'connect', '--ip', GATEWAY_IP, egress, self.name)
            row = docker.inspect('inspect', self.name)
            host, config = row['HostConfig'], row['Config']
            if policy and policy_env not in config.get('Env', []):
                raise DockerError('gateway-policy-attestation')
            networks = row['NetworkSettings']['Networks']
            if (row['Image'] != image or config['User'] != '1000:1000' or host['NetworkMode'] != self.network
                    or host['ReadonlyRootfs'] is not True or host['Privileged'] is not False or host['CapDrop'] != ['ALL']
                    or host.get('CapAdd') or host.get('Binds') or host.get('Devices') or host.get('PortBindings')
                    or host.get('PidMode') not in ('', 'private') or set(networks) != {self.network, egress}
                    or host.get('Sysctls', {}).get('net.ipv4.ip_forward') != '0'
                    or host.get('Sysctls', {}).get('net.ipv6.conf.all.forwarding') != '0'
                    or any(m.get('Destination') != '/tmp' or m.get('Type') != 'tmpfs' for m in row.get('Mounts', []))):
                raise DockerError('gateway-attestation')
            opts = host.get('SecurityOpt') or []
            profiles = [o[8:] for o in opts if o.startswith('seccomp=')]
            if (len(opts) != 2 or len(profiles) != 1 or not any(o in ('no-new-privileges', 'no-new-privileges:true') for o in opts)
                    or seccomp_digest(json.loads(profiles[0])) != seccomp_digest(json.loads(seccomp.read_text()))
                    or host.get('PublishAllPorts') is not False or host.get('DeviceRequests') or host.get('VolumesFrom')
                    or (host.get('LogConfig') or {}).get('Type') != 'none'):
                raise DockerError('gateway-attestation')
            # Confirm kernel forwarding is disabled, not just requested in config.
            for path in ('/proc/sys/net/ipv4/ip_forward', '/proc/sys/net/ipv6/conf/all/forwarding'):
                if docker.command('exec', self.name, 'cat', path).strip() != b'0':
                    raise DockerError('real-gateway-forwarding')
            ip = str(ipaddress.IPv4Address(networks[self.network]['IPAddress']))
            if direct is None:
                if docker.command('exec', self.name, 'python3', '-c', 'import socket; print(socket.gethostbyname("omniroute"))').decode().strip() != endpoint['IPAddress']:
                    raise DockerError('real-omniroute-resolution')
            else:
                direct_proxy(docker, egress, direct['proxy_image'], gateway_id=row['Id'])
                if networks[egress]['IPAddress'] != GATEWAY_IP:
                    raise DockerError('real-direct-gateway-address')
            settings = dict(bind=ip, token=token, key=key, run=run, model=model, readable=readable,
                            editable=editable, calls=calls, seconds=seconds)
            if direct is not None:
                settings['direct'] = direct
            payload = json.dumps(settings).encode()
            if len(payload) > 2_000_000:
                raise ValueError('real-gateway-config-size')
            docker.command('exec', '-i', self.name, 'python3', '-c', LOAD, data=payload)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if docker.result('exec', self.name, 'test', '-f', '/tmp/r10-gateway/ready', timeout=3)[0] == 0:
                    break
                time.sleep(.2)
            else:
                raise DockerError('real-gateway-not-ready')
        except BaseException:
            self.close()
            raise

    def evidence(self) -> dict[str, Any]:
        rows = json.loads(self.docker.command('exec', self.name, 'python3', '-c', READ, self.run, limit=2*1024**2))
        return ledger_proof(rows, self.model, self.calls)

    def diagnostic(self) -> dict[str, Any]:
        # Unlike evidence(), this also accepts failed/incomplete attempts.
        rows = json.loads(self.docker.command('exec', self.name, 'python3', '-c', READ, self.run,
                                             limit=2*1024**2, timeout=10))
        return gateway_rows_diagnostic(rows)

    def close(self) -> None:
        if self.docker.result('inspect', self.name, timeout=10)[0] == 0:
            self.docker.remove(self.name)
        self.docker.command('network', 'rm', self.network, timeout=30)


def produce(raw: bytes, prompt: str, out: Path, allowed: tuple[str, ...], lock_path: Path, seccomp: Path,
            scanner: Path, scanner_sha: str, *, key: str, model: str, egress: str, calls: int, seconds: int, native_ecc_hooks: bool = False, direct: dict[str, str] | None = None, runtime_unqualified: bool = False, native_original: dict[str, Any] | None = None, ecc_profile: str | None = None, ecc_disabled_hooks: str = "", command_recipe: dict | None = None) -> Path:
    if not prompt or len(prompt.encode()) > 96000:
        raise ValueError('real-prompt-size')
    entries = validate_archive(raw)
    baseline = {e.name: hashlib.sha256(e.data).hexdigest() for e in entries if e.data is not None}
    modes = {e.name: e.mode for e in entries if e.data is not None}
    if any(any(canonical_component(part) in {'.opencode', 'opencode.json', 'opencode.jsonc', '.mcp.json'}
                   for part in name.split('/')) for name in baseline):
        raise ValueError('real-repository-runtime-config')
    from . import v2_native_provider as native_provider
    native = native_provider.selected(direct, runtime_unqualified=runtime_unqualified)
    if not native and (not allowed or not set(allowed) <= set(baseline)):
        raise ValueError('real-scope')
    if scan_archive(raw, scanner, scanner_sha)['status'] != 'PASS':
        raise ValueError('input-secret-scan')
    token = secrets.token_urlsafe(48)
    forbidden = (token.encode(), key.encode())
    if any(marker in raw for marker in forbidden):
        raise ValueError('real-secret-in-input')
    scan_output(prompt.encode(), scanner, scanner_sha, forbidden=forbidden)
    lock = (load_runtime_manifest(lock_path, seccomp, scanner, scanner_sha)
            if runtime_unqualified else load_lock(lock_path, seccomp, scanner, scanner_sha))
    images = lock['images']
    docker = Docker()
    for image in images.values():
        docker.image(image['image_id'])
    rid = secrets.token_hex(12)
    with RunJournal(out / rid, rid) as journal:
        gateway = None
        try:
            volume = WorkVolume(docker, journal, images['helper']['image_id'], seccomp, raw)
            observed: dict[str, Any] | None = {} if native_ecc_hooks else None
            native_http: dict[str, Any] = {}
            if native:
                if direct is None:
                    raise ValueError('native-provider-config')
                # Same internal bridge and allowlisted HTTPS proxy, no custom
                # inference gateway. GitLab credentials never enter the agent.
                direct_proxy(docker, egress, direct['proxy_image'])
                full_model = direct['provider'] + '/' + model
                cfg = native_provider.config(full_model, allowed, calls, seconds)
                if command_recipe:
                    from .v2_ecc_commands import register
                    cfg = register(cfg, command_recipe, 'pipeline-edit', stage_instruction='Follow the controller stage instruction in the arguments; host runs all tests and controls publication.')
                journal.transition('RUNNING')
                snapshot_options: _SnapshotOptions = {}
                if ecc_profile:
                    snapshot_options['ecc_profile'] = ecc_profile
                if ecc_disabled_hooks:
                    snapshot_options['ecc_disabled_hooks'] = ecc_disabled_hooks
                if command_recipe:
                    snapshot_options['native_command'] = command_recipe['command']
                code, output, snapshot = agent_snapshot(volume, images['agent']['image_id'], egress,
                        cfg, prompt, key, seconds, forbidden, model=full_model, ecc_observation=observed,
                        native_calls=calls, native_evidence=native_http, **snapshot_options)
                direct_proxy(docker, egress, direct['proxy_image'])
            else:
                gateway = RealGatewayRun(docker, images['gateway']['image_id'], rid, token, key, model, egress, seccomp,
                                         tuple(sorted(baseline)), allowed, calls, seconds, direct=direct)
                cfg = json.dumps(edit_config({'OPENCODE_RUNTIME': 'v2'}, editable=allowed), sort_keys=True)
                journal.transition('RUNNING')
                code, output, snapshot = agent_snapshot(volume, images['agent']['image_id'], gateway.network,
                                                        cfg, prompt, token, seconds, forbidden, ecc_observation=observed)
            journal.transition('EXITED')
            if code:
                raise ValueError('real-agent-exit')
            scan_output(output, scanner, scanner_sha, forbidden=forbidden)
            if native:
                # Logging is advisory; never invalidate an otherwise valid export.
                try:
                    from .v2_review_reports import trace
                    durable(journal.root / 'agent-log.txt', trace(output).encode())
                except (OSError, ValueError):
                    pass
            if native:
                ledger = None
                session = {'status': 'NATIVE_OBSERVED', 'independent_reader': False, 'http': native_http}
            else:
                if gateway is None:
                    raise ValueError('real-gateway-missing')
                ledger = gateway.evidence()
                session = independent_read(volume, images['agent']['image_id'], cfg, snapshot, ledger,
                                           scanner, scanner_sha, forbidden, real_prompt=prompt)
            journal.transition('EXPORTING')
            exported = volume.export()
            guard = inspect_export(exported, baseline, baseline_modes=modes)
            if native:
                from .v2_new_files import native_candidate_changes
                original = native_original or {'manifest': baseline, 'modes': modes}
                original_guard = inspect_export(exported, original['manifest'], baseline_modes=original['modes'])
                native_candidate_changes(original_guard, original['manifest'], original['modes'])
            elif (guard.get('ok') is not True or not guard.get('changed') or guard.get('removed')
                    or not set(cast(list[str], guard['changed'])) <= set(allowed) or guard['modes'] != modes):
                raise ValueError('real-export-refused')
            if (any(marker in exported for marker in forbidden)
                    or scan_archive(exported, scanner, scanner_sha)['status'] != 'PASS'):
                raise ValueError('real-export-refused')
            path = journal.root / 'candidate.tar'
            evidence = dict(scope='REAL_EDIT_ONLY_PILOT', production_ready=False, image=images['agent']['image_id'],
                            lock=lock['content_key'], ledger=ledger, session=session, guard=guard,
                            provider_transport='native-opencode' if native else 'gateway',
                            export_sha256=hashlib.sha256(exported).hexdigest())
            if observed is not None:
                from .v2_ecc_hooks import reconcile
                if native:
                    evidence['ecc_native_hooks'] = observed
                else:
                    if ledger is None:
                        raise ValueError('real-gateway-ledger-missing')
                    evidence['ecc_native_hooks'] = reconcile(observed, ledger)
            durable(path, exported)
            proof = json.dumps(evidence, sort_keys=True).encode()
            durable(journal.root / 'evidence.json', proof)
            journal.transition('VERIFIED', evidence_sha256=hashlib.sha256(proof).hexdigest())
            volume.remove_verified()
            return path
        except BaseException as exc:
            if isinstance(exc, AgentExit) and gateway is not None:
                try:
                    exc.gateway_diagnostic = gateway.diagnostic()
                except Exception:
                    exc.gateway_diagnostic = {'available': False}
            failed(journal)
            raise
        finally:
            if gateway is not None:
                gateway.close()

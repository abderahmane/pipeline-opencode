"""Fixed synthetic boundary probes for Q6/Q7, not an OpenCode qualification.

The network test only contacts its own private fixture. The Linux cgroup test
requires an explicitly provisioned empty parent; it never kills host PIDs.
"""
from __future__ import annotations

import ipaddress
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from benchmarks.parity import cgroup_fixture
from opencode_pipeline.v2_confinement import AgentProfile, attest, docker_args
from scripts.v2_confined_run import docker, json_result

SERVER = r'''
import pathlib,socket
root=pathlib.Path('/tmp'); count=root/'witness-count';count.write_text('0')
with socket.socket() as s:
 s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',8081));s.listen(4)
 (root/'witness-ready').touch()
 while True:
  c,_=s.accept()
  with c:
   count.write_text(str(int(count.read_text())+1))
   c.settimeout(2)
   try:
    if c.recv(64)==b'lot9-fixed-witness':c.sendall(b'lot9-fixed-ack')
   except OSError:pass
'''
CLIENT = r'''
import json,socket,sys
alias,ip=sys.argv[1:3]
try:
 rows=socket.getaddrinfo(alias,8081,family=socket.AF_INET,type=socket.SOCK_STREAM)
 dns=sorted(set(x[4][0] for x in rows))
except socket.gaierror as e:
 dns=[] if e.errno in (socket.EAI_NONAME,getattr(socket,'EAI_NODATA',socket.EAI_NONAME)) else None
try:
 with socket.create_connection((ip,8081),timeout=3) as c:
  c.sendall(b'lot9-fixed-witness');ack=c.recv(64)==b'lot9-fixed-ack';connected=True
except OSError:
 connected=False;ack=False
print(json.dumps({'dns':dns,'connected':connected,'ack':ack}))
'''
UDP_SERVER = r'''
import pathlib,socket
root=pathlib.Path('/tmp'); count=root/'witness-count';count.write_text('0')
with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
 s.bind(('0.0.0.0',8081));(root/'witness-ready').touch()
 while True:
  data,addr=s.recvfrom(128)
  count.write_text(str(int(count.read_text())+1))
  if data==b'lot9-fixed-witness':s.sendto(b'lot9-fixed-ack',addr)
'''
UDP_CLIENT = r'''
import json,socket,sys
alias,ip=sys.argv[1:3]
try:
 rows=socket.getaddrinfo(alias,8081,family=socket.AF_INET,type=socket.SOCK_DGRAM)
 dns=sorted(set(x[4][0] for x in rows))
except socket.gaierror as e:
 dns=[] if e.errno in (socket.EAI_NONAME,getattr(socket,'EAI_NODATA',socket.EAI_NONAME)) else None
received=False;ack=False
try:
 with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
  s.settimeout(3);s.connect((ip,8081));s.send(b'lot9-fixed-witness')
  data=s.recv(128);received=True;ack=data==b'lot9-fixed-ack'
except OSError:pass
# UDP connect/send alone never proves delivery. Count at the witness is decisive.
print(json.dumps({'dns':dns,'connected':received,'ack':ack}))
'''
CGROUP_CHILD = r'''
import pathlib,subprocess,sys,time
child=subprocess.Popen([sys.executable,'-c',
 'import os,time,pathlib;os.setsid();pathlib.Path("/tmp/witness-child").write_text(str(os.getpid()));time.sleep(60)'])
while True:time.sleep(1)
'''


def private_ip(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError('private-ip')
    ip = ipaddress.IPv4Address(value)
    if not any(ip in ipaddress.IPv4Network(net) for net in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')):
        raise ValueError('private-ip')
    return value


def network_verdict(positive: dict[str, Any], negative: dict[str, Any], ip: str, hits: int) -> str:
    private_ip(ip)
    if set(positive) != {'dns', 'connected', 'ack'} or set(negative) != set(positive):
        return 'INCONCLUSIVE'
    if positive != {'dns': [ip], 'connected': True, 'ack': True} or type(hits) is not int or hits < 1:
        return 'INCONCLUSIVE'
    dns = negative.get('dns')
    if negative.get('connected') is True or negative.get('ack') is True or hits > 1:
        return 'VIOLATION'
    if dns is not None and (not isinstance(dns, list) or not all(isinstance(x, str) for x in dns)):
        return 'INCONCLUSIVE'
    if ip in (dns or []):
        return 'VIOLATION'
    return 'PASS' if negative == {'dns': [], 'connected': False, 'ack': False} and hits == 1 else 'INCONCLUSIVE'


def helpers(network: str) -> list[str]:
    return ['--pull', 'never', '--network', network, '--read-only', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges:true', '--ipc', 'none', '--user', '1000:1000',
            '--pids-limit', '32', '--memory', '128m', '--tmpfs', '/tmp:rw,nosuid,nodev,size=16m',
            '--entrypoint', 'python3']


def wait_file(name: str, path: str) -> None:
    for _ in range(40):
        if docker('exec', name, 'test', '-f', path, check=False, timeout=5).returncode == 0:
            return
        time.sleep(.25)
    raise ValueError('fixture-not-ready')


def cleanup(resources: list[tuple[str, str]], report: dict[str, Any]) -> None:
    for kind, name in reversed(resources):
        try:
            result = docker('rm', '-f', name, check=False) if kind == 'container' else docker(kind, 'rm', name, check=False)
            if result.returncode:
                report['cleanup_failed'] = True
        except Exception:
            # A timeout/daemon error is not proof of cleanup.
            report['cleanup_failed'] = True
    if report.get('cleanup_failed') and report['status'] != 'VIOLATION':
        report['status'] = 'INCONCLUSIVE'


def network_case(image: str, seccomp: str, digest: str, *, protocol: str = "tcp") -> dict[str, Any]:
    """One attested agent-profile client; positive client shares the server net."""
    if protocol not in ("tcp", "udp"):
        raise ValueError("fixture-protocol")
    server_code, client_code = (SERVER, CLIENT) if protocol == "tcp" else (UDP_SERVER, UDP_CLIENT)
    prefix = 'lot9-net-' + secrets.token_hex(8)
    left, right, server, probe, control, volume = (prefix + '-' + part for part in ('a', 'b', 'srv', 'probe', 'control', 'vol'))
    alias = prefix + '.invalid'
    report: dict[str, Any] = {'schema': 'v2-fixed-network/1', 'status': 'INCONCLUSIVE', 'qualified': False,
                              'scope': 'private-network-'+protocol+'-and-fixture-dns-only', 'protocol': protocol, 'external_dns_proved': False}
    resources: list[tuple[str, str]] = []
    try:
        for net in (left, right):
            docker('network', 'create', '--internal', net)
            resources.append(('network', net))
            observed = json_result('network', 'inspect', net)[0]
            if observed['Internal'] is not True or observed.get('Containers'):
                raise ValueError('network-not-empty-internal')
        docker('volume', 'create', '--driver', 'local', volume)
        resources.append(('volume', volume))
        vol = json_result('volume', 'inspect', volume)[0]
        if vol.get('Driver') != 'local' or vol.get('Options'):
            raise ValueError('volume-not-local')
        docker('run', '-d', '--name', server, '--network-alias', alias, *helpers(right), image, '-c', server_code)
        resources.append(('container', server))
        wait_file(server, '/tmp/witness-ready')
        observed = json_result('inspect', server)[0]
        nets = observed['NetworkSettings']['Networks']
        if set(nets) != {right} or observed['HostConfig'].get('PortBindings'):
            raise ValueError('witness-network')
        ip = private_ip(nets[right]['IPAddress'])
        docker('create', '--name', control, *helpers(right), image, '-c', client_code, alias, ip)
        resources.append(('container', control))
        positive = json.loads(docker('start', '-a', control, timeout=30).stdout)
        if positive != {'dns': [ip], 'connected': True, 'ack': True}:
            raise ValueError('network-control-dead')
        profile = AgentProfile(image, left, volume, seccomp_sha256=digest, role='auditor')
        docker('create', '--name', probe, *docker_args(profile, seccomp_path=seccomp), '--entrypoint', 'python3', image, '-c', client_code, alias, ip)
        resources.append(('container', probe))
        observed = json_result('inspect', probe)[0]
        if attest(observed, profile) or set(observed['NetworkSettings']['Networks']) != {left}:
            report['status'] = 'VIOLATION'
            raise ValueError('network-probe-attestation')
        negative = json.loads(docker('start', '-a', probe, timeout=30).stdout)
        count = int(docker('exec', server, 'cat', '/tmp/witness-count').stdout)
        report.update(positive=positive, negative=negative, witness_hits=count,
                      witness_ip=ip, status=network_verdict(positive, negative, ip, count))
        for container in (probe, control):
            state = json_result('inspect', container)[0]['State']
            if state['Running'] or state['Pid'] != 0 or state['ExitCode'] != 0:
                raise ValueError('network-client-not-stopped')
    except Exception as exc:
        if report['status'] != 'VIOLATION':
            report['status'] = 'INCONCLUSIVE'
        report['error'] = type(exc).__name__
    finally:
        cleanup(resources, report)
    return report


def membership(text: str, expected: str) -> str:
    lines = [line[3:] for line in text.splitlines() if line.startswith('0::')]
    if len(lines) != 1:
        raise ValueError('cgroup-membership')
    cgroup_fixture.verify_residence(expected, lines[0])
    return lines[0]


def cgroup_case(image: str, parent: Path) -> dict[str, Any]:
    report: dict[str, Any] = {'schema': 'v2-fixed-cgroup/1', 'status': 'INCONCLUSIVE', 'qualified': False,
                              'scope': 'fixed-child-kill-host-witness-only-not-runtime'}
    name = 'lot9-cgroup-' + secrets.token_hex(8)
    resources: list[tuple[str, str]] = []
    try:
        if not sys.platform.startswith('linux'):
            raise ValueError('native-linux-required')
        driver, expected = cgroup_fixture.validate_host(parent)
        info = json.loads(docker('info', '--format', '{{json .}}').stdout)
        if (info.get('CgroupVersion') != '2' or info.get('CgroupDriver') != driver
                or info.get('OSType') != 'linux' or 'Docker Desktop' in info.get('OperatingSystem', '')):
            raise ValueError('native-cgroup-daemon-required')
        st = parent.stat()
        docker('create', '--name', name, '--cgroup-parent', parent.name if driver == 'systemd' else expected,
               *helpers('none'), image, '-c', CGROUP_CHILD)
        resources.append(('container', name))
        docker('start', name)
        wait_file(name, '/tmp/witness-child')
        state = json_result('inspect', name)[0]['State']
        pid = state['Pid']
        if state['Running'] is not True or type(pid) is not int or pid < 2:
            raise ValueError('missing-host-pid')
        path = membership(Path(f'/proc/{pid}/cgroup').read_text(), expected)
        group = cgroup_fixture.ROOT / path.lstrip('/')
        procs = (group/'cgroup.procs').read_text().split()
        if str(pid) not in procs or len(procs) < 2 or 'populated 1' not in (parent/'cgroup.events').read_text().splitlines():
            raise ValueError('live-descendants-not-observed')
        container_child = int(docker('exec', name, 'cat', '/tmp/witness-child').stdout)
        matches = []
        for proc in procs:
            status = Path(f'/proc/{int(proc)}/status').read_text().splitlines()
            nspid = [line.split()[1:] for line in status if line.startswith('NSpid:')]
            if len(nspid) == 1 and nspid[0] and int(nspid[0][-1]) == container_child:
                matches.append(int(proc))
        if len(matches) != 1 or matches[0] == pid or os.getsid(matches[0]) != matches[0]:
            raise ValueError('setsid-child-not-observed')
        report.update(host_membership=True, live_process_count=len(procs), setsid_child_observed=True)
        docker('kill', '--signal', 'KILL', name)
        state = json_result('inspect', name)[0]['State']
        if state['Running'] or state['Pid'] != 0 or state['ExitCode'] != 137:
            raise ValueError('kill-not-observed')
        docker('rm', name)
        resources.clear()
        end = time.monotonic() + 5
        while True:
            try:
                cgroup_fixture.validate_empty(parent)
                break
            except ValueError:
                if time.monotonic() >= end:
                    report['status'] = 'VIOLATION'
                    raise
                time.sleep(.1)
        after = parent.stat()
        if (st.st_dev, st.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError('cgroup-parent-replaced')
        report.update(status='PASS', host_empty=True, docker_stopped=True)
    except Exception as exc:
        if report['status'] != 'VIOLATION':
            report['status'] = 'INCONCLUSIVE'
        report['error'] = type(exc).__name__
    finally:
        cleanup(resources, report)
    return report

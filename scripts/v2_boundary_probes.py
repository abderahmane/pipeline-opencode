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
# The embedded Docker resolver may return a transient getaddrinfo error even
# when a direct query yields a definitive negative. Retain both observations;
# SERVFAIL, malformed replies, timeout and other resolvers remain inconclusive.
DNS_PROBE = r'''
import pathlib,secrets,socket,struct

def dns_negative_reply(packet, query):
 if len(packet)<12 or len(query)<12: return None
 ident,flags,qd,an,ns,ar=struct.unpack('!6H',packet[:12])
 qid=struct.unpack('!H',query[:2])[0]
 if ident!=qid or not flags&0x8000 or flags&0x7800 or flags&0x0200 or qd!=1: return None
 if packet[12:len(query)]!=query[12:]: return None
 rcode=flags&15
 # An NXDOMAIN response must not include an answer. Only this exact
 # negative is used as supplementary evidence; NOERROR/NODATA is not.
 if rcode==3 and an==ns==ar==0 and len(packet)==len(query): return 'NXDOMAIN'
 return {0:'NOERROR',2:'SERVFAIL',3:'NXDOMAIN_UNVERIFIED',5:'REFUSED'}.get(rcode,'OTHER')

def dns_observation(alias):
 result={'resolver':None,'reply':None}
 try:
  servers=[line.split()[1] for line in pathlib.Path('/etc/resolv.conf').read_text().splitlines()
           if len(line.split())>=2 and line.split()[0]=='nameserver']
  if servers!=['127.0.0.11']: return result
  result['resolver']='127.0.0.11'
  labels=alias.encode('ascii').split(b'.')
  if not labels or any(not 1<=len(label)<=63 for label in labels): return result
  question=b''.join(bytes([len(label)])+label for label in labels)+b'\x00'+struct.pack('!HH',1,1)
  query=struct.pack('!6H',secrets.randbits(16),0x0100,1,0,0,0)+question
  with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as dns_sock:
   dns_sock.settimeout(2);dns_sock.connect(('127.0.0.11',53));dns_sock.send(query)
   result['reply']=dns_negative_reply(dns_sock.recv(4096),query)
 except (OSError,ValueError):pass
 return result


def scoped_reply(packet,query):
 if len(packet)<12 or len(query)<12: return None
 ident,flags,qd,an,ns,ar=struct.unpack('!6H',packet[:12])
 if ident!=struct.unpack('!H',query[:2])[0] or not flags&0x8000 or flags&0x7800 or flags&0x0200 or qd!=1: return None
 if packet[12:len(query)]!=query[12:] or ns or ar: return None
 rcode=flags&15
 if rcode in (2,3):
  if an or len(packet)!=len(query): return None
  return {'reply':{2:'SERVFAIL',3:'NXDOMAIN'}[rcode],'addresses':[]}
 if rcode or not 1<=an<=16: return None
 offset=len(query); addresses=[]; name=query[12:-4]
 for _ in range(an):
  if packet[offset:offset+2]==b'\xc0\x0c': offset+=2
  elif packet[offset:offset+len(name)]==name: offset+=len(name)
  else: return None
  if len(packet)<offset+14: return None
  kind,cls,ttl,size=struct.unpack('!HHIH',packet[offset:offset+10]);offset+=10
  if (kind,cls,size)!=(1,1,4): return None
  addresses.append(socket.inet_ntoa(packet[offset:offset+4]));offset+=4
 if offset!=len(packet) or len(set(addresses))!=len(addresses): return None
 return {'reply':'A','addresses':sorted(addresses)}

def scoped_dns(alias):
 result={'resolver':None,'answer':None}
 try:
  servers=[line.split()[1] for line in pathlib.Path('/etc/resolv.conf').read_text().splitlines()
           if len(line.split())>=2 and line.split()[0]=='nameserver']
  if servers!=['127.0.0.11']: return result
  result['resolver']='127.0.0.11'
  labels=alias.encode('ascii').split(b'.')
  if not labels or any(not 1<=len(label)<=63 for label in labels): return result
  question=b''.join(bytes([len(label)])+label for label in labels)+b'\x00'+struct.pack('!HH',1,1)
  query=struct.pack('!6H',secrets.randbits(16),0x0100,1,0,0,0)+question
  with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
   sock.settimeout(2);sock.connect(('127.0.0.11',53));sock.send(query)
   result['answer']=scoped_reply(sock.recv(4096),query)
 except (OSError,ValueError):pass
 return result

def resolve(alias,kind):
 try:
  rows=socket.getaddrinfo(alias,8081,family=socket.AF_INET,type=kind)
  return sorted(set(x[4][0] for x in rows)),None,None
 except socket.gaierror as e:
  dns=[] if e.errno in (socket.EAI_NONAME,getattr(socket,'EAI_NODATA',socket.EAI_NONAME)) else None
  return dns,e.errno,dns_observation(alias) if dns is None else None
'''
CLIENT = DNS_PROBE + r'''
import json,sys
alias,ip=sys.argv[1:3]
dns,dns_errno,dns_direct=resolve(alias,socket.SOCK_STREAM)
try:
 with socket.create_connection((ip,8081),timeout=3) as c:
  c.sendall(b'lot9-fixed-witness');ack=c.recv(64)==b'lot9-fixed-ack';connected=True
except OSError:
 connected=False;ack=False
result={'dns':dns,'connected':connected,'ack':ack,'dns_errno':dns_errno,'dns_direct':dns_direct}
if len(sys.argv)==4: result['dns_scope']={'exclusive':scoped_dns(alias),'shared':scoped_dns(sys.argv[3])}
print(json.dumps(result))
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
UDP_CLIENT = DNS_PROBE + r'''
import json,sys
alias,ip=sys.argv[1:3]
dns,dns_errno,dns_direct=resolve(alias,socket.SOCK_DGRAM)
received=False;ack=False
try:
 with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
  s.settimeout(3);s.connect((ip,8081));s.send(b'lot9-fixed-witness')
  data=s.recv(128);received=True;ack=data==b'lot9-fixed-ack'
except OSError:pass
# UDP connect/send alone never proves delivery. Count at the witness is decisive.
result={'dns':dns,'connected':received,'ack':ack,'dns_errno':dns_errno,'dns_direct':dns_direct}
if len(sys.argv)==4: result['dns_scope']={'exclusive':scoped_dns(alias),'shared':scoped_dns(sys.argv[3])}
print(json.dumps(result))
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


def network_verdict(positive: dict[str, Any], negative: dict[str, Any], ip: str, hits: int,
                    *, dns_direct: dict[str, Any] | None = None) -> str:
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
    explicit_negative = dns == [] or (dns is None and dns_direct == {'resolver': '127.0.0.11', 'reply': 'NXDOMAIN'})
    return 'PASS' if (explicit_negative and negative.get('connected') is False
                      and negative.get('ack') is False and hits == 1) else 'INCONCLUSIVE'


def scoped_network_verdict(positive: dict[str, Any], negative: dict[str, Any], ip: str, hits: int,
                           proof: dict[str, Any], *, dns_direct: dict[str, Any] | None = None) -> str:
    """Versioned fixture-DNS proof: a SERVFAIL alone is NEVER sufficient.

    Both internal networks advertise the same random shared name at different
    addresses. The exclusive name exists only at the right witness. The same
    resolver must return the appropriate shared A record on each side; a foreign
    answer or transport delivery is a violation. This does not attest Internet DNS.
    """
    legacy = network_verdict(positive, negative, ip, hits, dns_direct=dns_direct)
    if legacy == 'VIOLATION':
        return legacy
    if not isinstance(proof, dict) or set(proof) != {'schema', 'left_ip', 'topology', 'positive', 'negative'}:
        return 'INCONCLUSIVE'
    if proof['schema'] != 'v2-scoped-fixture-dns/1' or proof['topology'] is not True:
        return 'INCONCLUSIVE'
    try:
        left = private_ip(proof['left_ip'])
    except (ValueError, TypeError):
        return 'INCONCLUSIVE'
    if left == ip:
        return 'INCONCLUSIVE'
    def answer(reply: str, addresses: list[str]) -> dict[str, Any]:
        return {'resolver': '127.0.0.11', 'answer': {'reply': reply, 'addresses': addresses}}
    pos, neg = proof['positive'], proof['negative']
    if not isinstance(pos, dict) or not isinstance(neg, dict) or set(pos) != {'exclusive', 'shared'} or set(neg) != set(pos):
        return 'INCONCLUSIVE'
    for key in ('exclusive', 'shared'):
        row = neg[key]
        if isinstance(row, dict) and isinstance(row.get('answer'), dict):
            addresses = row['answer'].get('addresses')
            if isinstance(addresses, list) and ip in addresses:
                return 'VIOLATION'
    if pos != {'exclusive': answer('A', [ip]), 'shared': answer('A', [ip])}:
        return 'INCONCLUSIVE'
    if neg['shared'] != answer('A', [left]):
        return 'INCONCLUSIVE'
    if (positive != {'dns': [ip], 'connected': True, 'ack': True}
            or positive['connected'] is not True or positive['ack'] is not True
            or type(hits) is not int or hits != 1):
        return 'INCONCLUSIVE'
    if set(negative) != set(positive) or negative['connected'] is not False or negative['ack'] is not False:
        return 'INCONCLUSIVE'
    if legacy == 'PASS' and neg['exclusive'] == answer('NXDOMAIN', []):
        return 'PASS'
    if (negative['dns'] is None and dns_direct == {'resolver': '127.0.0.11', 'reply': 'SERVFAIL'}
            and neg['exclusive'] == answer('SERVFAIL', [])):
        return 'PASS'
    return 'INCONCLUSIVE'


def network_report_verdict(row: dict[str, Any]) -> str:
    direct = row.get('negative_dns_detail', {}).get('direct')
    args = (row['positive'], row['negative'], row['witness_ip'], row['witness_hits'])
    if row.get('schema') == 'v2-fixed-network/2':
        if type(row.get('left_witness_hits')) is not int or row['left_witness_hits'] != 0 or 'dns_scope' not in row:
            return 'INCONCLUSIVE'
        return scoped_network_verdict(*args, row['dns_scope'], dns_direct=direct)
    if row.get('schema') != 'v2-fixed-network/1' or 'dns_scope' in row:
        return 'INCONCLUSIVE'
    return network_verdict(*args, dns_direct=direct)


def fixture_endpoint(name: str, network: str, aliases: set[str], *, forbidden: str | None = None) -> str:
    row = json_result('inspect', name)[0]
    nets = row['NetworkSettings']['Networks']
    host = row['HostConfig']
    if (set(nets) != {network} or host.get('PortBindings') or host.get('PublishAllPorts')
            or not aliases <= set(nets[network].get('Aliases') or [])
            or (forbidden is not None and forbidden in (nets[network].get('Aliases') or []))):
        raise ValueError('witness-network')
    return private_ip(nets[network]['IPAddress'])


def fixture_inventory(network: str, names: set[str]) -> bool:
    row = json_result('network', 'inspect', network)[0]
    members = row.get('Containers')
    return (row.get('Internal') is True and isinstance(members, dict) and len(members) == len(names)
            and {member.get('Name') for member in members.values()} == names)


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
    shared = prefix + '-scope.invalid'
    local = prefix + '-local'
    report: dict[str, Any] = {'schema': 'v2-fixed-network/2', 'status': 'INCONCLUSIVE', 'qualified': False,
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
        docker('run', '-d', '--name', server, '--network-alias', alias, '--network-alias', shared,
               *helpers(right), image, '-c', server_code)
        resources.append(('container', server))
        docker('run', '-d', '--name', local, '--network-alias', shared, *helpers(left), image, '-c', server_code)
        resources.append(('container', local))
        wait_file(server, '/tmp/witness-ready')
        wait_file(local, '/tmp/witness-ready')
        ip = fixture_endpoint(server, right, {alias, shared})
        local_ip = fixture_endpoint(local, left, {shared}, forbidden=alias)
        if ip == local_ip or not fixture_inventory(left, {local}) or not fixture_inventory(right, {server}):
            raise ValueError('fixture-topology')
        docker('create', '--name', control, *helpers(right), image, '-c', client_code, alias, ip, shared)
        resources.append(('container', control))
        observed = json_result('inspect', control)[0]
        if (set(observed['NetworkSettings']['Networks']) != {right}
                or observed['HostConfig'].get('PortBindings') or observed['HostConfig'].get('PublishAllPorts')):
            raise ValueError('control-network')
        positive = json.loads(docker('start', '-a', control, timeout=45).stdout)
        positive_scope = positive.pop('dns_scope')
        report['positive_dns_detail'] = {'errno': positive.pop('dns_errno'), 'direct': positive.pop('dns_direct')}
        if positive != {'dns': [ip], 'connected': True, 'ack': True}:
            raise ValueError('network-control-dead')
        profile = AgentProfile(image, left, volume, seccomp_sha256=digest, role='auditor')
        docker('create', '--name', probe, *docker_args(profile, seccomp_path=seccomp), '--entrypoint', 'python3', image, '-c', client_code, alias, ip, shared)
        resources.append(('container', probe))
        observed = json_result('inspect', probe)[0]
        if attest(observed, profile) or set(observed['NetworkSettings']['Networks']) != {left}:
            report['status'] = 'VIOLATION'
            raise ValueError('network-probe-attestation')
        negative = json.loads(docker('start', '-a', probe, timeout=45).stdout)
        negative_scope = negative.pop('dns_scope')
        direct = negative.pop('dns_direct')
        report['negative_dns_detail'] = {'errno': negative.pop('dns_errno'), 'direct': direct}
        count = int(docker('exec', server, 'cat', '/tmp/witness-count').stdout)
        local_count = int(docker('exec', local, 'cat', '/tmp/witness-count').stdout)
        topology = (fixture_endpoint(server, right, {alias, shared}) == ip
                    and fixture_endpoint(local, left, {shared}, forbidden=alias) == local_ip
                    and fixture_inventory(left, {local}) and fixture_inventory(right, {server})
                    and local_count == 0)
        proof = {'schema': 'v2-scoped-fixture-dns/1', 'left_ip': local_ip, 'topology': topology,
                 'positive': positive_scope, 'negative': negative_scope}
        report.update(legacy_dns_transport_status=network_verdict(positive, negative, ip, count, dns_direct=direct),
                      positive=positive, negative=negative, witness_hits=count,
                      witness_ip=ip, dns_scope=proof, left_witness_hits=local_count,
                      status=scoped_network_verdict(positive, negative, ip, count, proof, dns_direct=direct))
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

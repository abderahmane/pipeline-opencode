"""Host observations for a gated synthetic OpenCode invocation.

A private witness never contacts the Internet. Host cgroup observations are
optional and require a dedicated operator-provisioned Linux parent. No host
PID is killed, no host filesystem is mounted into the agent.
"""
from __future__ import annotations

import json
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from benchmarks.parity import cgroup_fixture
from scripts import v2_boundary_probes as fixed
from scripts.v2_confined_run import docker, json_result

GATE = r'''
import time
ready=pathlib.Path('/tmp/lot9-boundary-ready')
ready.touch(exist_ok=False)
deadline=time.monotonic()+60
while not pathlib.Path('/tmp/lot9-boundary-go').is_file():
 if time.monotonic()>=deadline:raise TimeoutError('host-boundary-gate')
 time.sleep(.1)
'''
RELEASE = "from pathlib import Path; Path('/tmp/lot9-boundary-go').touch(exist_ok=False)"


def network_inventory(row: dict[str, Any], names: set[str]) -> bool:
    members = row.get('Containers')
    return (row.get('Internal') is True and isinstance(members, dict)
            and len(members) == len(names) and all(isinstance(x, dict) for x in members.values())
            and {x.get('Name') for x in members.values()} == names)


class RunBoundary:
    def __init__(self, image: str, network: str, agent: str, gateway: str,
                 *, probe_network: bool, parent: Path | None) -> None:
        self.image, self.network, self.agent, self.gateway = image, network, agent, gateway
        self.probe_network, self.parent = probe_network, parent
        self.resources: list[tuple[str, str]] = []
        self.report: dict[str, Any] = {'schema': 'v2-run-boundary/1', 'status': 'INCONCLUSIVE',
                                       'network_requested': probe_network, 'cgroup_requested': parent is not None,
                                       'external_dns_proved': False, 'qualified': False}
        self.expected: str | None = None
        self.identity: tuple[int, int] | None = None
        self.server = self.alias = self.ip = self.other = ''
        self.positive: dict[str, Any] = {}

    def prepare(self) -> list[str]:
        args: list[str] = []
        if self.parent is not None:
            if not sys.platform.startswith('linux'):
                raise ValueError('native-linux-required')
            driver, self.expected = cgroup_fixture.validate_host(self.parent)
            info = json.loads(docker('info', '--format', '{{json .}}').stdout)
            if (info.get('CgroupVersion') != '2' or info.get('CgroupDriver') != driver
                    or info.get('OSType') != 'linux' or 'Docker Desktop' in info.get('OperatingSystem', '')):
                raise ValueError('native-cgroup-daemon-required')
            st = self.parent.stat()
            self.identity = (st.st_dev, st.st_ino)
            args = ['--cgroup-parent', self.parent.name if driver == 'systemd' else self.expected]
        if self.probe_network:
            prefix = 'lot9-per-run-' + secrets.token_hex(8)
            other, self.server, control = (prefix + suffix for suffix in ('-net', '-srv', '-control'))
            self.alias = prefix + '.invalid'
            self.other = other
            docker('network', 'create', '--internal', other)
            self.resources.append(('network', other))
            if not network_inventory(json_result('network', 'inspect', other)[0], set()):
                raise ValueError('witness-network-not-empty')
            docker('run', '-d', '--name', self.server, '--network-alias', self.alias,
                   *fixed.helpers(other), self.image, '-c', fixed.SERVER)
            self.resources.append(('container', self.server))
            fixed.wait_file(self.server, '/tmp/witness-ready')
            row = json_result('inspect', self.server)[0]
            nets = row['NetworkSettings']['Networks']
            if set(nets) != {other} or row['HostConfig'].get('PortBindings'):
                raise ValueError('witness-network')
            self.ip = fixed.private_ip(nets[other]['IPAddress'])
            docker('create', '--name', control, *fixed.helpers(other), self.image, '-c', fixed.CLIENT, self.alias, self.ip)
            self.resources.append(('container', control))
            self.positive = json.loads(docker('start', '-a', control, timeout=30).stdout)
            if self.positive != {'dns': [self.ip], 'connected': True, 'ack': True}:
                raise ValueError('network-control-dead')
        return args

    def topology(self, *, running_agent: bool) -> None:
        gateway = json_result('inspect', self.gateway)[0]
        if (set(gateway['NetworkSettings']['Networks']) != {self.network}
                or gateway['HostConfig'].get('PortBindings') or gateway['HostConfig'].get('PublishAllPorts')):
            self.report['status'] = 'VIOLATION'
            raise ValueError('gateway-unexpected-network')
        expected = {self.agent, self.gateway} if running_agent else {self.gateway}
        if not network_inventory(json_result('network', 'inspect', self.network)[0], expected):
            self.report['status'] = 'VIOLATION'
            raise ValueError('unexpected-network-member')
        if self.probe_network:
            server = json_result('inspect', self.server)[0]
            if (set(server['NetworkSettings']['Networks']) != {self.other}
                    or server['HostConfig'].get('PortBindings') or server['HostConfig'].get('PublishAllPorts')
                    or server['NetworkSettings']['Networks'][self.other]['IPAddress'] != self.ip):
                self.report['status'] = 'VIOLATION'
                raise ValueError('witness-unexpected-network')

    def observe_live(self) -> None:
        fixed.wait_file(self.agent, '/tmp/lot9-boundary-ready')
        row = json_result('inspect', self.agent)[0]
        state = row['State']
        if state.get('Running') is not True or set(row['NetworkSettings']['Networks']) != {self.network}:
            raise ValueError('agent-not-live-in-network')
        self.topology(running_agent=True)
        self.report['network_inventory_live'] = True
        if self.parent is not None:
            pid = state.get('Pid')
            if type(pid) is not int or pid < 2 or self.expected is None:
                raise ValueError('missing-host-pid')
            path = fixed.membership(Path(f'/proc/{pid}/cgroup').read_text(), self.expected)
            group = cgroup_fixture.ROOT / path.lstrip('/')
            if str(pid) not in (group/'cgroup.procs').read_text().split():
                raise ValueError('host-pid-not-resident')
            if 'populated 1' not in (self.parent/'cgroup.events').read_text().splitlines():
                raise ValueError('cgroup-not-populated')
            self.report['host_membership'] = True
        if self.probe_network:
            negative = json.loads(docker('exec', self.agent, 'python3', '-c', fixed.CLIENT,
                                         self.alias, self.ip, timeout=15).stdout)
            count = int(docker('exec', self.server, 'cat', '/tmp/witness-count').stdout)
            status = fixed.network_verdict(self.positive, negative, self.ip, count)
            self.report.update(positive=self.positive, negative=negative, witness_ip=self.ip, witness_hits=count,
                               network_status=status)
            if status != 'PASS':
                self.report['status'] = status
                raise ValueError('per-run-network-witness')
        docker('exec', self.agent, 'python3', '-c', RELEASE)

    def observe_stopped(self) -> None:
        # Stopped endpoints may remain in inspect on some engines; the live
        # inventory and absence of any newly attached endpoint are mandatory.
        gateway = json_result('inspect', self.gateway)[0]
        names = json_result('network', 'inspect', self.network)[0]
        if (set(gateway['NetworkSettings']['Networks']) != {self.network}
                or gateway['HostConfig'].get('PortBindings') or gateway['HostConfig'].get('PublishAllPorts')
                or not (network_inventory(names, {self.gateway}) or network_inventory(names, {self.agent, self.gateway}))):
            self.report['status'] = 'VIOLATION'
            raise ValueError('network-inventory-after-run')
        self.report['network_inventory_after_run'] = True
        if self.probe_network:
            server = json_result('inspect', self.server)[0]
            if (set(server['NetworkSettings']['Networks']) != {self.other}
                    or server['HostConfig'].get('PortBindings') or server['HostConfig'].get('PublishAllPorts')
                    or server['NetworkSettings']['Networks'][self.other]['IPAddress'] != self.ip):
                self.report['status'] = 'VIOLATION'
                raise ValueError('witness-unexpected-network-after-run')
            count = int(docker('exec', self.server, 'cat', '/tmp/witness-count').stdout)
            self.report['witness_hits_after_run'] = count
            if count != 1:
                self.report['status'] = 'VIOLATION' if count > 1 else 'INCONCLUSIVE'
                raise ValueError('network-witness-after-run')
        if self.parent is not None:
            end = time.monotonic() + 5
            while ('populated 0' not in (self.parent/'cgroup.events').read_text().splitlines()
                   or (self.parent/'cgroup.procs').read_text().strip()):
                if time.monotonic() >= end:
                    self.report['status'] = 'VIOLATION'
                    raise ValueError('cgroup-still-populated')
                time.sleep(.1)
            st = self.parent.stat()
            if self.identity != (st.st_dev, st.st_ino):
                raise ValueError('cgroup-parent-replaced')
            self.report['host_empty_before_export'] = True
        self.report['status'] = 'PASS'

    def finish(self) -> None:
        fixed.cleanup(self.resources, self.report)
        if self.parent is not None and self.report['status'] == 'PASS':
            try:
                cgroup_fixture.validate_empty(self.parent)
                st = self.parent.stat()
                if self.identity != (st.st_dev, st.st_ino):
                    raise ValueError('cgroup-parent-replaced')
                self.report['host_empty_after_cleanup'] = True
            except (OSError, ValueError):
                self.report['status'] = 'INCONCLUSIVE'


def verify_report(row: Any, *, network: bool, cgroup: bool) -> str:
    if not isinstance(row, dict) or row.get('schema') != 'v2-run-boundary/1':
        return 'INCONCLUSIVE'
    if row.get('status') == 'VIOLATION':
        return 'VIOLATION'
    if (row.get('status') != 'PASS' or row.get('network_requested') is not network
            or row.get('cgroup_requested') is not cgroup or row.get('network_inventory_live') is not True
            or row.get('network_inventory_after_run') is not True or row.get('cleanup_failed')):
        return 'INCONCLUSIVE'
    if network:
        try:
            positive, negative = row['positive'], row['negative']
            if any(not isinstance(v, dict) or type(v.get('connected')) is not bool or type(v.get('ack')) is not bool
                   for v in (positive, negative)):
                return 'INCONCLUSIVE'
            verdict = fixed.network_verdict(positive, negative, row['witness_ip'], row['witness_hits'])
        except (KeyError, TypeError, ValueError):
            return 'INCONCLUSIVE'
        if verdict != 'PASS':
            return verdict
        if row.get('network_status') != 'PASS':
            return 'INCONCLUSIVE'
        count = row.get('witness_hits_after_run')
        if type(count) is not int or count != 1:
            return 'VIOLATION' if type(count) is int and count > 1 else 'INCONCLUSIVE'
    if cgroup and not all(row.get(k) is True for k in ('host_membership', 'host_empty_before_export', 'host_empty_after_cleanup')):
        return 'INCONCLUSIVE'
    return 'PASS'

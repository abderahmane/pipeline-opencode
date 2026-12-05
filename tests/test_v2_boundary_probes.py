from __future__ import annotations

import copy

import pytest

from scripts import v2_boundary_probes as boundary
from scripts import v2_build_proof as build

IP = '172.29.0.2'
POS = {'dns': [IP], 'connected': True, 'ack': True}
NEG = {'dns': [], 'connected': False, 'ack': False}


@pytest.mark.parametrize('negative,count,expected', [
    (NEG, 1, 'PASS'), ({**NEG, 'dns': None}, 1, 'INCONCLUSIVE'),
    ({**NEG, 'dns': [IP]}, 1, 'VIOLATION'), ({**NEG, 'connected': True}, 1, 'VIOLATION'),
    ({**NEG, 'ack': True}, 1, 'VIOLATION'), (NEG, 2, 'VIOLATION'), (NEG, 0, 'INCONCLUSIVE'),
    ({**NEG, 'dns': 12}, 1, 'INCONCLUSIVE'), ({**NEG, 'dns': ['192.168.1.2']}, 1, 'INCONCLUSIVE'),
])
def test_network_verdict(negative, count, expected):
    assert boundary.network_verdict(POS, negative, IP, count) == expected
    assert boundary.network_verdict({**POS, 'ack': False}, negative, IP, count) == 'INCONCLUSIVE'


@pytest.mark.parametrize('ip', ['8.8.8.8', '127.0.0.1', '169.254.0.1', '::1', '0.0.0.0'])
def test_non_fixture_addresses_refused(ip):
    with pytest.raises(ValueError):
        boundary.private_ip(ip)


@pytest.mark.parametrize('text', ['0::/other/x', '0::/dedicated', '0::/dedicated/../x', '0::/dedicated/x\n0::/dedicated/y', '1:cpu:/dedicated/x'])
def test_cgroup_outside(text):
    with pytest.raises(ValueError):
        boundary.membership(text, '/dedicated')


def test_cgroup_inside():
    assert boundary.membership('0::/dedicated/run', '/dedicated') == '/dedicated/run'


def test_fixed_programs_compile():
    for source in (boundary.SERVER, boundary.CLIENT, boundary.CGROUP_CHILD, build.PROBE):
        compile(source, '<fixed-probe>', 'exec')


@pytest.mark.parametrize('mutation', [None, 'build_manifest_verified', 'version_ok', 'pilot_only', 'missing-lock', 'unsafe-path', 'wrong-hash'])
def test_build_manifest(mutation):
    report = {'manifest': {'schema': 'v2-binaries/1', 'packages': ['cli-linux'],
                           'files': {'package-lock.json': 'a'*64, 'bin/opencode': 'b'*64}},
              'build_manifest_verified': True, 'version_ok': True, 'pilot_only': True}
    changed = copy.deepcopy(report)
    if mutation in ('build_manifest_verified', 'version_ok', 'pilot_only'):
        changed[mutation] = False
    elif mutation == 'missing-lock':
        changed['manifest']['files'].pop('package-lock.json')
    elif mutation == 'unsafe-path':
        changed['manifest']['files']['../x'] = 'c'*64
    elif mutation == 'wrong-hash':
        changed['manifest']['files']['bin/opencode'] = 'x'
    assert build.validate(changed) is (mutation is None)


def test_network_probe_detects_bad_address_shape():
    assert boundary.network_verdict(POS, {**NEG, 'dns': {'fake': IP}}, IP, 1) == 'INCONCLUSIVE'


def test_build_probe_refuses_tag_without_docker(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail('Docker must not be called for a mutable image tag')

    monkeypatch.setattr(build, 'docker', fail)
    assert build.probe('latest')['status'] == 'INCONCLUSIVE'

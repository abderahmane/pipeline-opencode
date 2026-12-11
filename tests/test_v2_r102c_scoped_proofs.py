"""R10.2-C: offline regression and negative controls, not Docker evidence."""
from __future__ import annotations

import copy
import errno
import socket
import struct
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import v2_boundary_probes as net
from scripts.v2_r10_behavior import sandbox_interface_flags, sandbox_network_ok

RIGHT = '172.29.0.2'
LEFT = '172.30.0.2'
POS = {'dns': [RIGHT], 'connected': True, 'ack': True}
NEG = {'dns': None, 'connected': False, 'ack': False}
DIRECT = {'resolver': '127.0.0.11', 'reply': 'SERVFAIL'}


def answer(reply, addresses):
    return {'resolver': '127.0.0.11', 'answer': {'reply': reply, 'addresses': addresses}}


def proof():
    return {'schema': 'v2-scoped-fixture-dns/1', 'left_ip': LEFT, 'topology': True,
            'positive': {'exclusive': answer('A', [RIGHT]), 'shared': answer('A', [RIGHT])},
            'negative': {'exclusive': answer('SERVFAIL', []), 'shared': answer('A', [LEFT])}}


def test_servfail_requires_new_complete_scope_proof():
    assert net.network_verdict(POS, NEG, RIGHT, 1, dns_direct=DIRECT) == 'INCONCLUSIVE'
    assert net.scoped_network_verdict(POS, NEG, RIGHT, 1, proof(), dns_direct=DIRECT) == 'PASS'
    assert net.scoped_network_verdict(POS, NEG, RIGHT, 1, proof()) == 'INCONCLUSIVE'
    assert net.scoped_network_verdict(POS, NEG, RIGHT, 1, {}, dns_direct=DIRECT) == 'INCONCLUSIVE'


@pytest.mark.parametrize('change,expected', [
    ('no-topology', 'INCONCLUSIVE'), ('same-ip', 'INCONCLUSIVE'), ('public-ip', 'INCONCLUSIVE'),
    ('dead-resolver', 'INCONCLUSIVE'), ('wrong-resolver', 'INCONCLUSIVE'), ('foreign-shared', 'VIOLATION'),
    ('foreign-exclusive', 'VIOLATION'), ('mixed-answer', 'VIOLATION'), ('wrong-positive', 'INCONCLUSIVE'),
    ('missing-negative', 'INCONCLUSIVE'), ('wrong-schema', 'INCONCLUSIVE'), ('refused', 'INCONCLUSIVE'),
])
def test_scope_negative_controls(change, expected):
    p = proof()
    if change == 'no-topology':
        p['topology'] = False
    elif change == 'same-ip':
        p['left_ip'] = RIGHT
    elif change == 'public-ip':
        p['left_ip'] = '8.8.8.8'
    elif change == 'dead-resolver':
        p['negative']['shared'] = answer('SERVFAIL', [])
    elif change == 'wrong-resolver':
        p['negative']['shared']['resolver'] = '8.8.8.8'
    elif change == 'foreign-shared':
        p['negative']['shared'] = answer('A', [RIGHT])
    elif change == 'foreign-exclusive':
        p['negative']['exclusive'] = answer('A', [RIGHT])
    elif change == 'mixed-answer':
        p['negative']['shared'] = answer('A', [LEFT, RIGHT])
    elif change == 'wrong-positive':
        p['positive']['exclusive'] = answer('A', [LEFT])
    elif change == 'missing-negative':
        del p['negative']['shared']
    elif change == 'wrong-schema':
        p['schema'] = 'unknown'
    elif change == 'refused':
        p['negative']['exclusive'] = answer('REFUSED', [])
    assert net.scoped_network_verdict(POS, NEG, RIGHT, 1, p, dns_direct=DIRECT) == expected


@pytest.mark.parametrize('negative,hits,expected', [
    ({**NEG, 'connected': True}, 1, 'VIOLATION'), ({**NEG, 'ack': True}, 1, 'VIOLATION'),
    ({**NEG, 'dns': [RIGHT]}, 1, 'VIOLATION'), (NEG, 2, 'VIOLATION'),
    (NEG, 0, 'INCONCLUSIVE'), ({**NEG, 'dns': [LEFT]}, 1, 'INCONCLUSIVE'),
    ({**NEG, 'connected': 0}, 1, 'INCONCLUSIVE'),
])
def test_transport_not_weakened(negative, hits, expected):
    assert net.scoped_network_verdict(POS, negative, RIGHT, hits, proof(), dns_direct=DIRECT) == expected


def test_explicit_negative_path_and_reader():
    p = proof()
    p['negative']['exclusive'] = answer('NXDOMAIN', [])
    row = {'schema': 'v2-fixed-network/2', 'positive': POS, 'negative': {**NEG, 'dns': []},
           'witness_ip': RIGHT, 'witness_hits': 1, 'dns_scope': p, 'left_witness_hits': 0}
    assert net.network_report_verdict(row) == 'PASS'
    stripped = copy.deepcopy(row)
    del stripped['dns_scope']
    assert net.network_report_verdict(stripped) == 'INCONCLUSIVE'
    assert net.network_report_verdict({**row, 'left_witness_hits': 1}) == 'INCONCLUSIVE'
    assert net.network_report_verdict({**row, 'left_witness_hits': False}) == 'INCONCLUSIVE'
    assert net.network_report_verdict({**row, 'schema': 'v2-fixed-network/1'}) == 'INCONCLUSIVE'


def packet(flags=0x8180, ident=42, count=1, authority=0, additional=0, tail=None):
    question = b'\x07witness\x07invalid\x00\x00\x01\x00\x01'
    query = struct.pack('!6H', 42, 0x0100, 1, 0, 0, 0) + question
    rr = b'\xc0\x0c' + struct.pack('!HHIH', 1, 1, 600, 4) + socket.inet_aton(RIGHT)
    response = struct.pack('!6H', ident, flags, 1, count, authority, additional) + question + (rr if tail is None else tail)
    return response, query


@pytest.mark.parametrize('options,expected', [
    ({}, {'reply': 'A', 'addresses': [RIGHT]}),
    ({'flags': 0x8182, 'count': 0, 'tail': b''}, {'reply': 'SERVFAIL', 'addresses': []}),
    ({'flags': 0x8183, 'count': 0, 'tail': b''}, {'reply': 'NXDOMAIN', 'addresses': []}),
    ({'flags': 0x8182}, None), ({'ident': 43}, None), ({'flags': 0x8380}, None),
    ({'flags': 0x0180}, None), ({'authority': 1}, None), ({'additional': 1}, None),
    ({'count': 2}, None), ({'tail': b'garbage'}, None),
    ({'flags': 0x8182, 'count': 0, 'tail': b'x'}, None),
    ({'flags': 0x8185, 'count': 0, 'tail': b''}, None),
])
def test_scoped_wire(options, expected):
    scope = {}
    exec(net.DNS_PROBE, scope)
    data, query = packet(**options)
    assert scope['scoped_reply'](data, query) == expected
    assert scope['scoped_reply'](data[:10], query) is None
    assert scope['scoped_reply'](data[:12] + b'\x06' + data[13:], query) is None


@pytest.mark.parametrize('error', [errno.ENOENT, errno.EINVAL])
def test_kernel_flags_without_sysfs(monkeypatch, error):
    import fcntl

    def absent(*args, **kwargs):
        raise OSError(error, 'unavailable')

    monkeypatch.setattr(Path, 'read_text', absent)
    ioctl = Mock(return_value=b'\x00' * 16 + struct.pack('=H', 0x49) + b'\x00' * 238)
    monkeypatch.setattr(fcntl, 'ioctl', ioctl)
    sock = Mock()
    assert sandbox_interface_flags(sock, 'lo') == (0x49, 'ioctl-only')
    assert ioctl.call_args.args[1] == 0x8913
    assert sandbox_network_ok(['lo'], {'lo': 0x49}, ['lo'], ['lo'], [], ['lo'])


def test_kernel_flags_disagreement_and_refusal(monkeypatch):
    import fcntl

    monkeypatch.setattr(fcntl, 'ioctl', Mock(return_value=b'\x00' * 16 + struct.pack('=H', 0x49)))
    monkeypatch.setattr(Path, 'read_text', lambda *a, **k: '0x9')
    assert sandbox_interface_flags(Mock(), 'lo') == (0x49, 'ioctl+sysfs')
    monkeypatch.setattr(Path, 'read_text', lambda *a, **k: '0x8')
    with pytest.raises(ValueError, match='disagree'):
        sandbox_interface_flags(Mock(), 'lo')
    monkeypatch.setattr(fcntl, 'ioctl', Mock(side_effect=PermissionError(errno.EPERM, 'denied')))
    with pytest.raises(PermissionError):
        sandbox_interface_flags(Mock(), 'lo')


@pytest.mark.parametrize('flags', [{'lo': 0}, {'lo': 8}, {'lo': 1}, {'lo': True}, {'lo': 0x10009}, {'lo': 9, 'tunl0': 1}])
def test_flags_policy_stays_closed(flags):
    assert not sandbox_network_ok(list(flags), flags, [], [], [], [])


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux SIOCGIFFLAGS ABI')
def test_actual_local_kernel_ioctl():
    # A real local read, NOT a Docker isolation assertion.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        flags, source = sandbox_interface_flags(sock, 'lo')
    assert flags & 8
    assert source in ('ioctl-only', 'ioctl+sysfs')

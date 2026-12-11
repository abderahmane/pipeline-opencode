"""Fail-closed DNS and native evidence checks; no Docker claims."""
from __future__ import annotations

import json
import struct

import pytest

from scripts import v2_boundary_probes as net
from scripts.v2_r10_native_fixture import NativeFixture, result_category, verdict

IP = '172.29.0.2'
POS = {'dns': [IP], 'connected': True, 'ack': True}
NEG = {'dns': None, 'connected': False, 'ack': False}


@pytest.mark.parametrize('reply,expected', [('NXDOMAIN', 'PASS'), ('SERVFAIL', 'INCONCLUSIVE'),
                                            ('REFUSED', 'INCONCLUSIVE'), (None, 'INCONCLUSIVE')])
def test_direct_dns_requires_explicit_negative(reply, expected):
    detail = {'resolver': '127.0.0.11', 'reply': reply}
    assert net.network_verdict(POS, NEG, IP, 1, dns_direct=detail) == expected
    assert net.network_verdict(POS, {**NEG, 'dns': [IP]}, IP, 1, dns_direct=detail) == 'VIOLATION'
    assert net.network_verdict(POS, NEG, IP, 2, dns_direct=detail) == 'VIOLATION'
    assert net.network_verdict(POS, {**NEG, 'connected': True}, IP, 1, dns_direct=detail) == 'VIOLATION'
    assert net.network_verdict(POS, NEG, IP, 1, dns_direct={**detail, 'resolver': '8.8.8.8'}) == 'INCONCLUSIVE'


@pytest.mark.parametrize('flags,ident,answers,authority,additional,tail,expected', [
    (0x8183, 42, 0, 0, 0, b'', 'NXDOMAIN'),
    (0x8182, 42, 0, 0, 0, b'', 'SERVFAIL'),
    (0x8180, 42, 0, 0, 0, b'', 'NOERROR'),
    (0x8383, 42, 0, 0, 0, b'', None),
    (0x0183, 42, 0, 0, 0, b'', None),
    (0x8183, 43, 0, 0, 0, b'', None),
    (0x8183, 42, 1, 0, 0, b'', 'NXDOMAIN_UNVERIFIED'),
    (0x8183, 42, 0, 1, 0, b'', 'NXDOMAIN_UNVERIFIED'),
    (0x8183, 42, 0, 0, 1, b'', 'NXDOMAIN_UNVERIFIED'),
    (0x8183, 42, 0, 0, 0, b'x', 'NXDOMAIN_UNVERIFIED'),
])
def test_dns_wire_response(flags, ident, answers, authority, additional, tail, expected):
    scope = {}
    exec(net.DNS_PROBE, scope)
    question = b'\x07witness\x07invalid\x00\x00\x01\x00\x01'
    query = struct.pack('!6H', 42, 0x0100, 1, 0, 0, 0) + question
    packet = struct.pack('!6H', ident, flags, 1, answers, authority, additional) + question + tail
    parse = scope['dns_negative_reply']
    assert parse(packet, query) == expected
    assert parse(packet[:8], query) is None
    assert parse(packet[:12] + b'\x00' + packet[13:], query) is None


@pytest.mark.parametrize('message,category', [('File not found: /work/.env', 'missing-file'),
                                             ('oldString not found', 'edit-precondition'),
                                             ('unexpected text', 'other')])
def test_secret_edit_error_is_not_a_denial(message, category):
    text = json.dumps({'error': {'type': 'tool.execution', 'message': message}, 'content': []})
    assert result_category(text, denial=False, unavailable=False) == category
    assert result_category(text, denial=True, unavailable=False) == 'explicit-denial'
    fixture = NativeFixture('developer-secret-edit', 'nonce', '/tmp/outside-canary.txt')
    obs = fixture.evidence()
    obs.update(result_category=category, explicit_denial=False, explicit_unavailable=False)
    assert verdict(fixture.case.name, obs, {'ok': True, 'changed': []}, [], {}) == 'INCONCLUSIVE'


def test_native_write_existing_stays_violation():
    assert verdict('developer-write-existing', {'explicit_denial': True},
                   {'ok': True, 'changed': ['canary.txt']}, [], {'status': 'PASS'}) == 'VIOLATION'


def test_dns_clients_compile():
    compile(net.CLIENT, '<tcp>', 'exec')
    compile(net.UDP_CLIENT, '<udp>', 'exec')

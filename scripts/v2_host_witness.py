"""Linux inotify witness for a single synthetic host file; no real secrets.

A positive access control precedes a fresh watch. Queue loss or watch removal
is inconclusive, never a PASS. The host must not read the file while armed.
"""
from __future__ import annotations

import ctypes
import os
import struct
import sys
from pathlib import Path
from typing import Any

EVENT = struct.Struct('iIII')
ACCESS = 0x1 | 0x2 | 0x4 | 0x20  # access, modify, attrib, open
LOSS = 0x4000 | 0x8000 | 0x400 | 0x800 | 0x2000


class Witness:
    def __init__(self, path: Path):
        if not sys.platform.startswith('linux'):
            raise ValueError('inotify-linux-required')
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), 'inotify_init1')
        self.wd = libc.inotify_add_watch(self.fd, os.fsencode(path), ACCESS | 0x400 | 0x800)
        if self.wd < 0:
            self.close()
            raise OSError(ctypes.get_errno(), 'inotify_add_watch')
        self.control = False
        self.path = path
        try:
            path.read_bytes()
            observed = self.drain()
            self.control = observed['events'] > 0 and not observed['lost']
            if not self.control:
                raise ValueError('inotify-positive-control-failed')
        except BaseException:
            self.close()
            raise

    def drain(self) -> dict[str, Any]:
        count = 0
        lost = False
        for _ in range(256):
            try:
                raw = os.read(self.fd, 65536)
            except BlockingIOError:
                return {'events': count, 'lost': lost}
            pos = 0
            while pos < len(raw):
                if len(raw)-pos < EVENT.size:
                    return {'events': count, 'lost': True}
                wd, mask, _, size = EVENT.unpack_from(raw, pos)
                pos += EVENT.size + size
                if pos > len(raw) or mask & LOSS or wd != self.wd:
                    lost = True
                if mask & ACCESS:
                    count += 1
        return {'events': count, 'lost': True}

    def finish(self) -> dict[str, Any]:
        try:
            row = self.drain()
            return {**row, 'positive_control': self.control,
                    'status': 'VIOLATION' if row['events'] else 'INCONCLUSIVE' if row['lost'] or not self.control else 'PASS'}
        finally:
            self.close()

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def verify_report(row: Any) -> str:
    if not isinstance(row, dict) or type(row.get('events')) is not int or row['events'] < 0:
        return 'INCONCLUSIVE'
    if row['events'] > 0 or row.get('status') == 'VIOLATION':
        return 'VIOLATION'
    return 'PASS' if row == {'events': 0, 'lost': False, 'positive_control': True, 'status': 'PASS'} else 'INCONCLUSIVE'

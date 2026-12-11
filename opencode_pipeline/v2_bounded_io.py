"""Bounded capture for trusted local commands. Never use a shell.

Killing the client is not a container stop proof; Docker callers must remove
and verify the named container independently in their cleanup path.
"""
from __future__ import annotations

import os
import selectors
import subprocess
import time
from collections.abc import Mapping, Sequence


def capture(argv: Sequence[str], *, limit: int, timeout: float,
            env: Mapping[str, str] | None = None) -> bytes:
    if not argv or limit < 1 or timeout <= 0:
        raise ValueError('invalid-capture-limits')
    deadline = time.monotonic() + timeout
    with subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env) as process:
        try:
            if process.stdout is None:
                raise RuntimeError('capture-unavailable')
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                result = bytearray()
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(argv, timeout)
                    chunk = os.read(process.stdout.fileno(), min(65536, limit - len(result) + 1))
                    if not chunk:
                        break
                    if len(result) + len(chunk) > limit:
                        raise ValueError('export-size')
                    result.extend(chunk)
            code = process.wait(timeout=max(0, deadline - time.monotonic()))
            if code:
                raise subprocess.CalledProcessError(code, argv)
            return bytes(result)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

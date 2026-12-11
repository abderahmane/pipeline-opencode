"""Local diagnostic CONNECT relay: only the fixed TLS fixture forge is reachable.

No DNS lookup, no arbitrary destination, no fake success before a real connection.
This is not a production proxy or a substitute for Docker network isolation.
"""
from __future__ import annotations

import select
import socket
import socketserver
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

_MAX_HEADER = 8192
_MAX_BYTES = 128 * 1024 * 1024
_MAX_SECONDS = 30


class Relay(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, forge_port: int) -> None:
        if type(forge_port) is not int or not 1 <= forge_port <= 65535:
            raise ValueError('invalid local forge port')
        self.forge_port = forge_port
        self.slots = threading.BoundedSemaphore(8)
        self._counter_lock = threading.Lock()
        self.forwarded_bytes = 0
        super().__init__(('127.0.0.1', 0), ConnectHandler)

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def count_bytes(self, size: int) -> None:
        with self._counter_lock:
            self.forwarded_bytes += size

    def handle_error(self, request: object, client_address: object) -> None:
        pass

    def process_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class ConnectHandler(socketserver.StreamRequestHandler):
    rbufsize = 0

    def handle(self) -> None:
        assert isinstance(self.server, Relay)
        self.request.settimeout(3)
        try:
            line = self.rfile.readline(_MAX_HEADER + 1)
            total = len(line)
            expected = f'CONNECT 127.0.0.1:{self.server.forge_port} '.encode('ascii')
            if line not in (expected + b'HTTP/1.1\r\n', expected + b'HTTP/1.0\r\n'):
                self.wfile.write(b'HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n')
                return
            while True:
                line = self.rfile.readline(_MAX_HEADER + 1 - total)
                total += len(line)
                if total > _MAX_HEADER or not line:
                    return
                if line == b'\r\n':
                    break
            # The requested address is never used as a socket destination.
            with socket.create_connection(('127.0.0.1', self.server.forge_port), timeout=3) as upstream:
                self.wfile.write(b'HTTP/1.1 200 Connection established\r\n\r\n')
                self._transfer(upstream)
        except OSError:
            return

    def _transfer(self, upstream: socket.socket) -> None:
        deadline = time.monotonic() + _MAX_SECONDS
        transferred = 0
        while transferred < _MAX_BYTES and time.monotonic() < deadline:
            readable, _, _ = select.select([self.request, upstream], [], [], 1)
            for source in readable:
                data = source.recv(min(65536, _MAX_BYTES - transferred))
                if not data:
                    return
                transferred += len(data)
                target = upstream if source is self.request else self.request
                target.sendall(data)
                assert isinstance(self.server, Relay)
                self.server.count_bytes(len(data))
                if transferred >= _MAX_BYTES:
                    return


@contextmanager
def proxy(forge_port: int) -> Iterator[Relay]:
    with Relay(forge_port) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)

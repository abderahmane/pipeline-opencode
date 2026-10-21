"""HTTP réel local : plafonds, deadlines, serialisation et ressources."""
from __future__ import annotations

import http.client
import json
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from opencode_pipeline import agent_server as server

TOKEN = "fixture-" + "a" * 40


@pytest.fixture
def http_agent(tmp_path):
    class Handler(server._Handler):
        token = TOKEN
        root = tmp_path
    httpd = server.LimitedHTTPServer(("127.0.0.1", 0), Handler, (3, .15, .35, .2))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
    thread.start()
    yield httpd, tmp_path
    httpd.shutdown()
    httpd.server_close()
    thread.join(2)


def call(httpd, path="/health", payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=3)
    body = None if payload is None else json.dumps(payload)
    try:
        conn.request("GET" if payload is None else "POST", path, body,
                     {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), json.loads(response.read())
    finally:
        conn.close()


def task(root):
    return {"cmd": ["node", "--version"], "cwd": str(root), "timeout": 1}


def wire(httpd, data, shutdown=False):
    with socket.create_connection(("127.0.0.1", httpd.server_port), timeout=2) as sock:
        sock.sendall(data)
        if shutdown:
            sock.shutdown(socket.SHUT_WR)
        sock.settimeout(2)
        chunks = []
        while True:
            part = sock.recv(4096)
            if not part:
                return b"".join(chunks)
            chunks.append(part)


def test_health_contract_does_not_execute(http_agent, monkeypatch):
    httpd, root = http_agent
    run = Mock()
    monkeypatch.setattr(server, "execute", run)
    monkeypatch.setattr(server, "present_secrets", lambda: [])
    status, headers, body = call(httpd)
    assert status == 200 and headers["Connection"] == "close"
    assert body["protocol"] == 3 and body["single_execution"] is True
    # Lot 94 : l'état du confinement cgroup fait partie du contrat.
    assert type(body["cgroup"]["ready"]) is bool and body["cgroup"]["detail"]
    assert body["workspace_root"] == str(root)
    assert body["max_connections"] == 3
    assert body["read_timeout_sec"] == .15
    assert body["request_deadline_sec"] == .35
    assert isinstance(body["tools"]["java"], bool)
    run.assert_not_called()


@pytest.mark.parametrize("name,value", [
    ("AGENT_MAX_CONNECTIONS", "1"), ("AGENT_MAX_CONNECTIONS", "65"),
    ("AGENT_MAX_CONNECTIONS", "3.5"), ("AGENT_MAX_CONNECTIONS", "nan"),
    ("AGENT_READ_TIMEOUT_SEC", "0"), ("AGENT_REQUEST_DEADLINE_SEC", "inf"),
    ("AGENT_WRITE_TIMEOUT_SEC", "121"), ("AGENT_READ_TIMEOUT_SEC", "bad"),
])
def test_invalid_settings_fail_closed(name, value):
    with pytest.raises(ValueError):
        server.server_limits({name: value})


def test_valid_settings_and_defaults():
    assert server.server_limits({}) == (8, 5, 15, 10)
    assert server.server_limits({"AGENT_MAX_CONNECTIONS": "2", "AGENT_READ_TIMEOUT_SEC": ".1",
        "AGENT_REQUEST_DEADLINE_SEC": "300", "AGENT_WRITE_TIMEOUT_SEC": "120"}) == (2, .1, 300, 120)


def test_body_idle_timeout_408_no_execution(http_agent, monkeypatch):
    httpd, _ = http_agent
    run = Mock()
    monkeypatch.setattr(server, "execute", run)
    started = time.monotonic()
    response = wire(httpd, (f"POST /run HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\n"
                           "Content-Length: 100\r\n\r\n{").encode())
    assert b"408" in response and time.monotonic() - started < 1.5
    run.assert_not_called()


def test_short_body_400(http_agent, monkeypatch):
    httpd, _ = http_agent
    run = Mock()
    monkeypatch.setattr(server, "execute", run)
    response = wire(httpd, (f"POST /run HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\n"
                           "Content-Length: 100\r\n\r\n{").encode(), True)
    assert b"400" in response
    run.assert_not_called()


@pytest.mark.parametrize("phase", ["header", "body"])
def test_wall_deadline_stops_slow_drip(http_agent, monkeypatch, phase):
    httpd, _ = http_agent
    run = Mock()
    monkeypatch.setattr(server, "execute", run)
    with socket.create_connection(("127.0.0.1", httpd.server_port), timeout=2) as sock:
        start = (b"GET /health HTTP/1.0\r\nX-slow: " if phase == "header" else
                 (f"POST /run HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\n"
                  "Content-Length: 10000\r\n\r\n").encode())
        sock.sendall(start)
        started = time.monotonic()
        for _ in range(14):
            try:
                sock.sendall(b"x")
            except OSError:
                break
            time.sleep(.05)  # chacun avant idle .15, total dépasse .35
        sock.settimeout(1)
        try:
            while sock.recv(4096):
                pass
        except (ConnectionResetError, BrokenPipeError):
            pass
        assert time.monotonic() - started < 1.5
    run.assert_not_called()


def test_bounded_connections_refuse_then_recover(http_agent):
    httpd, _ = http_agent
    sockets = []
    try:
        # Augmenter idle pour remplir tous les slots sans une course au timeout.
        httpd.read_timeout = 2
        httpd.request_deadline = 3
        for _ in range(3):
            sock = socket.create_connection(("127.0.0.1", httpd.server_port), timeout=2)
            sock.sendall(b"GET /health HTTP/1.0\r\nX: ")
            sockets.append(sock)
        time.sleep(.1)
        response = wire(httpd, b"GET /health HTTP/1.0\r\n\r\n")
        assert b"503" in response and b"Retry-After: 1" in response
    finally:
        for sock in sockets:
            sock.close()
    for _ in range(50):
        try:
            if call(httpd)[0] == 200:
                break
        except (OSError, json.JSONDecodeError):
            pass
        time.sleep(.02)
    else:
        pytest.fail("slots non libérés")


def test_busy_run_refused_and_health_available(http_agent, monkeypatch):
    httpd, root = http_agent
    entered, release = threading.Event(), threading.Event()
    count = []
    def fake(*args):
        count.append(1)
        entered.set()
        assert release.wait(2)
        return {"returncode": 0}
    monkeypatch.setattr(server, "_execute", fake)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(call, httpd, "/run", task(root))
        assert entered.wait(1)
        try:
            status, headers, body = call(httpd, "/run", task(root))
            assert status == 503 and headers["Retry-After"] == "1"
            assert "attente" in body["error"]
            assert call(httpd)[2]["busy"] is True
        finally:
            release.set()
        assert first.result()[0] == 200
    assert count == [1] and not server._EXECUTION.locked()
    assert call(httpd, "/run", task(root))[0] == 200


@pytest.mark.parametrize("error", [RuntimeError("fixture"), KeyboardInterrupt(), SystemExit(3)])
def test_mutex_released_even_on_interruption(monkeypatch, tmp_path, error):
    def fail(*args):
        raise error
    monkeypatch.setattr(server, "_execute", fail)
    with pytest.raises(type(error)):
        server.execute(["node"], tmp_path, 1, {}, True)
    assert not server._EXECUTION.locked()
    monkeypatch.setattr(server, "_execute", lambda *args: {"returncode": 0})
    assert server.execute(["node"], tmp_path, 1, {}, True)["returncode"] == 0


def test_real_child_timeout_then_another_command(tmp_path, monkeypatch):
    import opencode_pipeline.procgroup as groups
    monkeypatch.setattr(groups, "KILL_GRACE_SEC", .05)
    # Lot 111 : la fenêtre de timeout passe de .08 à .5 s — le contrat testé
    # (timeout RÉEL sur un vrai enfant, sortie partielle récupérée, puis
    # reprise sur une commande suivante) est intact ; mais l'ancien .08 s
    # exigeait que fork+exec+import de python se fasse en 80 ms : sur un
    # runner CI chargé (le flaky a été prouvé sur l'état lot 109 pur, worklog
    # Task 115), l'enfant dépassait le timeout AVANT d'avoir écrit « partial »
    # et le test échouait sans aucun défaut du code. .5 s reste un timeout
    # court (le test dure ~0.6 s) tout en tolérant un runner lent.
    first = server.execute([sys.executable, "-c", "import time;print('partial',flush=True);time.sleep(4)"],
                           tmp_path, .5, {}, True)
    assert first["timed_out"] and first["returncode"] == 124 and "partial" in first["stdout"]
    second = server.execute([sys.executable, "-c", "print('next')"], tmp_path, 2, {}, True)
    assert second["returncode"] == 0 and second["stdout"].strip() == "next"


def test_request_timer_cancelled_before_long_execution(http_agent, monkeypatch):
    httpd, root = http_agent
    monkeypatch.setattr(server, "_execute", lambda *args: time.sleep(.55) or {"returncode": 0})
    assert call(httpd, "/run", task(root))[0] == 200


def test_thread_start_failure_releases_slot(http_agent, monkeypatch):
    httpd, _ = http_agent
    left, right = socket.socketpair()
    try:
        with monkeypatch.context() as m:
            m.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("cannot start")))
            with pytest.raises(RuntimeError):
                httpd.process_request(left, ("fixture", 1))
        assert httpd.slots.acquire(False)
        assert httpd.slots.acquire(False)
        assert httpd.slots.acquire(False)
        assert not httpd.slots.acquire(False)
        for _ in range(3):
            httpd.slots.release()
    finally:
        left.close()
        right.close()


def test_second_capture_allocation_failure_cleans_first(monkeypatch, tmp_path):
    original = server._OutputTail
    captures = []
    def construct(*args):
        if captures:
            raise OSError("fd limit")
        capture = original()
        captures.append(capture)
        return capture
    monkeypatch.setattr(server, "_OutputTail", construct)
    with pytest.raises(OSError):
        server.execute(["node"], tmp_path, 1, {}, False)
    assert not captures[0].thread.is_alive()
    assert not server._EXECUTION.locked()


def test_capture_thread_start_failure_closes_descriptors(monkeypatch):
    import os
    before = len(os.listdir("/proc/self/fd"))
    monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("thread limit")))
    with pytest.raises(RuntimeError):
        server._OutputTail()
    assert len(os.listdir("/proc/self/fd")) == before


def test_unauthorized_request_never_runs_and_slot_recovers(http_agent, monkeypatch):
    httpd, _ = http_agent
    run = Mock()
    monkeypatch.setattr(server, "execute", run)
    result = wire(httpd, b"POST /run HTTP/1.0\r\nContent-Length: 100000\r\n\r\n")
    assert b"401" in result
    run.assert_not_called()
    assert call(httpd)[0] == 200


def test_execution_outlives_disconnected_client_but_releases_mutex(http_agent, monkeypatch):
    httpd, root = http_agent
    started, finished = threading.Event(), threading.Event()
    def fake(*args):
        started.set()
        time.sleep(.15)
        finished.set()
        return {"returncode": 0}
    monkeypatch.setattr(server, "_execute", fake)
    body = json.dumps(task(root)).encode()
    sock = socket.create_connection(("127.0.0.1", httpd.server_port), timeout=2)
    sock.sendall((f"POST /run HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\n"
                  f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
    assert started.wait(1)
    sock.close()
    assert finished.wait(1)
    for _ in range(30):
        if not server._EXECUTION.locked():
            break
        time.sleep(.01)
    assert not server._EXECUTION.locked()

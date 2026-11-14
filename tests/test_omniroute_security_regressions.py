"""Tests de comportement sans demon Docker et sans actions dangereuses."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _stub(path: Path, code: str):
    path.write_text("#!/bin/sh\n" + code)
    path.chmod(0o755)


def test_egress_failure_never_removes_containers(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "docker.calls"
    _stub(bindir / "docker", 'echo "$*" >> "$FAKE_LOG"\nexit 55\n')
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_LOG": str(log)}
    result = subprocess.run(["make", "--no-print-directory", "egress-up"], cwd=ROOT,
                            env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert len(log.read_text().splitlines()) == 1
    assert "compose -f docker-compose.egress.yml up -d --build egress-proxy" in log.read_text()


@pytest.mark.parametrize("ip,rc,actions", [
    ("10.20.0.2", 0, []),
    ("10.20.0.3", 1, ["iptables -F OUTPUT", "ip6tables -F OUTPUT", "kill -TERM 1"]),
    ("", 1, ["iptables -F OUTPUT", "ip6tables -F OUTPUT", "kill -TERM 1"]),
])
def test_healthcheck_on_ip_change(tmp_path, ip, rc, actions):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "actions.log"
    target = tmp_path / "omniroute-target-ip"
    target.write_text("10.20.0.2\n")
    _stub(bindir / "getent", 'test -n "$FAKE_IP" || exit 2\nprintf "%s STREAM omniroute\n" "$FAKE_IP"\n')
    for name in ("iptables", "ip6tables"):
        _stub(bindir / name, f'echo "{name} $*" >> "$FAKE_LOG"\n')
    src = (ROOT / "config/relay/healthcheck.sh").read_text()
    assert "kill -TERM 1" in src
    # kill est un builtin du shell : remplace le signal pour ne jamais tuer le vrai PID 1 du runner.
    safe = src.replace("/tmp/omniroute-target-ip", str(target)).replace(
        "kill -TERM 1", "echo 'kill -TERM 1' >> \"$FAKE_LOG\"")
    script = tmp_path / "healthcheck.sh"
    script.write_text(safe)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
           "FAKE_LOG": str(log), "FAKE_IP": ip}
    result = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == rc
    assert (log.read_text().splitlines() if log.exists() else []) == actions

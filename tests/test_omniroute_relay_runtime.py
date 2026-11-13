"""Validation réseau réelle, facultative, du relais Nginx fail-closed.

Aucun téléchargement d'image : le test n'est exécuté que sur demande explicite
avec une image relais déjà disponible localement et un Docker Engine isolé.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import uuid

import pytest

_ENABLED = os.environ.get("OPENCODE_RELAY_DOCKER_TEST") == "1"
_IMAGE = os.environ.get("OMNIROUTE_RELAY_TEST_IMAGE", "")
pytestmark = pytest.mark.skipif(
    not _ENABLED, reason="test Docker opt-in (OPENCODE_RELAY_DOCKER_TEST=1)",
)


def _docker(*args: str, check: bool = True, timeout: int = 25) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], check=check, capture_output=True, text=True, timeout=timeout,
    )


def _fake_upstream(name: str, network: str, image: str) -> None:
    config = (
        'printf "pid /tmp/fixture.pid; events {} http { server { listen 20128; '
        'location / { return 200 fixture-ok; } } }" > /tmp/fixture.conf; '
        'exec nginx -c /tmp/fixture.conf -g "daemon off;"'
    )
    _docker(
        "run", "--pull", "never", "-d", "--name", name, "--network", network,
        "--network-alias", "omniroute", "--entrypoint", "/bin/sh",
        image, "-ec", config,
    )


def _network_ip(container: str, network: str) -> str:
    info = json.loads(_docker("inspect", container).stdout)[0]
    return info["NetworkSettings"]["Networks"][network]["IPAddress"]


def _wait_running(name: str, *, running: bool, seconds: int = 12) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = _docker("inspect", "-f", "{{.State.Running}}", name, check=False)
        if result.returncode == 0 and (result.stdout.strip() == "true") == running:
            return
        time.sleep(0.4)
    pytest.fail(f"Le conteneur {name} n'atteint pas l'etat running={running}")


def test_relay_firewall_and_dashboard_without_internet_pull():
    """Vérifie dans un réseau isolé l'accès OmniRoute et le rejet de l'egress."""
    if not _IMAGE:
        pytest.fail("Définir OMNIROUTE_RELAY_TEST_IMAGE avec une image déjà construite")
    assert _docker("image", "inspect", _IMAGE, check=False).returncode == 0, (
        "Image relais absente localement : aucune tentative de pull n'est autorisée"
    )
    assert _docker("info", check=False).returncode == 0, "Docker Engine indisponible"

    suffix = uuid.uuid4().hex[:12]
    internal = f"relay-int-{suffix}"
    external = f"relay-ext-{suffix}"
    upstream = f"relay-upstream-{suffix}"
    rogue = f"relay-rogue-{suffix}"
    relay = f"relay-under-test-{suffix}"
    created_networks: list[str] = []
    created_containers: list[str] = []
    try:
        _docker("network", "create", "--driver", "bridge", "--internal", internal)
        created_networks.append(internal)
        _docker("network", "create", "--driver", "bridge", external)
        created_networks.append(external)

        _fake_upstream(upstream, internal, _IMAGE)
        created_containers.append(upstream)
        _fake_upstream(rogue, external, _IMAGE)
        created_containers.append(rogue)
        _wait_running(upstream, running=True)
        _wait_running(rogue, running=True)

        # --pull never interdit toute récupération, même si la résolution locale change.
        _docker(
            "create", "--name", relay, "--pull", "never", "--network", internal,
            "--cap-drop", "ALL", "--cap-add", "NET_ADMIN", "--cap-add", "SETUID",
            "--cap-add", "SETGID", "--cap-add", "CHOWN", "--read-only",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=32m",
            "--security-opt", "no-new-privileges:true", _IMAGE,
        )
        created_containers.append(relay)
        _docker("start", relay)
        _wait_running(relay, running=True)
        # Ajout d'une interface à sortie Internet : le pare-feu doit tout de même bloquer.
        _docker("network", "connect", external, relay)

        # Nginx est accessible en local ; l'upstream de test est sur le réseau privé.
        response = _docker("exec", relay, "wget", "-qT3", "-O-", "http://127.0.0.1:8080/")
        assert "fixture-ok" in response.stdout

        v4 = _docker("exec", relay, "iptables", "-S", "OUTPUT").stdout
        v6 = _docker("exec", relay, "ip6tables", "-S", "OUTPUT").stdout
        upstream_ip = _network_ip(upstream, internal)
        assert "-P OUTPUT DROP" in v4
        assert "-P OUTPUT DROP" in v6
        assert f"-d {upstream_ip}/32" in v4
        rogue_ip = _network_ip(rogue, external)
        denied = _docker(
            "exec", relay, "wget", "-qT2", "-O-", f"http://{rogue_ip}:20128/",
            check=False, timeout=12,
        )
        assert denied.returncode != 0, "Le relais peut joindre un hôte non autorisé"
        internet = _docker(
            "exec", relay, "wget", "-qT2", "-O-", "http://1.1.1.1/",
            check=False, timeout=12,
        )
        assert internet.returncode != 0, "Le relais peut joindre Internet directement"

        # Processus Nginx PID 1 (après su-exec) doit être non-root.
        expected_uid = int(_docker("exec", relay, "id", "-u", "nginx").stdout.strip())
        status = _docker("exec", relay, "cat", "/proc/1/status").stdout
        uid_line = next(line for line in status.splitlines() if line.startswith("Uid:"))
        assert int(uid_line.split()[1]) == expected_uid != 0

        # Suppression de l'upstream : le healthcheck déclenche l'arrêt fermé.
        _docker("rm", "-f", upstream)
        created_containers.remove(upstream)
        health = _docker(
            "exec", relay, "/usr/local/bin/secure-relay-healthcheck", check=False,
        )
        assert health.returncode != 0
        _wait_running(relay, running=False)
    finally:
        for container in reversed(created_containers):
            _docker("rm", "-f", container, check=False)
        for network in reversed(created_networks):
            _docker("network", "rm", network, check=False)

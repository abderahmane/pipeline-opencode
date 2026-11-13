"""Contrats statiques de l'overlay OmniRoute et de son ACL egress."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_omniroute_has_a_dedicated_squid_identity_and_allowlist():
    squid = (ROOT / "docker/egress-proxy/squid.conf").read_text()
    compose = (ROOT / "docker-compose.egress.yml").read_text()
    allowlist = ROOT / "docker/egress-proxy/allowlist-omniroute.txt"
    assert "acl from_omniroute src 10.213.0.50" in squid
    assert 'acl allowed_omniroute dstdomain "/etc/squid/allowlist-omniroute.txt"' in squid
    assert "http_access allow from_omniroute allowed_omniroute" in squid
    assert squid.index("http_access allow from_omniroute") < squid.index("http_access deny all")
    assert str(allowlist.relative_to(ROOT)) in compose
    assert allowlist.is_file()
    text = allowlist.read_text()
    assert ".gitlab.com" not in text and "api.telegram.org" not in text


def test_omniroute_is_not_connected_to_the_egress_network():
    compose = (ROOT / "docker-compose.omniroute.yml").read_text()
    omniroute = compose.split("  omniroute:\n", 1)[1].split("\nvolumes:", 1)[0]
    assert "pipeline-internal:" in omniroute
    assert "ipv4_address: 10.213.0.50" in omniroute
    assert "egress:" not in omniroute
    assert "HTTP_PROXY: http://egress-proxy:3128" in omniroute
    assert 'PROXY_FAIL_OPEN: "false"' in omniroute


def test_agent_uses_omniroute_only_when_the_overlay_is_loaded():
    agent = (ROOT / "docker-compose.agent.yml").read_text()
    overlay = (ROOT / "docker-compose.omniroute.yml").read_text()
    assert "omniroute" not in agent
    assert "omniroute:" in overlay.split("  redis:", 1)[0]
    assert "NO_PROXY: localhost,127.0.0.1,omniroute" in overlay
    assert ":/home/node/.config/opencode:ro" in overlay


def test_agent_loads_omniroute_only_when_requested():
    makefile = (ROOT / "Makefile").read_text()
    assert "COMPOSE_AGENT = $(COMPOSE_EGRESS) -f docker-compose.agent.yml" in makefile
    assert "ifeq ($(OMNIROUTE),1)" in makefile
    assert "COMPOSE_AGENT += -f docker-compose.omniroute.yml" in makefile


def test_omniroute_api_key_is_explicitly_forwarded_to_opencode():
    example = (ROOT / ".env.agent.example").read_text()
    assert "PIPELINE_AGENT_ENV_ALLOW_EXTRA=OMNIROUTE_API_KEY" in example
    assert "OMNIROUTE_API_KEY=oma_live_..." in example


def test_omniroute_uses_documented_single_port_and_data_dir():
    compose = (ROOT / "docker-compose.omniroute.yml").read_text()
    assert 'PORT: "20128"' in compose
    assert "DASHBOARD_PORT:" not in compose
    assert "DATA_DIR: /app/data" in compose
    assert "- omniroute-data:/app/data" in compose
    assert '"node", "healthcheck.mjs"' in compose

def test_all_omniroute_networks_are_internal():
    egress = (ROOT / "docker-compose.egress.yml").read_text()
    omniroute = (ROOT / "docker-compose.omniroute.yml").read_text()
    dashboard = (
        ROOT / "docker-compose.omniroute-dashboard.yml"
    ).read_text()

    assert "pipeline-internal:" in egress
    assert "internal: true" in egress

    assert "omniroute-private:" in omniroute
    assert "internal: true" in omniroute

    assert "omniroute-dashboard:" in dashboard
    assert "internal: true" in dashboard
    assert 'enable_ip_masquerade: "false"' in dashboard


def test_omniroute_dashboard_overlay_is_loaded():
    makefile = (ROOT / "Makefile").read_text()

    assert (
        "COMPOSE_AGENT += -f docker-compose.omniroute-dashboard.yml"
        in makefile
    )

    compose_omniroute = next(
        line for line in makefile.splitlines()
        if line.startswith("COMPOSE_OMNIROUTE =")
    )
    assert "-f docker-compose.omniroute-dashboard.yml" in compose_omniroute


def test_omniroute_up_starts_dashboard_relay():
    """Le dashboard doit exister aussi après `make omniroute-up` seul."""
    makefile = (ROOT / "Makefile").read_text()
    assert (
        "omniroute-up: egress-up\n"
        "\t$(COMPOSE_OMNIROUTE) up -d omniroute omniroute-dashboard-relay"
    ) in makefile


def test_dashboard_relay_restarts_with_compose_managed_omniroute():
    """Un redéploiement Compose relance le relais et re-résout son IP."""
    dashboard = (ROOT / "docker-compose.omniroute-dashboard.yml").read_text()
    relay = dashboard.split("  omniroute-dashboard-relay:\n", 1)[1]
    relay = relay.split("\nnetworks:\n", 1)[0]
    assert (
        "    depends_on:\n"
        "      omniroute:\n"
        "        condition: service_healthy\n"
        "        restart: true\n"
    ) in relay
    # Evite un test vert en local mais rouge dans l'image de test (/app).
    image_test = (ROOT / "Dockerfile.test").read_text()
    assert "COPY config/relay/entrypoint.sh ./config/relay/entrypoint.sh" in image_test
    entrypoint = (ROOT / "config/relay/entrypoint.sh").read_text()
    assert 'getent ahostsv4 omniroute' in entrypoint
    assert 'iptables -P OUTPUT DROP' in entrypoint
    assert 'ip6tables -P OUTPUT DROP' in entrypoint
    assert (
        'iptables -A OUTPUT -d "$TARGET_IP"/32 -p tcp --dport 20128 -j ACCEPT'
        in entrypoint
    )


def test_agent_up_starts_relay_in_omniroute_mode():
    makefile = (ROOT / "Makefile").read_text()
    assert "AGENT_SERVICES += omniroute-dashboard-relay" in makefile
    assert "$(COMPOSE_AGENT) up -d $(AGENT_SERVICES)" in makefile


def test_omniroute_image_explicit_and_no_pull():
    compose = (ROOT / "docker-compose.omniroute.yml").read_text()
    omniroute = compose.split("  omniroute:\n", 1)[1].split("\nvolumes:", 1)[0]
    assert "${OMNIROUTE_IMAGE:?" in omniroute
    assert "pull_policy: never" in omniroute
    assert "diegosouzapw/omniroute:latest" not in omniroute


def test_relay_healthcheck_on_ip_change():
    dockerfile = (ROOT / "config/relay/Dockerfile").read_text()
    entrypoint = (ROOT / "config/relay/entrypoint.sh").read_text()
    healthcheck = (ROOT / "config/relay/healthcheck.sh").read_text()
    assert "COPY healthcheck.sh" in dockerfile and "HEALTHCHECK" in dockerfile
    assert "COPY config/relay/healthcheck.sh" in (ROOT / "Dockerfile.test").read_text()
    assert '"$TARGET_IP" > /tmp/omniroute-target-ip' in entrypoint
    for expected in ("getent ahostsv4 omniroute", "iptables -F OUTPUT", "ip6tables -F OUTPUT", "kill -TERM 1"):
        assert expected in healthcheck

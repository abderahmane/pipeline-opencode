"""Réseau sortant filtré (lot 15), côté pipeline.

Le filtrage est fait par Docker, pas par ce module : avec docker-compose.egress.yml, le
conteneur du pipeline n'est relié qu'à un réseau `internal` (aucune route vers Internet) et ne
sort que par le proxy Squid `egress-proxy`, qui n'autorise que les domaines de
docker/egress-proxy/allowlist.txt. HTTPS_PROXY n'est qu'un aiguillage : si l'agent le retire,
il n'a plus de réseau du tout.

Ce module lit le proxy configuré, le transmet à Maven (qui ignore HTTPS_PROXY) et fournit les
sondes de `--check-config`.
"""
from __future__ import annotations

import os
import socket
import tempfile
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit
from xml.sax.saxutils import escape


def proxy_url(environ: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if environ is None else environ
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = (env.get(key) or "").strip()
        if value:
            return value
    return None


def proxy_host_port(url: str) -> tuple[str, int]:
    parts = urlsplit(url if "://" in url else "http://" + url)
    return parts.hostname or "", parts.port or 3128


def maven_settings_xml(url: str, no_proxy: str = "") -> str:
    host, port = proxy_host_port(url)
    non_proxy = "|".join(h.strip() for h in no_proxy.split(",") if h.strip())
    extra = f"<nonProxyHosts>{escape(non_proxy)}</nonProxyHosts>" if non_proxy else ""
    blocks = [
        f"    <proxy><id>pipeline-{proto}</id><active>true</active><protocol>{proto}</protocol>"
        f"<host>{escape(host)}</host><port>{port}</port>{extra}</proxy>"
        for proto in ("https", "http")
    ]
    return "<settings>\n  <proxies>\n" + "\n".join(blocks) + "\n  </proxies>\n</settings>\n"


def maven_proxy_args(environ: Mapping[str, str] | None = None, directory: Path | None = None) -> list[str]:
    """`-gs <fichier>` portant le proxy pour `mvn` ; [] sans proxy. Les settings utilisateur
    (~/.m2/settings.xml : miroirs...) restent lus."""
    env = os.environ if environ is None else environ
    url = proxy_url(env)
    if not url:
        return []
    path = Path(directory or tempfile.gettempdir()) / "opencode-pipeline-maven-proxy.xml"
    path.write_text(maven_settings_xml(url, env.get("NO_PROXY") or env.get("no_proxy") or ""), encoding="utf-8")
    return ["-gs", str(path)]


def gradle_proxy_args(environ: Mapping[str, str] | None = None) -> list[str]:
    """Propriétés système `-D…` portant le proxy pour `gradle` ; [] sans proxy. Gradle ignore HTTP(S)_PROXY :
    sans elles, la résolution des dépendances et des plugins échoue derrière Squid."""
    env = os.environ if environ is None else environ
    url = proxy_url(env)
    if not url:
        return []
    host, port = proxy_host_port(url)
    args = [f"-D{proto}.{key}={value}" for proto in ("https", "http") for key, value in (("proxyHost", host), ("proxyPort", port))]
    non_proxy = "|".join(h.strip() for h in (env.get("NO_PROXY") or env.get("no_proxy") or "").split(",") if h.strip())
    if non_proxy:
        args += [f"-D{proto}.nonProxyHosts={non_proxy}" for proto in ("https", "http")]
    return args


def direct_connection_possible(host: str, port: int = 443, timeout: float = 3.0) -> bool:
    """True si `host:port` est joignable SANS proxy (le réseau interne devrait l'empêcher)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def proxy_allows(url: str, host: str, port: int = 443, timeout: float = 5.0) -> bool | None:
    """CONNECT host:port via le proxy : True si accepté (200), False si refusé, None si proxy injoignable."""
    phost, pport = proxy_host_port(url)
    try:
        with socket.create_connection((phost, pport), timeout=timeout) as sock:
            sock.settimeout(timeout)
            authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            sock.sendall(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode("ascii"))
            line = sock.recv(256).split(b"\r\n", 1)[0].decode("latin-1")
    except OSError:
        return None
    parts = line.split()
    return len(parts) >= 2 and parts[1] == "200"

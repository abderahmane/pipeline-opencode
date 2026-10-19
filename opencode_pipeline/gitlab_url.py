"""Adresse unique de GitLab : HTTPS, port et préfixe d'installation optionnels.

Aucun identifiant dans l'URL ; aucune valeur invalide n'est citée dans les erreurs.
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import quote, urlsplit, urlunsplit

DEFAULT_GITLAB_URL = "https://gitlab.com"


def normalize_gitlab_url(value: str) -> str:
    error = "GITLAB_URL invalide : HTTPS sans identifiants, query ni fragment ; chemin d'installation uniquement."
    if (not isinstance(value, str) or not value or value != value.strip()
            or not value.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in value)
            or any(c in value for c in ("\\", "%", "?", "#"))):
        raise ValueError(error)
    try:
        parts = urlsplit(value)
        port = parts.port
        host = parts.hostname
        if (parts.scheme != "https" or not host or parts.username is not None or parts.password is not None
                or (port is not None and not 0 < port <= 65535) or parts.netloc.endswith(":")):
            raise ValueError(error)
        if ":" in host:
            ipaddress.IPv6Address(host)  # Les adresses IPv6 doivent être entre crochets dans l'URL.
            authority = f"[{host.lower()}]"
        else:
            if (len(host) > 253 or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                                     for label in host.split("."))):
                raise ValueError(error)
            authority = host.lower()
        path = parts.path.rstrip("/")
        if parts.path not in ("", "/") and (parts.path.startswith("//") or "//" in parts.path
                or any(not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", segment)
                       for segment in path.split("/")[1:])):
            raise ValueError(error)
        if any(segment.lower() in ("api", "v4") for segment in path.split("/")):
            raise ValueError(error)  # URL d'installation, pas /api/v4.
        if port is not None and port != 443:
            authority += f":{port}"
        return urlunsplit(("https", authority, path, "", ""))
    except (ValueError, TypeError) as exc:
        raise ValueError(error) from exc


def api_url(base_url: str) -> str:
    return normalize_gitlab_url(base_url) + "/api/v4"


def repo_url(base_url: str, namespace: str, repo_name: str) -> str:
    """Quote chaque segment sans autoriser un namespace/repo à sortir du préfixe."""
    if (not namespace or not repo_name or "/" in repo_name
            or any(part in ("", ".", "..") for part in namespace.split("/") + [repo_name])
            or any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in namespace + repo_name)):
        raise ValueError("Chemin de dépôt GitLab invalide.")
    path = "/".join(quote(part, safe="") for part in namespace.split("/") + [repo_name])
    return f"{normalize_gitlab_url(base_url)}/{path}.git"


def valid_web_url(value: object, base_url: str) -> bool:
    """Lien MR sous l'installation configurée, jamais vers un autre hôte/port."""
    if not isinstance(value, str) or any(ord(c) < 33 for c in value) or "\\" in value:
        return False
    try:
        parts = urlsplit(value)
        base = urlsplit(normalize_gitlab_url(base_url))
        return (parts.scheme == "https" and parts.hostname == base.hostname
                and (parts.port or 443) == (base.port or 443)
                and parts.username is None and parts.password is None
                and parts.path.startswith(base.path + "/")
                and "%" not in parts.path
                and not any(p in (".", "..") for p in parts.path.split("/")))
    except ValueError:
        return False

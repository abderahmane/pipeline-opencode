"""Protège les secrets du pipeline contre le code qu'il exécute sans lui faire confiance.

Du code non fiable tourne sous le MÊME utilisateur que le pipeline : l'IA
(`opencode run`, pilotée par le texte d'une issue GitLab) et ce qu'elle a pu
écrire (`npm test`, `mvn test`, scripts d'installation npm). Une issue
malveillante (injection de prompt) peut lui faire chercher GITLAB_TOKEN ou
TELEGRAM_BOT_TOKEN pour les exfiltrer.

Deux défenses COMPLÉMENTAIRES — aucune n'est suffisante seule :

1. `untrusted_env()` : l'environnement donné à ces sous-processus ne contient plus
   les secrets (un simple `env` / `printenv` / `process.env` ne les voit pas).
   Lot 73 : c'est désormais une LISTE BLANCHE — seuls les noms connus et sûrs
   (système, proxy, certificats, npm sans identifiants), les préfixes des
   fournisseurs de modèles et les noms explicitement autorisés par l'opérateur
   (`PIPELINE_AGENT_ENV_ALLOW_EXTRA`) passent. Avant le lot 73, une liste noire
   laissait passer des valeurs sensibles sous des noms non couverts (constat
   opérateur : NPM_CONFIG__AUTH, URL de proxy avec identifiant et mot de passe),
   qui revenaient ensuite en clair dans les réponses de l'agent.
2. `deny_proc_inspection()` : sans elle, le sous-processus peut quand même lire
   l'environnement de son parent via /proc/<pid>/environ (vérifié : même
   avec un environnement enfant nettoyé). Marquer le processus du pipeline
   « non dumpable » (PR_SET_DUMPABLE=0) refuse cette lecture à tout autre
   processus du même utilisateur sans privilège (root et CAP_SYS_PTRACE la
   contournent ; Docker n'accorde pas SYS_PTRACE par défaut).

Ce que ça NE couvre PAS : un fichier `.env` lisible sur le disque par le même
utilisateur (en Docker il est passé par --env-file, pas monté), ni un token
inscrit dans l'URL du remote d'un repo (.git/config — voir
`python main.py --check-config`). Pour une isolation complète : lancer l'IA
dans un autre conteneur (fait au lot 16 : docker-compose.agent.yml) ou sous un autre utilisateur, avec un token GitLab
à périmètre minimal.

Lot 29 (R1) : en mono-conteneur, l'indisponibilité de deny_proc_inspection()
REFUSE le run (voir proc_protection_refusal) — c'était un simple avertissement.
"""
from __future__ import annotations

import ctypes
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from . import env_flags

# Variables d'environnement que l'IA et les tests n'ont aucune raison de voir.
SECRET_ENV_VARS = ("GITLAB_TOKEN", "GITHUB_TOKEN", "BITBUCKET_TOKEN", "GITEA_TOKEN", "AZURE_TOKEN", "JIRA_TOKEN", "LINEAR_API_KEY", "AZURE_BOARDS_TOKEN", "TRELLO_KEY", "TRELLO_TOKEN", "ASANA_TOKEN", "CLICKUP_TOKEN", "TELEGRAM_BOT_TOKEN", "SLACK_WEBHOOK_URL", "RESEND_API_KEY", "LOG_VIEWER_PASSWORD")
# Lot 1 : secrets internes, retirés eux aussi de l'environnement non fiable. Pas dans SECRET_ENV_VARS :
# le service agent possède légitimement AGENT_RUNNER_TOKEN (et refuse de démarrer avec les autres).
INTERNAL_SECRET_ENV_VARS = ("AGENT_RUNNER_TOKEN", "PIPELINE_GIT_TOKEN", "SCANNER_RUNNER_TOKEN")

# Lot 29 (R4) : noms qui ressemblent à un secret mais dont la valeur n'en est pas une
# (réglages du pipeline). Même liste que output_redaction._NOT_SECRET, qui ne peut pas
# être importée ici sans cycle ; garder les deux alignées.
SUSPECT_ENV_EXEMPT = frozenset({
    "SECRET_SCAN_ENABLED", "SECRET_SCAN_BLOCKING", "SECRET_SCAN_TIMEOUT_SEC",
    "GITLAB_TOKEN_FILE", "PIPELINE_GIT_ALLOWED_KEYS", "MAX_TOKENS", "TOKEN_LIMIT",
})
_SUSPECT_NAME = re.compile(r"(?:TOKEN|PASSWORD|SECRET|API_KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL)", re.I)

_PR_SET_DUMPABLE = 4


# --- Liste blanche d'environnement (lot 73) -----------------------------------------------------
# Noms conservés par défaut : système, proxy, certificats, npm/node SANS identifiants.
# Tout le reste est retiré, sauf les préfixes de fournisseurs de modèles et les noms
# explicitement autorisés par l'opérateur via PIPELINE_AGENT_ENV_ALLOW_EXTRA (les
# secrets du pipeline restent retirés MÊME s'ils figurent dans cette liste).
AGENT_ENV_KEEP = frozenset({
    # Système
    "PATH", "HOME", "SHELL", "USER", "LOGNAME", "TMPDIR", "TEMP", "TMP",
    "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TZ", "TERM", "HOSTNAME",
    # Proxy (les valeurs, identifiants éventuels compris, sont masquées dans les
    # sorties par output_redaction — _VALUE_NAMES)
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    # Certificats (TLS d'entreprise, registres privés)
    "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "CURL_CA_BUNDLE",
    # npm / Node : réglages sans identifiants (jamais NPM_CONFIG__AUTH, NPM_TOKEN,
    # NODE_AUTH_TOKEN — l'installation npm des repos privés passe par .npmrc local
    # ou PIPELINE_AGENT_ENV_ALLOW_EXTRA)
    "NPM_CONFIG_REGISTRY", "NPM_CONFIG_CACHE", "NPM_CONFIG_STRICT_SSL",
    "NPM_CONFIG_LOGLEVEL", "NPM_CONFIG_UPDATE_NOTIFIER", "NPM_CONFIG_FUND",
    "NPM_CONFIG_AUDIT", "NPM_CONFIG_PROGRESS", "NO_UPDATE_NOTIFIER",
    "NODE_NO_WARNINGS", "NODE_COMPILE_CACHE",
    # Flutter / Dart : emplacements du SDK et du cache pub (aucun identifiant)
    "FLUTTER_ROOT", "PUB_CACHE", "FLUTTER_SUPPRESS_ANALYTICS", "DART_SUPPRESS_ANALYTICS", "CI",
    # Dossiers standards (état opencode, caches)
    "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    # Affichage
    "NO_COLOR", "FORCE_COLOR",
})
# Préfixes conservés : fournisseurs de modèles IA et outils du pipeline (les clés
# de modèles sont le MÉTIER de l'enfant ; les autres variables de ces familles
# sont des réglages d'endpoint, jamais des secrets du pipeline).
AGENT_ENV_KEEP_PREFIXES = (
    "OPENAI_", "ANTHROPIC_", "GOOGLE_", "GEMINI_", "GROQ_", "MISTRAL_",
    "DEEPSEEK_", "OPENROUTER_", "XAI_", "AZURE_", "COHERE_", "PERPLEXITY_",
    "TOGETHER_", "FIREWORKS_", "HF_", "HUGGINGFACE_", "OLLAMA_", "VLLM_",
    "OPENCODE_", "ECC_", "AGENTSHIELD_",
)
# Lot 73 : échappatoire opérateur — noms supplémentaires autorisés (séparés par
# virgules ou espaces). Les secrets du pipeline restent retirés MÊME listés ici.
ALLOW_EXTRA_ENV_VAR = "PIPELINE_AGENT_ENV_ALLOW_EXTRA"
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def allow_extra_env_names(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Noms explicitement autorisés par l'opérateur (`PIPELINE_AGENT_ENV_ALLOW_EXTRA`).
    Entrées vides ignorées ; la validité des noms est vérifiée par config (Config).
    Lue dans l'environnement SOURCE (paramètre) pour rester testable."""
    source = os.environ if environ is None else environ
    raw = source.get(ALLOW_EXTRA_ENV_VAR, "")
    return frozenset(name for name in (part.strip() for part in re.split(r"[,\s]+", raw)) if name)


def untrusted_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copie de l'environnement (par défaut os.environ) restreinte à la LISTE BLANCHE.

    Lot 73 : liste blanche (auditeur : « une liste blanche des variables autorisées
    serait plus sûre »). Sont conservés : `AGENT_ENV_KEEP`, les préfixes
    `AGENT_ENV_KEEP_PREFIXES` (fournisseurs de modèles, outils du pipeline) et les
    noms de `PIPELINE_AGENT_ENV_ALLOW_EXTRA`. Les secrets du pipeline
    (SECRET_ENV_VARS, INTERNAL_SECRET_ENV_VARS) ne passent JAMAIS, même via la
    liste d'extension. Une variable nécessaire mais hors liste est coupée :
    --check-config liste ce qui est retiré, l'opérateur l'autorise explicitement
    (choix tracé) au lieu d'un passage par défaut."""
    source = os.environ if environ is None else environ
    extra = allow_extra_env_names(source)
    never = set(SECRET_ENV_VARS) | set(INTERNAL_SECRET_ENV_VARS)
    return {
        key: value for key, value in source.items()
        if key not in never
        and (key in AGENT_ENV_KEEP or key.startswith(AGENT_ENV_KEEP_PREFIXES) or key in extra)
    }


def dropped_env_names(environ: Mapping[str, str] | None = None) -> list[str]:
    """Noms qui ne passent PAS la liste blanche (pour --check-config : visibilité de
    la migration, sans valeurs). Les secrets du pipeline (retirés volontairement)
    ne figurent pas dans cette liste."""
    source = os.environ if environ is None else environ
    kept = untrusted_env(source)
    never = set(SECRET_ENV_VARS) | set(INTERNAL_SECRET_ENV_VARS)
    return sorted(key for key in source if key not in never and key not in kept)


def commandes_affichees() -> bool:
    """Lot 30 : SHOW_COMMANDS=true — chaque commande exécutée par le pipeline est
    affichée en INFO, redigée (jamais de secret : les valeurs sensibles voyagent par
    l'environnement, jamais par argv, et les motifs connus de token sont neutralisés).
    Désactivé par défaut : c'est un aide au débogage, pas un mode d'exploitation.
    Lot 68 : lecture par le parseur strict env_flags.env_bool — « on » reste vrai
    comme avant, mais une valeur malformée lève ValueError au lieu d'être ignorée
    en silence ; Config() valide déjà la variable au démarrage, ce lecteur n'est
    donc qu'un second rempart fail-closed."""
    # DEV_MODE (devmode.py) implique l'affichage des commandes : tout voir pour déboguer.
    return env_flags.env_bool("SHOW_COMMANDS", False) or env_flags.env_bool("DEV_MODE", False)


def deny_proc_inspection() -> bool:
    """Interdit aux autres processus du même utilisateur de lire la mémoire et
    l'environnement de CE processus (/proc/<pid>/environ, /proc/<pid>/mem).

    Retourne True si la protection est active, False si elle est indisponible
    (hors Linux). À appeler une fois, avant de lancer le moindre sous-processus
    non fiable."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        result: int = libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)
    except (OSError, AttributeError):
        return False
    return result == 0


def proc_protection_refusal(agent_mode: bool, allow_unprotected: bool) -> str | None:
    """Décision du lot 29 (R1) après un échec de deny_proc_inspection() : raison de
    refuser de lancer du code non fiable, ou None si le lancement reste acceptable.

    - mode agent (lot 16) : le code non fiable tourne dans l'autre conteneur, /proc
      local n'est plus la frontière — simple avertissement côté appelant ;
    - ALLOW_UNPROTECTED_PROC=true : contournement EXPLICITE (développement hors Linux,
      noyau restreint), même avertissement ;
    - sinon (mono-conteneur) : refus. Avant le lot 29, l'échec n'était qu'un
      avertissement : le pipeline tournait avec ses secrets lisibles via /proc."""
    if agent_mode or allow_unprotected:
        return None
    return ("protection /proc indisponible sur cette plateforme : en mono-conteneur, "
            "l'IA pourrait lire les secrets du pipeline via /proc/<pid>/environ")


def write_state_file(path: Path, text: str) -> None:
    """Motif d'écriture durci des fichiers d'état du pipeline (lot 29, R3).

    Un seul motif pour heartbeat, issues rejetées, marqueur watchdog... :
    - O_NOFOLLOW : un lien symbolique posé là où le pipeline attend son fichier
      d'état n'est pas suivi (ELOOP) — l'IA travaille dans DATA_DIR et a pu écrire ;
    - mode 0600 à la création ET sur un fichier existant (fchmod) : les anciens
      fichiers créés en 0644 par une version antérieure sont resserrés au passage ;
    - écriture complète + fsync avant de rendre la main.
    Lève OSError en cas d'échec : l'appelant décide si c'est bloquant."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | nofollow | cloexec, 0o600)
    try:
        os.fchmod(fd, 0o600)
        data = text.encode("utf-8")
        while data:
            written = os.write(fd, data)
            data = data[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def suspect_secret_env_vars(environ: Mapping[str, str] | None = None) -> list[str]:
    """Noms de variables d'environnement qui RESSEMBLENT à un secret (même famille de
    mots-clés que la redaction) et passent la liste blanche.

    Lot 29 (R4) : ces noms sont signalés au démarrage — jamais leurs valeurs.
    Lot 73 : la liste blanche retient déjà les clés de fournisseurs (préfixes) ; ce
    contrôle ne concerne plus que les noms suspects autorisés via
    PIPELINE_AGENT_ENV_ALLOW_EXTRA — un choix opérateur conscient, mais affiché."""
    source = os.environ if environ is None else environ
    covered = set(SECRET_ENV_VARS) | set(INTERNAL_SECRET_ENV_VARS) | SUSPECT_ENV_EXEMPT
    return sorted(name for name in source if name not in covered and _SUSPECT_NAME.search(name))


# --- conteneur durci (lot 14) ----------------------------------------------------------------
# Options `docker run` attendues → option à ajouter si elle manque.
HARDENING_FLAGS = {
    "read_only_root": "--read-only",
    "no_capabilities": "--cap-drop=ALL",
    "no_new_privileges": "--security-opt=no-new-privileges",
}


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _status_field(status: str, name: str) -> str | None:
    for line in status.splitlines():
        key, _, value = line.partition(":")
        if key == name:
            return value.strip()
    return None


def _root_mount_options(mountinfo: str) -> set[str] | None:
    """Options du montage de `/` (le dernier, donc celui que voit le processus)."""
    options: set[str] | None = None
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) > 5 and fields[4] == "/":
            options = set(fields[5].split(","))
    return options


def container_hardening(status: str | None = None, mountinfo: str | None = None) -> dict[str, bool | None]:
    """Protections du conteneur courant : `/` en lecture seule (--read-only), aucune capacité
    dans l'ensemble limitant (--cap-drop=ALL : CapBnd nul ; CapEff est déjà nul pour un
    utilisateur non root, il ne prouve rien) et no-new-privileges. None = indéterminable
    (hors Linux). `status` / `mountinfo` : contenu de /proc/self/status et /proc/self/mountinfo."""
    status = _read_text("/proc/self/status") if status is None else status
    mountinfo = _read_text("/proc/self/mountinfo") if mountinfo is None else mountinfo
    result: dict[str, bool | None] = {key: None for key in HARDENING_FLAGS}
    if status:
        bounding = _status_field(status, "CapBnd")
        if bounding is not None:
            try:
                result["no_capabilities"] = int(bounding, 16) == 0
            except ValueError:
                pass
        no_new_privs = _status_field(status, "NoNewPrivs")
        if no_new_privs is not None:
            result["no_new_privileges"] = no_new_privs == "1"
    if mountinfo:
        options = _root_mount_options(mountinfo)
        if options is not None:
            result["read_only_root"] = "ro" in options
    return result

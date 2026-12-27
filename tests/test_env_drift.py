"""Dérive code ↔ .env.example (lot 37, point 7).

Chaque variable d'environnement consommée par le code (Python + log-viewer.js) doit être
documentée dans un des fichiers `.env*.example` (entrée active ou EXEMPLE commenté) — ou
figurer explicitement dans une des deux listes ci-dessous, chacune avec sa justification.
Réciproquement, chaque clé documentée doit être consommée par le code ou par une
composition Docker. Ce test est le gardien anti-dérive de l'audit du lot 35 : il devient
automatique. Job CI dédié : `env-drift` (.gitlab-ci.yml)."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Variables consommées via une CONSTANTE ou un nom passé en variable (invisibles du
# scan regex), avec leur point de consommation réel.
# Réglages du moteur V2 lus sous scripts/, hors des dossiers balayés. Chaque nom
# est revérifié dans le fichier cité : la liste ne peut pas masquer un fantôme.
_V2_SCRIPT_SETTINGS = {
    "V2_TELEGRAM_TOKEN": "scripts/v2_ext_operational_runner.py",
    "V2_GITHUB_READ_TOKEN": "scripts/v2_ext_issue_intake.py",
    "ECC_AGENT_MODELS": "scripts/v2_actions.py",
    "ECC_DISABLED_HOOKS": "scripts/v2_actions.py",
    "ECC_MODEL_COMMAND": "scripts/v2_actions.py",
    "ECC_MODEL_PLAN": "scripts/v2_actions.py",
    "ECC_MODEL_TDD": "scripts/v2_actions.py",
    "ECC_NATIVE_COMMANDS": "scripts/v2_actions.py",
    "ECC_TDD_MODE": "scripts/v2_actions.py",
    "ECC_TDD_REFACTOR": "scripts/v2_actions.py",
    "ECC_TDD_REQUIRED": "scripts/v2_actions.py",
    "OPENCODE_API_KEY": "scripts/v2_actions.py",
    "OPENCODE_AUTH_JSON": "scripts/v2_actions.py",
    "OPENROUTER_API_KEY": "scripts/v2_actions.py",
    "V2_ALLOWED_PATHS": "scripts/v2_actions.py",
    "V2_AUTO_PREPARE": "scripts/v2_actions.py",
    "V2_CHECKPOINT_KEY": "scripts/v2_actions.py",
    "V2_ECC_EVIDENCE_SHA256": "scripts/v2_actions.py",
    "V2_MAX_CALLS": "scripts/v2_actions.py",
    "V2_MAX_CORRECTIONS": "scripts/v2_actions.py",
    "V2_NEW_PATHS": "scripts/v2_actions.py",
    "V2_PROVIDER_BASE_URL": "scripts/v2_actions.py",
    "V2_QUALIFIED_CACHE_DIR": "scripts/v2_actions_cache.py",
    "V2_RESOLUTION_COMMIT": "scripts/v2_actions.py",
    "V2_REVIEW_CALLS": "scripts/v2_actions.py",
    "V2_REVIEW_SECONDS": "scripts/v2_actions.py",
    "V2_REWORK_EXISTING": "scripts/v2_actions.py",
    "V2_SECONDS": "scripts/v2_actions.py",
    "V2_TEST_PROFILES": "scripts/v2_actions.py",
    "V2_TEST_TIMEOUT": "scripts/v2_actions.py",
    "V2_VM_ENV_FILE": "scripts/v2_vm_issue.py",
    "V2_VM_IDENTITY": "scripts/v2_vm_issue.py",
    "V2_VM_PORT": "scripts/v2_vm_issue.py",
    "V2_VM_PYTHON": "scripts/v2_vm_issue.py",
}

_INDIRECT_CONSUMED = {
    "PIPELINE_CGROUP_VERSION": "v2_platform_policy.VERSION_ENV (cgroup du démon V2 LIVE)",
    "V2_ALLOW_AMD64_EMULATION": "v2_platform_policy.EMULATION_ENV (émulation amd64 explicite)",
    "V2_PREFLIGHT_LIVE_CONFIG": "trusted v2_actions dry-run validation settings mapping",
    "DESIGN_REVIEW_FORMAT_RETRY": "trusted scripts/v2_actions.review_options (V2 only)",
    "DESIGN_REVIEW_MODE": "trusted scripts/v2_actions.review_options and v2_design_review.validate_options (V2 only)",
    "V2_CENTRAL_CONFIG_JSON": "trusted v2_actions mapping consumed by v2_ext_central_model_policy.preflight",
    "V2_REQUIRE_QUALIFIED_IMAGES": "trusted GitHub/local settings mapping in v2_actions",

    "AGENT_RUNNER_URL": "agent_runner.URL_ENV (lot 16)",
    "AGENT_RUNNER_TOKEN": "agent_runner.TOKEN_ENV (lot 16)",
    "SCANNER_RUNNER_TOKEN": "security_scan.TOKEN_ENV (jeton du service scanner, Semgrep/Trivy)",
    "AGENT_PERMISSIONS_ENABLED": "agent_permissions.ENV_ENABLED (lot 20)",
    "AGENT_BASH_DENY": "agent_permissions.ENV_EXTRA_DENY (lot 20)",
    "AGENT_ALLOW_GIT_WRITE": "agent_permissions.ENV_ALLOW_GIT_WRITE (lot 20)",
    "PIPELINE_AGENT_RULES": "agent_permissions.ENV_RULES (lot 20)",
    "OPENCODE_LOG_MAX_BYTES": "bounded_log.output_limits (sorties bornées)",
    "OPENCODE_RETURN_MAX_BYTES": "bounded_log.output_limits (sorties bornées)",
    "MODEL_PROBE_TIMEOUT_SEC": "startup_check._env_seconds (lot 37)",
    "CHROMIUM_PROBE_TIMEOUT_SEC": "startup_check._env_seconds (lot 37)",
    "PIPELINE_GIT_HOOKS": "git_ops._HOOKS_ENV_VAR (lot 16)",
    "PIPELINE_GIT_ALLOWED_KEYS": "git_ops (lot 16, clés git autorisées)",
    "PIPELINE_CGROUP_KILL": "cgroups.CGROUP_KILL_ENV (lot 73, lu via env_flags.env_bool)",
    "PIPELINE_CGROUP_REQUIRED": "cgroups.CGROUP_REQUIRED_ENV (lot 84, lu via env_flags.env_bool)",
    "PIPELINE_CGROUP_ROOT": "cgroups.CGROUP_ROOT_ENV (lot 73)",
    "PIPELINE_AGENT_ENV_ALLOW_EXTRA": "hardening.ALLOW_EXTRA_ENV_VAR (lot 73, liste blanche d'env)",
    "GIT_AUTHOR_NAME": "identité git des commits du pipeline (lue par git)",
    "GIT_AUTHOR_EMAIL": "identité git des commits du pipeline (lue par git)",
    "GIT_COMMITTER_NAME": "identité git des commits du pipeline (lue par git)",
    "GIT_COMMITTER_EMAIL": "identité git des commits du pipeline (lue par git)",
    "ANTHROPIC_API_KEY": "clé provider IA consommée par opencode DANS le conteneur agent",
    "OPENAI_API_KEY": "clé provider IA consommée par opencode DANS le conteneur agent",
    "LOG_HISTORY_FILE": "interpolation ${...} de docker-compose.logs.yml (chemin de l'historique)",
    "LOG_VIEWER_PUBLISH_PORT": "interpolation ${...} des ports de docker-compose.logs.yml",
    "DEV_PROMPT_MAX_CHARS": "devmode.PROMPT_MAX_ENV (mode développement : longueur maximale d'un prompt journalisé)",
    "STATUS_LABEL_TODO": "statuses._SPEC (libellés de statut des issues, lus via statuses.load)",
    "STATUS_LABEL_IN_PROGRESS": "statuses._SPEC (libellés de statut des issues, lus via statuses.load)",
    "STATUS_LABEL_TO_TEST": "statuses._SPEC (libellés de statut des issues, lus via statuses.load)",
    "STATUS_LABEL_ERROR": "statuses._SPEC (libellés de statut des issues, lus via statuses.load)",
    "SCANNER_MEM_LIMIT": "interpolation ${...} de mem_limit/memswap_limit de docker-compose.scanner.yml (défaut 2g dans le compose)",
    "OMNIROUTE_API_KEY": "clé cliente lue indirectement par OpenCode via {env:OMNIROUTE_API_KEY}; transmise au sous-processus uniquement par PIPELINE_AGENT_ENV_ALLOW_EXTRA (overlay OmniRoute facultatif)",
    "CGROUP_DELEGUE": "interpolation ${...} des montages cgroup v2 des docker-compose agent/egress (lot 84/85, défaut dans le compose)",
}
_INDIRECT_CONSUMED |= {name: f"moteur V2 : {path}" for name, path in _V2_SCRIPT_SETTINGS.items()}

# Variables consommées et VOLONTAIREMENT hors .env.example (décision de l'audit lot 35 :
# réglages techniques internes, sans intérêt à régler pour un utilisateur).
_TECHNICAL_VARS = {
    "V2_LOCAL_ISSUE": "transmise par la cible make run-agent au lanceur ; jamais un réglage .env",
    "V2_LOCAL_DRY_RUN": "transmise par make ; l'autorisation LIVE doit rester explicite",
    "V2_LOCAL_PUBLISH": "transmise par make ; la publication doit rester explicite",
    "V2_LOCAL_ENV_FILE": "transmise par make (V2_ENV_FILE)",
    "V2_LOCAL_BACKEND": "transmise par make (V2_BACKEND)",
    "V2_VM_USER": "backend VM optionnel, réglage shell documenté dans docs/v2/VM-LOCAL.md",
    "V2_VM_REPO": "backend VM optionnel, réglage shell documenté dans docs/v2/VM-LOCAL.md",
    "GITHUB_ACTIONS": "indicateur GitHub Actions ; LIVE hébergé uniquement avec réservation durable vérifiée",
    "RUNNER_ENVIRONMENT": "identité du runner GitHub injectée par Actions",
    "RUNNER_TEMP": "répertoire temporaire privé du runner Actions",
    "GITHUB_EVENT_NAME": "type de déclenchement injecté par Actions",
    "GITHUB_REPOSITORY": "identité du dépôt injectée par Actions",
    "GITHUB_REF": "référence source injectée par Actions",
    "GITHUB_WORKFLOW_REF": "identité du workflow injectée par Actions",
    "GITHUB_SHA": "commit source injecté par Actions",
    "GITHUB_RUN_ID": "identité du run injectée par Actions",
    "GITHUB_RUN_ATTEMPT": "tentative injectée par Actions ; LIVE refuse les relances",
    "GITHUB_OUTPUT": "fichier des outputs de step GitHub Actions",
    "GITHUB_TOKEN": "jeton Actions éphémère limité aux étapes du registre de quota",
    "V2_GITHUB_E2E_DAY": "opt-in opérateur manuel ou daté du pilote hébergé, variable GitHub uniquement",
    "V2_GITHUB_E2E_BUDGET": "plafond réservé par campagne hébergée, variable GitHub uniquement",
    "AGENT_ROLE": "posée par Dockerfile.scanner / docker-compose.scanner.yml (service scanner : semgrep et trivy seulement) ; jamais un réglage opérateur",
    "CHROME_BIN": "surcharge du binaire Chromium (check-config, agent)",
    "XDG_CONFIG_HOME": "emplacement de la config opencode",
    "NPM_TOOLS_DIR": "dossier des outils npm du lockfile (lot 14)",
    "OPENCODE_CONFIG": "fichier de config opencode additionnel (débogage)",
    "OPENCODE_CONFIG_DIR": "dossier de config opencode additionnel — installation d'ECC (README)",
    "OPENCODE_CONFIG_CONTENT": "configuration inline générée en interne pour les sondes; préflight V2 refuse toute valeur externe",
    "LOT9_FIXTURE_TOKEN": "jeton synthétique unique généré par le pilote V2, réservé au Gateway de recette ; jamais une variable opérateur",
    "LOT9_FIXTURE_CANARY": "nonce aléatoire synthétique du détecteur de fuite V2, créé par le pilote de recette",
    "LOT9_FIXTURE_CASE": "nom de cellule de recette V2 choisi par le pilote, jamais une configuration de production",
    "LOT9_FIXTURE_RUN": "identifiant du run synthétique V2 pour corrélation du ledger, généré par le pilote",
    "OPENCODE_V2_EXPECTED_VERSION": "version attendue épinglée par Dockerfile.opencode-v2; pas un réglage de production",
    "AGENTSHIELD_VERSION": "sonde de version du smoke_test",
    "REPRO_ROOT": "racine du dépôt à sonder pour les repros opérateur (scripts/repro_lot8x_*.py, commités au lot 85)",
    "REPO_LOT84": "cible d'arbre du repro opérateur scripts/repro_lot84_bloquants_securite.py (commité au lot 85)",
    "FAUX_COMPTEUR": "compteur d'appels du faux opencode du repro opérateur scripts/repro_lot91_sonde_echauffement.py (commité au lot 91)",
    "FAUX_DODO": "durée du blocage simulé par le faux opencode du repro opérateur scripts/repro_lot91_sonde_echauffement.py (commité au lot 91)",
    "FAUX_CONFIG": "config résolue renvoyée par le faux opencode du repro opérateur scripts/repro_lot91_sonde_echauffement.py (commité au lot 91)",
    "FAUX_ARCHIVE": "archive factice servie par le faux wget du repro opérateur scripts/repro_lot92_gitleaks_reseau.py (commité au lot 92)",
    "FAUX_ECHECS": "nombre d'appels en échec simulés par le faux wget du repro opérateur scripts/repro_lot92_gitleaks_reseau.py (commité au lot 92)",
    "FAUX_FENETRE": "durée de la panne temporelle simulée par le faux wget du repro opérateur scripts/repro_lot92_gitleaks_reseau.py (commité au lot 92)",
    "PATH": "préfixé par le repro opérateur scripts/repro_lot92_gitleaks_reseau.py pour placer le faux wget en tête (commité au lot 92)",
    "HOME": "profil de l'utilisateur du conteneur (git/opencode le lisent au runtime) — le smoke test y restaure l'échauffement quand le tmpfs durci le masque (lot 94)",
    "OPENCODE_WARM_HOME": "dossier de l'archive d'échauffement de opencode écrite au build (lot 94, défaut /opt/opencode-warm ; surcharge des tests/repro)",
    "FAUX94_COMPTEUR": "compteur d'appels du faux opencode du repro opérateur scripts/repro_lot94_warm_home.py (commité au lot 94)",
    "FAUX94_ECHECS": "compteur d'échecs (code 1) du faux opencode du repro opérateur scripts/repro_lot94_warm_home.py (commité au lot 94)",
    "FAUX94_CONFIG": "config résolue renvoyée par le faux opencode du repro opérateur scripts/repro_lot94_warm_home.py (commité au lot 94)",
    "FAUX94_ECHEC_CHAUD": "simule un opencode défaillant même réchauffé — échec fermé maintenu (repro opérateur scripts/repro_lot94_warm_home.py, commité au lot 94)",
    "FAUX_MODE": "mode du démon simulé (stale / residu / sain) par le faux docker du repro opérateur scripts/repro_lot96_egress_stale.py (commité au lot 96)",
    "FAUX_ETAT": "dossier d'état (compteurs, purges, déconnexions) du faux docker du repro opérateur scripts/repro_lot96_egress_stale.py (commité au lot 96)",
    "FAUX_JOURNAL": "journal des invocations du faux docker du repro opérateur scripts/repro_lot96_egress_stale.py (commité au lot 96)",
    "PIPELINE_GIT_TOKEN": "porteur du jeton pour le credential helper ÉPHÉMÈRE de l'étape « Clone les repos » du job pipeline (.github/workflows/pipeline.yml, lot 110 — miroir de git_ops._git_auth_env : le jeton ne va NI dans l'URL NI dans argv) ; jamais un réglage opérateur",
    "REPONSE_FICHIER": "CHEMIN du fichier temporaire portant le corps de la réponse GitLab, transmis EN ENVIRONNEMENT au filtre python de l'étape sonde (.github/workflows/pipeline.yml, lot 108 — cité par le repro lot 108) ; jamais un réglage opérateur",
    "REPRO_VERBEUX": "interrupteur du repro lot 104 image de test (REPRO_VERBEUX=1 : ajoute la sortie pytest des preuves d'exécution, scripts/repro_lot104_image_test_bash.py) ; jamais un réglage opérateur",
}

_PY_SOURCES = ["main.py", "debug_task.py", "watchdog.py", "smoke_test.py"]
_PY_DIRS = ["opencode_pipeline", "scripts"]
_JS_SOURCES = ["log-viewer.js"]
_EXAMPLES = [".env.example", ".env.agent.example", ".env.logs.example"]
_COMPOSE_GLOBS = ["docker-compose*.yml", "docker/**/*.yml"]

_CONSUMED_RE = [
    re.compile(r"""os\.environ\.get\(\s*["']([A-Z][A-Z0-9_]+)["']"""),
    re.compile(r"""os\.environ\[\s*["']([A-Z][A-Z0-9_]+)["']\s*\]"""),
    re.compile(r"""os\.getenv\(\s*["']([A-Z][A-Z0-9_]+)["']"""),
    re.compile(r"""process\.env\.([A-Z][A-Z0-9_]+)"""),
    # Lot 50 : consommation via le lecteur strict env_flags (env_bool/env_choice)
    re.compile(r"""env_flags\.env_bool\(\s*["']([A-Z][A-Z0-9_]+)["']"""),
    re.compile(r"""env_flags\.env_choice\(\s*["']([A-Z][A-Z0-9_]+)["']"""),
    # Lot 76 : consommation via le lecteur strict _env_float (nombres décimaux,
    # valeurs invalides refusées au démarrage)
    re.compile(r"""_env_float\(\s*["']([A-Z][A-Z0-9_]+)["']"""),
]


def _consumed_from_code() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    patterns = list(_PY_SOURCES)
    for folder in _PY_DIRS:
        patterns.extend(str(p.relative_to(ROOT)) for p in sorted((ROOT / folder).glob("*.py")))
    patterns.extend(_JS_SOURCES)
    for relative in patterns:
        text = (ROOT / relative).read_text(encoding="utf-8")
        for regex in _CONSUMED_RE:
            for match in regex.finditer(text):
                found.setdefault(match.group(1), set()).add(relative)
    return found


def _documented_keys() -> dict[str, set[str]]:
    """Clés présentes dans les .env*.example, entrée ACTIVE ou exemple COMMENTÉ."""
    documented: dict[str, set[str]] = {}
    for name in _EXAMPLES:
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                stripped = stripped.lstrip("#").strip()
            match = re.match(r"^([A-Z][A-Z0-9_]+)\s*=", stripped)
            if match:
                documented.setdefault(match.group(1), set()).add(name)
    return documented


def _compose_keys() -> set[str]:
    keys: set[str] = set()
    for pattern in _COMPOSE_GLOBS:
        for path in ROOT.glob(pattern):
            keys |= set(re.findall(r"^\s*-?\s*([A-Z][A-Z0-9_]+)\s*[:=]", path.read_text(encoding="utf-8"), re.M))
    return keys


def test_every_consumed_variable_is_documented():
    consumed = _consumed_from_code()
    documented = _documented_keys()
    compose = _compose_keys()
    known = set(documented) | compose | set(_INDIRECT_CONSUMED) | set(_TECHNICAL_VARS)
    missing = {name: files for name, files in consumed.items() if name not in known}
    assert not missing, (
        "variables consommées par le code mais absentes des .env*.example "
        "(ajoute-les aux exemples ou à _TECHNICAL_VARS/_INDIRECT_CONSUMED avec justification) : "
        + ", ".join(f"{name} ({sorted(files)[0]})" for name, files in sorted(missing.items()))
    )


def test_every_documented_variable_is_used():
    consumed = _consumed_from_code()
    documented = _documented_keys()
    compose = _compose_keys()
    used = set(consumed) | compose | set(_INDIRECT_CONSUMED)
    ghosts = {name: files for name, files in documented.items() if name not in used}
    assert not ghosts, (
        "variables documentées dans les .env*.example mais consommées NULLE PART "
        "(fantômes : retire-les ou documente leur consommation) : "
        + ", ".join(f"{name} ({sorted(files)[0]})" for name, files in sorted(ghosts.items()))
    )


def test_technical_vars_have_a_justification():
    # Garde-fou contre l'abandon des listes : chaque variable technique ou indirecte
    # doit porter une justification non vide (sinon l'écart redevient muet).
    for name, why in _TECHNICAL_VARS.items():
        assert why.strip(), f"{name} : justification absente"
    for name in _INDIRECT_CONSUMED:
        assert _INDIRECT_CONSUMED[name].strip(), f"{name} : justification absente"


def test_lot37_variables_are_documented():
    documented = _documented_keys()
    for name in ("TASK_RATE_LIMIT_REQUEUE_MAX", "TASK_RATE_LIMIT_BACKOFF_SEC",
                 "MODEL_PROBE_ENABLED", "CHROMIUM_PROBE_ENABLED", "ECC_INTEGRITY_CHECK"):
        assert name in documented, f"{name} : absente de .env.example (lot 37)"


def test_v2_script_settings_are_really_read():
    for name, relative in _V2_SCRIPT_SETTINGS.items():
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert re.search(rf"['\"]{name}['\"]", source), f"{name} : absent de {relative}"

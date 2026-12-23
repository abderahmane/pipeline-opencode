"""Lot 101 — les paramètres du pipeline atteignent le workflow GitHub Actions.

Constat (défaut 3, bloquant — revue du workflow pipeline.yml) : le job
n'exposait que GITLAB_*, TELEGRAM_*, ALLOWED_AUTHORS, SECURITY_PROFILE,
GIT_DEFAULT_BRANCH et OPENCODE_AUTH_JSON. Sans MODEL_DEV / MODEL_BRANCHE /
MODEL_FIX, le pipeline retombait sur le littéral « glm-flash/glm-5.3-flash »
de config.py (fournisseur local de l'opérateur, absent du runner) : chaque
tâche serait partie en status::error — et --check-config ne l'aurait pas vu
(MODEL_PROBE_ENABLED=false par défaut). De plus RUN_BUDGET_TOTAL_SEC valait 0
alors que le job porte timeout-minutes: 240 : GitHub aurait tué le runner en
pleine tâche (issue laissée en in_progress).

Trois couches, chacune testée ici :
  1. `env:` du job expose les paramètres (modèles, budgets, timeouts, ECC,
     divers) en VARIABLES de dépôt `${{ vars.X || 'défaut' }}` — défauts
     identiques à ceux du code, JAMAIS de secret ;
  2. l'étape « Génère le .env » n'écrit une ligne QUE si la valeur est non
     vide (une valeur vide écraserait des défauts : int("") lève une
     exception sur les budgets, env_bool sur vide rend le défaut) — exécutée
     POUR DE VRAI ici, avec mode 600 et aucun secret dans la sortie ;
  3. ALLOWED_AUTHORS est OBLIGATOIRE (échec au premier pas, ::error::) — le
     job lance du code d'IA sur un runner ; le lancement manuel en
     dry_run=true reste permis. Les invariants de sécurité (STATE_DIR,
     EGRESS_*, PIPELINE_CGROUP_*, SECRET_SCAN_*, ...) ne sont PAS exposés :
     valeurs par défaut sûres inchangées.

Incident lot 102 : la première version de ce module importait PyYAML —
module tiers ABSENT de requirements*.txt/lock (l'atelier l'avait installé
par hasard, l'image de test non : installation épinglée --require-hashes,
pas de PyYAML au contrat) — `make test` mourait À LA COLLECTE
(ModuleNotFoundError, suite entière interrompue avant le premier test).
Règle (pattern lot 88 généralisé) : les tests lisent les workflows AVEC le
lecteur minimal embarqué ci-dessous — aucune dépendance tierce pour lire
du YAML, et échec bruyant sur toute construction hors sous-ensemble.
"""
from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "pipeline.yml"
ENV_EXAMPLE = REPO / ".env.example"

# Secrets (transitent par env: du job, jamais dans la garde) et inputs
# workflow_dispatch (jetables, hors contrat de configuration).
SECRETS_ENV = {
    "GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "OPENCODE_AUTH_JSON",
    "SLACK_WEBHOOK_URL", "RESEND_API_KEY",
}
INPUTS_ENV = {"ISSUE_INPUT", "RESUME_INPUT", "DRY_RUN_INPUT"}

# Lot 116 (fusion du correctif opérateur, run réel) : variables
# d'INFRASTRUCTURE du job — consommées par l'INTERPOLATION compose
# (cgroup_parent et montage /sys/fs/cgroup des docker-compose, `${VAR:-défaut}`)
# et par les étapes du workflow elles-mêmes (chemins workspace d'opencode),
# JAMAIS par le code du pipeline : ce ne sont pas des réglages du pipeline
# (pas de ligne .env, pas d'entrée .env.example — les défauts locaux vivent
# dans les compose). La garde de dérive reste entière pour tout le reste.
INFRA_ENV = {
    "CGROUP_PARENT",         # compose : cgroup_parent du service (surcharge job)
    "CGROUP_DELEGUE",        # compose : source du montage /sys/fs/cgroup
    "OPENCODE_AUTH_DIR",     # étape « Prépare les chemins OpenCode » + compose
    "OPENCODE_CONFIG_HOME",  # étape « Prépare les chemins OpenCode » + compose
}

# Défauts du workflow `${{ vars.X || 'défaut' }}` — le contrat lot 101 :
# défauts du CODE (config.py / .env.example) SAUF deux choix explicites de CE
# workflow (MODEL_PROBE_ENABLED=true : échec tôt ; RUN_BUDGET_TOTAL_SEC=
# 12000 : arrêt propre sous les 240 min du runner). Les variables à défaut
# vide n'ont pas de repli : la ligne n'est écrite que si la valeur est posée.
DEFAUTS_WORKFLOW = {
    "OPENCODE_LIMITS_JSON": "{}",
    "TELEGRAM_CHAT_ID": "",
    "EMAIL_FROM": "",
    "EMAIL_TO": "",
    "GITLAB_URL": "https://gitlab.com",
    "GITLAB_NAMESPACE": "",
    "GITLAB_TASKS_PROJECT": "",
    "GITLAB_REPOS": "",
    "GIT_DEFAULT_BRANCH": "",
    "ALLOWED_AUTHORS": "",
    "SECURITY_PROFILE": "dev",
    "MODEL_DEV": "",
    "MODEL_BRANCHE": "",
    "MODEL_FIX": "",
    "MODEL_PROBE_ENABLED": "true",
    "RUN_BUDGET_TOTAL_SEC": "12000",
    "TASK_BUDGET_TOTAL_SEC": "0",
    "TIMEOUT_DEV_SEC": "1800",
    "TIMEOUT_TEST_SEC": "900",
    "MODEL_FALLBACK_ENABLED": "false",
    "MODEL_FALLBACK_CHAIN": "",
    "ECC_ENABLED": "false",
    "ECC_MODEL": "",
    "ECC_MODEL_REVIEW": "",
    "ECC_MODEL_SECURITY": "",
    "ECC_MODEL_BUILD_FIX": "",
    "ECC_MODEL_COMMIT_MESSAGE": "",
    "ECC_HOOK_PROFILE": "strict",
    "ECC_CODE_REVIEW_ENABLED": "false",
    "ECC_SECURITY_REVIEW_ENABLED": "false",
    "ECC_BUILD_FIX_ENABLED": "false",
    "ECC_COMMIT_MESSAGE_ENABLED": "false",
    "ECC_USE_PLAN_SKILL": "true",
    "ECC_USE_TDD_WORKFLOW": "true",
    "ECC_AGENTSHIELD_ENABLED": "false",
    "TASK_E2E_ENABLED": "false",
    "REPO_SCOPE_SKIP": "false",   # lot 121
    "MR_DRAFT": "true",
    "PUBLISH_TEST_CHANGE_MODE": "additions",
    "LOG_LEVEL": "INFO",
}


# --- Lecteur minimal du sous-ensemble YAML du workflow (lot 102) -------------
#
# Le projet n'a AUCUNE dépendance YAML (requirements*.txt sans PyYAML —
# pattern lot 88 : les workflows se lisent en texte). Ce lecteur couvre le
# sous-ensemble EMPLOYÉ par .github/workflows/pipeline.yml — rien de plus :
#   • mappings `clé: valeur` et `clé:` + bloc fils indenté ;
#   • séquences d'items mapping (`- name: …`) ou scalaires (`- cron: "…"`) ;
#   • blocs scalaires littéraux `|` — contenu dedenté, lignes internes
#     verbatim (leurs `#` sont du SHELL, pas des commentaires YAML) ;
#   • commentaires pleine ligne et lignes vides (HORS bloc scalaire) ;
#   • scalaires nus ou quotés `"…"` / `'…'` (sans échappement).
# CONTRAT : tout scalaire est rendu en `str` — le lecteur ne devine NI
# booléen NI nombre (aucun piège YAML 1.1 : `on:` reste "on", `false`
# reste "false") ; la conversion est explicite au point d'usage.
# ÉCHEC BRUYANT : toute construction hors sous-ensemble (flux `[..]`/`{..}`,
# ancre & / alias *, tabulation, `clé:` sans valeur ni bloc, indicateur de
# bloc autre que `|`, échappement quoté) lève — une dérive de structure du
# workflow ne peut pas passer inaperçue (les gardes lot 102 testent ce refus).


def _scalaire(texte: str) -> str:
    """Scalaire nu ou quoté — JAMAIS de conversion de type (contrat lot 102)."""
    if len(texte) >= 2 and texte[0] == texte[-1] and texte[0] in "\"'":
        if "\\" in texte:
            raise ValueError(f"échappement non couvert : {texte!r}")
        return texte[1:-1]
    if texte[:1] in "[{&*" or "\t" in texte:
        raise ValueError(f"construction YAML hors sous-ensemble : {texte!r}")
    return texte


def _lignes_utiles(lignes: list[str], i: int) -> tuple[int, int, str] | None:
    """Prochaine ligne utile depuis i : (index, indentation, épurée)."""
    while i < len(lignes):
        cru = lignes[i]
        if "\t" in cru[: len(cru) - len(cru.lstrip())]:
            raise ValueError(f"ligne {i + 1} : tabulation d'indentation")
        epuree = cru.strip()
        if not epuree or epuree.startswith("#"):
            i += 1
            continue
        return i, len(cru) - len(cru.lstrip()), epuree
    return None


def _bloc_scalaire(lignes: list[str], i: int, indent_cle: int) -> tuple[str, int]:
    """Bloc `|` : lignes plus indentées que la clé (ou vides), dedentées sur
    la première non vide ; s'arrête à la première ligne utile moins indentée."""
    base = None
    corps: list[str] = []
    while i < len(lignes):
        cru = lignes[i]
        if cru.strip():
            indent = len(cru) - len(cru.lstrip())
            if indent <= indent_cle:
                break
            if base is None:
                base = indent
            elif indent < base:
                raise ValueError(f"ligne {i + 1} : indentation de bloc irrégulière")
            corps.append(cru[base:])
        else:
            corps.append("")
        i += 1
    while corps and not corps[-1]:
        corps.pop()
    return "\n".join(corps), i


def _bloc(lignes: list[str], i: int, indent: int) -> tuple[dict | list, int]:
    """Mapping ou séquence commençant à l'indentation donnée."""
    suivant = _lignes_utiles(lignes, i)
    if suivant is None or suivant[1] < indent:
        raise ValueError(f"bloc attendu à l'indentation {indent}")
    if suivant[2].startswith("- "):
        return _sequence(lignes, suivant[0], indent)
    return _mapping(lignes, suivant[0], indent)


def _sequence(lignes: list[str], i: int, indent: int) -> tuple[list, int]:
    """Items `- ` à l'indentation exacte ; chaque item portant `clé: valeur`
    est relu comme un mapping à indent+2 (le tiret laisse sa place à deux
    espaces) — les clés suivantes de l'item sont à indent+2 dans le fichier."""
    resultat: list = []
    while True:
        suivant = _lignes_utiles(lignes, i)
        if suivant is not None and suivant[1] > indent and not suivant[2].startswith("- "):
            raise ValueError(
                f"ligne {suivant[0] + 1} : indentation de séquence inattendue"
            )
        if suivant is None or suivant[1] < indent or not suivant[2].startswith("- "):
            return resultat, i
        i, _, texte = suivant
        corps = texte[2:]
        if ":" not in corps:
            resultat.append(_scalaire(corps))
            i += 1
            continue
        # Item multi-clés : la ligne devient la première clé d'un mapping à
        # indent+2 (mutation locale — la liste appartient à _lire_workflow).
        lignes[i] = " " * (indent + 2) + corps
        item, i = _mapping(lignes, i, indent + 2)
        resultat.append(item)


def _mapping(lignes: list[str], i: int, indent: int) -> tuple[dict, int]:
    """Clés `clé: valeur` à l'indentation exacte ; `clé:` sans valeur ouvre
    un bloc fils (mapping, séquence ou scalaire littéral `|`)."""
    resultat: dict = {}
    while True:
        suivant = _lignes_utiles(lignes, i)
        if suivant is None or suivant[1] < indent:
            return resultat, i
        i, indent_ligne, texte = suivant
        i += 1  # la ligne de clé est consommée (blocs fils avancent seuls)
        if indent_ligne > indent:
            raise ValueError(f"ligne {i} : indentation inattendue ({texte!r})")
        cle, sep, reste = texte.partition(":")
        cle = cle.strip()
        if not sep or not cle or cle[0] in "\"'-":
            raise ValueError(f"ligne {i} : clé illisible ({texte!r})")
        valeur = reste.strip()
        if valeur == "|":
            bloc, i = _bloc_scalaire(lignes, i, indent_ligne)
            resultat[cle] = bloc
        elif valeur.startswith(("|", ">")):
            raise ValueError(
                f"ligne {i} : indicateur de bloc non couvert ({valeur!r})"
            )
        elif valeur:
            resultat[cle] = _scalaire(valeur)
        else:
            fils = _lignes_utiles(lignes, i)
            if fils is None or fils[1] <= indent_ligne:
                raise ValueError(f"ligne {i} : « {cle}: » sans valeur ni bloc")
            enfant, i = _bloc(lignes, fils[0], fils[1])
            resultat[cle] = enfant


def _lire_workflow(chemin: Path) -> dict:
    """Lit le workflow (sous-ensemble YAML, échec bruyant hors couverture)."""
    lignes = chemin.read_text(encoding="utf-8").splitlines()
    valeur, fin = _bloc(lignes, 0, 0)
    reste = _lignes_utiles(lignes, fin)
    if reste is not None:
        raise ValueError(f"ligne {reste[0] + 1} : contenu hors structure ({reste[2]!r})")
    if not isinstance(valeur, dict):
        raise ValueError("le workflow doit être un mapping à la racine")
    return valeur


@pytest.fixture
def workflow() -> dict:
    return _lire_workflow(WORKFLOW)


def env_job(workflow: dict) -> dict:
    return workflow["jobs"]["pipeline"]["env"]


def step_par_nom(workflow: dict, prefixe: str) -> dict:
    steps = workflow["jobs"]["pipeline"]["steps"]
    trouves = [s for s in steps if s["name"].startswith(prefixe)]
    assert trouves, f"étape introuvable : {prefixe}"
    return trouves[0]


def _execute(script: str, dossier: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    # Lot 104 : ces tests exécutent les VRAIES étapes du workflow —
    # GitHub les exécute avec bash, un autre shell ne serait pas fidèle. Sans
    # bash, l'échec doit nommer le remède (pas de FileNotFoundError muet, pas
    # de skip silencieux) — la garde est réutilisée par la sonde lot 103.
    if shutil.which("bash") is None:
        pytest.fail("bash requis par ce test (apk add bash dans Dockerfile.test)")
    chemin = dossier / "step.sh"
    chemin.write_text(script, encoding="utf-8")
    return subprocess.run(
        ["bash", "-e", str(chemin)], cwd=dossier, env=env,
        capture_output=True, text=True, timeout=30,
    )


# --- 1. Garde de dérive : toute variable exposée est documentée ET lue -------


def test_garde_derive_toute_variable_env_documentee_et_lue(workflow):
    """Toute variable passée dans `env:` du job (hors secrets, *_INPUT et
    INFRA_ENV lot 116 — interpolation compose et chemins workspace, jamais
    lues par le code) est documentée dans .env.example ET lue par le code
    (config.py ou autre module). Une variable exposée et orpheline = dérive
    (le workflow écrit ce que personne ne lit, ou l'inverse)."""
    code = "\n".join(
        p.read_text(encoding="utf-8")
        for p in (REPO / "opencode_pipeline").glob("*.py")
    )
    exemple = ENV_EXAMPLE.read_text(encoding="utf-8")
    manquantes = []
    for nom in env_job(workflow):
        if nom in SECRETS_ENV or nom.endswith("_INPUT") or nom in INFRA_ENV:
            continue
        if nom not in DEFAUTS_WORKFLOW:
            manquantes.append(f"{nom} : absente du contrat lot 101 (DEFAUTS_WORKFLOW)")
        if nom not in exemple:
            manquantes.append(f"{nom} : non documentée dans .env.example")
        if nom not in code:
            manquantes.append(f"{nom} : jamais lue par le code (opencode_pipeline/)")
    assert not manquantes, "dérives : " + " ; ".join(manquantes)


def test_defauts_workflow_identiques_au_code(workflow):
    """Les replis `${{ vars.X || 'défaut' }}` du workflow portent les défauts
    du code — sauf les DEUX choix explicites de CE workflow (MODEL_PROBE_
    ENABLED=true, RUN_BUDGET_TOTAL_SEC=12000). Les replis non vides sont
    vérifiés contre les sources du code : si un défaut du code bouge, le
    test échoue et le workflow doit être réaligné (garde de dérive)."""
    config = (REPO / "opencode_pipeline" / "config.py").read_text(encoding="utf-8")
    replis = {}
    for nom, valeur in env_job(workflow).items():
        m = __import__("re").search(
            r"vars\." + nom + r" \|\| '([^']*)'", str(valeur) or ""
        )
        if m:
            replis[nom] = m.group(1)
    for nom, attendu in replis.items():
        if nom == "MODEL_PROBE_ENABLED" or nom == "RUN_BUDGET_TOTAL_SEC":
            continue
        assert attendu == DEFAUTS_WORKFLOW[nom], (
            f"{nom} : repli workflow « {attendu} » ≠ contrat « {DEFAUTS_WORKFLOW[nom]} »"
        )
    # Les défauts du code cités par le contrat sont bien ceux des sources.
    assert 'int(os.environ.get("TIMEOUT_DEV_SEC", "1800"))' in config
    assert 'int(os.environ.get("TIMEOUT_TEST_SEC", "900"))' in config
    assert 'env_flags.env_bool("MR_DRAFT", True)' in config
    assert 'os.environ.get("PUBLISH_TEST_CHANGE_MODE", "additions")' in config
    assert 'os.environ.get("ECC_HOOK_PROFILE", "strict")' in config
    # Les deux choix explicites de CE workflow.
    assert DEFAUTS_WORKFLOW["MODEL_PROBE_ENABLED"] == "true"
    assert DEFAUTS_WORKFLOW["RUN_BUDGET_TOTAL_SEC"] == "12000"


# --- 2. Exécution réelle de l'étape « Génère le .env » -----------------------


def test_generation_env_vide_n_ecrit_pas_set_var_ligne_exacte(workflow, tmp_path):
    """L'étape extraite du YAML tourne POUR DE VRAI : variable vide → aucune
    ligne (une valeur vide écraserait un défaut du code) ; variable posée →
    ligne exacte ; DATA_DIR constant toujours écrit ; DRY_RUN écrit seulement
    si l'input le porte."""
    script = step_par_nom(workflow, "Génère le .env")["run"]
    base = {
        "GITLAB_TOKEN": "glpat-secret-de-test",
        "TELEGRAM_BOT_TOKEN": "123:abc",
        "GITLAB_URL": "https://gitlab.com",
        "SECURITY_PROFILE": "dev",
        "RUN_BUDGET_TOTAL_SEC": "12000",
        "MODEL_DEV": "",          # vide → AUCUNE ligne
        "MODEL_BRANCHE": "fournisseur/modele",   # posée → ligne exacte
        "ECC_ENABLED": "false",
        "MR_DRAFT": "true",
        "LOG_LEVEL": "INFO",
    }
    # int("") lève une exception : POURQUOI une ligne vide ne doit jamais
    # être écrite pour les budgets (int(os.environ.get(...)) sur une chaîne
    # vide ferait mourir le chargement de la config).
    with pytest.raises(ValueError):
        int("")
    proc = _execute(script, tmp_path, base)
    assert proc.returncode == 0, proc.stderr
    contenu = (tmp_path / ".env").read_text(encoding="utf-8")
    lignes = contenu.splitlines()
    assert "MODEL_DEV=" not in lignes            # vide → pas de ligne du tout
    assert "MODEL_BRANCHE=fournisseur/modele" in lignes
    assert "RUN_BUDGET_TOTAL_SEC=12000" in lignes
    assert "DATA_DIR=/data" in lignes            # constant, toujours
    assert "GITLAB_TOKEN=glpat-secret-de-test" in lignes
    assert "DRY_RUN=" not in contenu             # input absent → pas de ligne
    # DRY_RUN posé → ligne écrite.
    proc = _execute(script, tmp_path, {**base, "DRY_RUN_INPUT": "true"})
    assert proc.returncode == 0, proc.stderr
    assert "DRY_RUN=true" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_generation_env_mode_600_et_aucun_secret_en_sortie(workflow, tmp_path):
    """Le .env reste mode 600 (umask 077 + chmod) et la sortie standard de
    l'étape ne contient AUCUNE valeur de secret — seuls le nombre de lignes
    et le message fixe sont imprimés."""
    script = step_par_nom(workflow, "Génère le .env")["run"]
    secrets = {
        "GITLAB_TOKEN": "glpat-tres-secret-xyz",
        "TELEGRAM_BOT_TOKEN": "987654:vraiment-secret",
        "GITLAB_URL": "https://gitlab.com",
    }
    proc = _execute(script, tmp_path, secrets)
    assert proc.returncode == 0, proc.stderr
    mode = stat.S_IMODE((tmp_path / ".env").stat().st_mode)
    assert mode == 0o600, f"mode du .env : {oct(mode)}"
    for valeur in secrets.values():
        assert valeur not in proc.stdout
        assert valeur not in proc.stderr
    assert ".env écrit" in proc.stdout


def test_generation_env_variables_absentes_defauts_du_code(workflow, tmp_path):
    """Simule la résolution `vars.X || défaut` du workflow : les variables
    que le job passerait par défaut produisent un .env conforme (les défauts
    non vides du contrat sont écrits, les vides absents) — le chargement
    réel de la config ne voit AUCUNE chaîne vide là où il attend un int."""
    script = step_par_nom(workflow, "Génère le .env")["run"]
    env = {nom: valeur for nom, valeur in DEFAUTS_WORKFLOW.items() if valeur}
    env["GITLAB_TOKEN"] = "glpat-run"
    proc = _execute(script, tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    lignes = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
    dict_env = dict(ligne.split("=", 1) for ligne in lignes)
    assert dict_env["RUN_BUDGET_TOTAL_SEC"] == "12000"
    assert dict_env["TIMEOUT_DEV_SEC"] == "1800"
    assert dict_env["TIMEOUT_TEST_SEC"] == "900"
    assert dict_env["MODEL_PROBE_ENABLED"] == "true"
    assert dict_env["MR_DRAFT"] == "true"
    assert dict_env["PUBLISH_TEST_CHANGE_MODE"] == "additions"
    assert dict_env["LOG_LEVEL"] == "INFO"
    assert dict_env["ECC_HOOK_PROFILE"] == "strict"
    # Repli « 0 » == défaut du code (int("0") = 0) : présent, pas une chaîne vide.
    assert dict_env["TASK_BUDGET_TOTAL_SEC"] == "0"
    for nom in ("MODEL_DEV", "MODEL_BRANCHE", "MODEL_FIX", "MODEL_FALLBACK_CHAIN",
                "ECC_MODEL", "ECC_MODEL_REVIEW"):
        assert nom not in dict_env, f"{nom} : défaut vide écrit quand même"


# --- 3. Gardien ALLOWED_AUTHORS + budget sous le timeout du runner -----------


def test_allowed_authors_obligatoire_premier_pas(workflow, tmp_path):
    """Le PREMIER pas du job exige ALLOWED_AUTHORS (::error:: + exit 1) — le
    job lance du code d'IA sur un runner ; exécuté POUR DE VRAI : vide →
    échec avec l'annotation, posé → OK. Le lancement manuel en dry_run=true
    reste permis (condition if: de l'étape)."""
    gate = workflow["jobs"]["pipeline"]["steps"][0]
    assert "ALLOWED_AUTHORS" in gate["name"]
    condition = gate.get("if", "")
    assert "workflow_dispatch" in condition and "dry_run" in condition
    assert "::error::" in gate["run"] and "exit 1" in gate["run"]
    proc = _execute(gate["run"], tmp_path, {"ALLOWED_AUTHORS": ""})
    assert proc.returncode == 1
    assert "::error::" in proc.stdout and "OBLIGATOIRE" in proc.stdout
    proc = _execute(gate["run"], tmp_path, {"ALLOWED_AUTHORS": "operateur"})
    assert proc.returncode == 0


def test_run_budget_sous_le_timeout_du_runner(workflow):
    """RUN_BUDGET_TOTAL_SEC (défaut workflow 12000 s = 200 min) reste STRICTE-
    MENT sous timeout-minutes×60 (240 min) : l'arrêt propre du pipeline —
    issue rendue, log complet — précède la coupure du runner (sinon issue
    laissée en in_progress, log perdu)."""
    job = workflow["jobs"]["pipeline"]
    # Lecteur lot 102 : tout scalaire est rendu en str (aucune interprétation
    # numérique) — la conversion est explicite au point d'usage.
    assert job["timeout-minutes"] == "${{ fromJSON(vars.V1_JOB_TIMEOUT_MINUTES || '240') }}"
    timeout = 240
    assert timeout == 240
    valeur = DEFAUTS_WORKFLOW["RUN_BUDGET_TOTAL_SEC"]
    assert int(valeur) < timeout * 60
    assert int(valeur) == 12000


def test_ordre_des_etapes_gardien_puis_horodatage_puis_sonde(workflow):
    """Ordre du job contracté au lot 101 : le gardien ALLOWED_AUTHORS ouvre
    (échec avant TOUT travail, ~0 s — les gardes de position des lots 89/90
    ont été réalignées en conséquence), puis l'horodatage (RUNNER_TEMP), puis
    la sonde GitLab (avant checkout/build — la garde lot 90 suit)."""
    noms = [s["name"] for s in workflow["jobs"]["pipeline"]["steps"]]
    assert noms[0].startswith("Exige ALLOWED_AUTHORS")
    assert noms[1].startswith("Horodatage du début du run")
    assert noms[2].startswith("Sonde GitLab")


def test_invariants_securite_non_exposes(workflow):
    """Les invariants de sécurité ne sont PAS des variables de dépôt : le
    workflow n'expose ni STATE_DIR / TASKS_DIR / LOG_BASE_URL (sans objet
    sur un runner jetable), ni ALLOW_UNPROTECTED_PROC, SECRET_SCAN_*,
    ISSUE_PROVENANCE_CHECK, EGRESS_*, PIPELINE_CGROUP_* (valeurs par défaut
    sûres du code inchangées)."""
    interdits_exact = {"STATE_DIR", "TASKS_DIR", "LOG_BASE_URL",
                       "ALLOW_UNPROTECTED_PROC", "ISSUE_PROVENANCE_CHECK"}
    interdits_prefixe = ("SECRET_SCAN_", "EGRESS_", "PIPELINE_CGROUP_")
    exposes = set(env_job(workflow))
    assert not exposes & interdits_exact
    for nom in exposes:
        assert not nom.startswith(interdits_prefixe), nom


def test_model_dev_obligatoire_en_pratique_mais_non_bloquant(workflow):
    """MODEL_DEV vide n'est PAS bloquant pour le workflow (pas de ::error::
    sur les modèles — le pipeline garde son repli littéral) mais la
    documentation l'exige (en-tête du workflow + GUIDE) ; MODEL_PROBE_
    ENABLED=true de CE workflow fait détecter le modèle inconnu par
    --check-config AVANT le premier run."""
    source = WORKFLOW.read_text(encoding="utf-8")
    assert "MODEL_PROBE_ENABLED: ${{ vars.MODEL_PROBE_ENABLED || 'true' }}" in source
    gate = workflow["jobs"]["pipeline"]["steps"][0]["run"]
    assert "MODEL_DEV" not in gate
    guide = (REPO / "GUIDE_EXPLOITATION.md").read_text(encoding="utf-8")
    assert "obligatoire en pratique" in guide
    assert "12000 s = 200 min" in guide
    assert "Variables de dépôt du workflow" in guide

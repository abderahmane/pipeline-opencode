"""Lot 88 — automatisation GitHub Actions : workflows `pipeline.yml` (lancement
des issues GitLab status::todo) et `ci.yml` (miroir GitHub du .gitlab-ci.yml).

Le dépôt migre sur GitHub (abderahmane/pipeline-opencode, privé) : le
.gitlab-ci.yml existant n'y sert plus à rien et le lancement des issues
status::todo doit être automatisé sans serveur dédié. GitHub Actions ne peut
pas réagir aux événements GitLab — le pipeline EST déjà le poller (sélection
status::todo, verrou DATA_DIR, idempotence) — donc deux déclencheurs :
`workflow_dispatch` (plus de cron : rythme donné par n8n) (manuel, avec --issue N / --resume /
DRY_RUN).

Validations (sans nouvelle dépendance — pas de PyYAML dans l'image de test :
contrôles par motifs précis sur un format que ce lot maîtrise de bout en
bout) :
1. GA-01 — pipeline.yml : déclencheurs cron + dispatch, PAS de push/PR (job
   coûteux qui exécute l'agent IA, pas un check de commit), concurrency sans
   annulation (l'agent peut pousser une MR), permissions moindre privilège,
   secrets uniquement via le contexte GitHub (aucun token en dur), .env
   généré sous umask 077, DRY_RUN=true par défaut en dispatch, validation
   stricte de l'input `issue`, artifacts limités aux logs redigés.
2. GA-02 — ci.yml : miroir fidèle du .gitlab-ci.yml (pytest sur le MÊME
   digest d'image Python pinné, --require-hashes, smoke sur l'image réelle
   durcie), déclenché push/PR.
3. GA-03 — Dockerfile.test copie .github/workflows/ : le garde anti-dérive
   du lot 54 exige que tout fichier lu par la suite pytest soit dans l'image.
"""
from __future__ import annotations

import re
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
WORKFLOW_PIPELINE = RACINE / ".github" / "workflows" / "pipeline.yml"
WORKFLOW_CI = RACINE / ".github" / "workflows" / "ci.yml"
GITLAB_CI = RACINE / ".gitlab-ci.yml"
DOCKERFILE_TEST = RACINE / "Dockerfile.test"

# Secrets du pipeline + notifications optionnelles ; tout autre secret est refusé.
SECRETS_AUTORISES = {
    "GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "OPENCODE_AUTH_JSON",
    "SLACK_WEBHOOK_URL", "RESEND_API_KEY",
}


def _lire(chemin: Path) -> str:
    assert chemin.is_file(), f"{chemin.name} absent de la racine"
    texte = chemin.read_text("utf-8")
    assert texte.strip(), f"{chemin.name} vide"
    return texte


# --------------------------------------------------------------------- GA-01


def test_pipeline_declenche_par_dispatch_seul_sans_cron() -> None:
    """pipeline.yml : plus de cron (GitHub retarde ou saute les schedules) — le rythme vient de n8n via
    `workflow_dispatch` (entrée `sonde`) ; rien d'autre ne le déclenche."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert "workflow_dispatch:" in texte, "lancement manuel (onglet Actions) absent"
    on = texte.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert "schedule:" not in on and "cron:" not in on, "le cron de pipeline.yml doit rester supprimé"
    assert "sonde:" in on and "inputs.sonde == true" in texte, "entrée `sonde` (appel n8n) attendue"


def test_pipeline_pas_de_declenchement_push_ou_pull_request() -> None:
    """Le job exécute l'agent IA (coût, effets distants) : jamais sur un commit."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert not re.search(r"^  push:", texte, re.MULTILINE), (
        "pipeline.yml ne doit pas tourner à chaque push (c'est le rôle de ci.yml)"
    )
    assert not re.search(r"^  pull_request:", texte, re.MULTILINE), (
        "pipeline.yml ne doit pas tourner sur les PR"
    )


def test_pipeline_concurrency_sans_annulation() -> None:
    """Les lancements se mettent en file : l'agent peut être en train de pousser."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert re.search(r"cancel-in-progress:\s*false", texte), (
        "cancel-in-progress doit être false (annuler un run peut couper un push d'agent)"
    )
    assert "concurrency:" in texte and "group:" in texte


def test_pipeline_permissions_moindre_privilege() -> None:
    texte = _lire(WORKFLOW_PIPELINE)
    assert re.search(r"^permissions:", texte, re.MULTILINE)
    assert re.search(r"contents:\s*read", texte), "permissions.contents doit être read"


def test_pipeline_secrets_uniquement_via_contexte_github() -> None:
    """Aucun token en dur ; seuls les secrets documentés sont référencés."""
    texte = _lire(WORKFLOW_PIPELINE)
    # Aucune valeur de token GitLab en dur.
    assert "glpat-" not in texte, "un token GitLab littéral serait commité"
    # Chaque référence secrets.* appartient à la liste documentée.
    references = set(re.findall(r"secrets\.([A-Z_0-9]+)", texte))
    assert references == SECRETS_AUTORISES, (
        f"secrets référencés inattendus : {references ^ SECRETS_AUTORISES}"
    )


def test_pipeline_env_genere_sous_umask_et_jamais_en_artifact() -> None:
    """Le .env naît sous umask 077, chmod 600, et ne part PAS en artifact."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert re.search(r"umask\s+077", texte), "le .env doit être créé sous umask 077"
    assert re.search(r"chmod\s+600\s+\.env", texte), "chmod 600 sur le .env attendu"
    bloc_artifact = re.search(r"upload-artifact@v4.*?if-no-files-found", texte, re.S)
    assert bloc_artifact, "artifact des logs attendu (if: always())"
    segment = bloc_artifact.group(0)
    assert "data/.pipeline-logs/" in segment and "data/.pipeline-history.jsonl" in segment
    assert ".env" not in segment, "le .env (secrets) ne doit jamais être uploadé"
    assert "auth.json" not in segment, "l'auth opencode ne doit jamais être uploadée"


def test_pipeline_dry_run_actif_par_defaut_en_dispatch() -> None:
    """Premier lancement manuel sans risque : DRY_RUN=true coché par défaut."""
    texte = _lire(WORKFLOW_PIPELINE)
    # Le bloc input dry_run avec default: true.
    assert re.search(r"dry_run:\s*\n.*?default:\s*true", texte, re.S), (
        "l'input dry_run doit valoir true par défaut (dispatch sans effet distant)"
    )


def test_pipeline_input_issue_valide_par_le_shell() -> None:
    """--issue N : l'input est validé strictement (chiffres) avant usage."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert re.search(r"\*\[!0-9\]\*", texte), (
        "le case shell doit refuser tout input 'issue' non numérique"
    )
    assert "--issue" in texte and "--resume" in texte


def test_pipeline_documente_le_mecanisme_status_todo() -> None:
    """Le lien issue → pipeline est écrit dans le fichier lui-même."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert "status::todo" in texte, (
        "le workflow doit documenter qu'il lance les issues labelisées status::todo"
    )


# --------------------------------------------------------------------- GA-02


def test_ci_miroir_fidele_du_gitlab_ci() -> None:
    """ci.yml reprend pytest (--require-hashes, même digest) + smoke, sur push/PR."""
    texte_ci = _lire(WORKFLOW_CI)
    texte_gitlab = _lire(GITLAB_CI)
    assert re.search(r"^  push:", texte_ci, re.MULTILINE), "CI sur push attendue"
    assert re.search(r"^  pull_request:", texte_ci, re.MULTILINE), "CI sur PR attendue"
    assert "pytest" in texte_ci, "job test : pytest attendu"
    assert "--require-hashes" in texte_ci, "dépendances verrouillées attendues"
    assert "smoke" in texte_ci, "job smoke (image réelle) attendu"
    # Le MÊME digest Python pinné que .gitlab-ci.yml (pas de dérive d'image CI).
    digest_gitlab = re.search(r"python:3\.12-slim@sha256:[0-9a-f]{64}", texte_gitlab)
    digest_ci = re.search(r"python:3\.12-slim@sha256:[0-9a-f]{64}", texte_ci)
    assert digest_gitlab and digest_ci, "digest de l'image Python CI attendu des deux côtés"
    assert digest_ci.group(0) == digest_gitlab.group(0), (
        "ci.yml doit pinner le même digest python:3.12-slim que .gitlab-ci.yml"
    )


# --------------------------------------------------------------------- GA-03


def test_dockerfile_test_copie_les_workflows_github() -> None:
    """Garde lot 54 : les workflows lus par cette suite sont dans l'image de test."""
    texte = _lire(DOCKERFILE_TEST)
    assert re.search(r"^COPY \.github/workflows/", texte, re.MULTILINE), (
        "Dockerfile.test doit copier .github/workflows/ (garde anti-dérive lot 54)"
    )


# --------------------------------------------------------------------- Cohérence


def test_les_deux_workflows_ont_un_nom_distinct_et_non_vide() -> None:
    pipeline_txt = _lire(WORKFLOW_PIPELINE)
    ci_txt = _lire(WORKFLOW_CI)
    nom_pipeline = re.search(r"^name:\s*(\S+)", pipeline_txt, re.MULTILINE)
    nom_ci = re.search(r"^name:\s*(\S+)", ci_txt, re.MULTILINE)
    assert nom_pipeline and nom_ci, "chaque workflow porte un `name:`"
    assert nom_pipeline.group(1) != nom_ci.group(1), "les noms de workflows doivent différer"

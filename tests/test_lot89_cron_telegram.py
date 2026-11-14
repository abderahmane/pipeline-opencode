"""Lot 89 — cron ajusté et notification Telegram de fin de run (GitHub).

Le lot 88 a livré le workflow `pipeline.yml` avec un cron toutes les 30
minutes et AUCUNE supervision de fin de run. Trois manques, corrigés ici :
1. GA-04 — le cadence 30 min est trop gourmande pour un dépôt privé : chaque
   run reconstruit l'image (~2,5 Go) et le pipeline traite TOUTES les issues
   status::todo à chaque passage — le quota de minutes runner n'est pas
   illimité. GitHub concentre de plus la congestion des schedules à l'heure
   pleine : cron ajusté à `17 */2 * * *` (2 h, minute décalée) ;
   workflow_dispatch reste le chemin d'un lancement immédiat.
2. GA-05 — un run cron qui échoue n'est visible nulle part (l'onglet Actions
   n'est pas une supervision) : une dernière étape `if: always()` envoie au
   chat Telegram le résultat (succès, échec, annulé), la cible, le mode, la
   durée et l'URL du run — JAMAIS bloquante (continue-on-error), silencieuse
   sans TELEGRAM_BOT_TOKEN ou TELEGRAM_CHAT_ID.
3. Correctif — TELEGRAM_CHAT_ID n'était PAS passé au .env généré : les
   notifications internes du pipeline (telegram_client : « TELEGRAM_CHAT_ID
   absent — notification ignorée ») étaient silencieusement perdues sur
   GitHub même avec le jeton de bot bien posé.

Validations sans nouvelle dépendance (pas de PyYAML dans l'image de test :
contrôles par motifs précis — le parseur complet reste la référence, il est
exécuté hors image par le mainteneur et par GitHub lui-même).
"""
from __future__ import annotations

import re
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
WORKFLOW_PIPELINE = RACINE / ".github" / "workflows" / "pipeline.yml"
HARDENING = RACINE / "opencode_pipeline" / "hardening.py"

# Les trois secrets du lot 88 — inchangés : le chat id Telegram n'en est PAS
# un (classification du pipeline : hardening.SECRET_ENV_VARS l'exclut).
SECRETS_AUTORISES = {"GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "OPENCODE_AUTH_JSON", "SLACK_WEBHOOK_URL", "RESEND_API_KEY"}

CRON_ATTENDU = r'cron:\s*"0 20 \* \* \*"'


def _lire(chemin: Path) -> str:
    assert chemin.is_file(), f"{chemin.name} absent de la racine"
    texte = chemin.read_text("utf-8")
    assert texte.strip(), f"{chemin.name} vide"
    return texte


def _bloc_notification(texte: str) -> str:
    """Retourne le segment du workflow depuis l'étape de notification (fin)."""
    position = texte.find("Notification Telegram de fin de run")
    assert position != -1, "étape 'Notification Telegram de fin de run' absente"
    return texte[position:]


# --------------------------------------------------------------------- GA-04


def test_cron_supprime_les_anciennes_cadences_restent_absentes() -> None:
    """Plus aucun cron dans pipeline.yml : les cadences des lots 88 (*/30), 89 (17 */2), 90 (horaire) et le
    `0 20 * * *` du lot 120 ont disparu — le rythme vient de n8n (`workflow_dispatch`)."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert not re.search(r'^\s*- cron:', texte, re.MULTILINE), "pipeline.yml ne doit plus porter de cron"
    assert not re.search(r'cron:\s*"0 \* \* \* \*"', texte), "l'ancien cron horaire doit disparaître"
    assert not re.search(r'cron:\s*"17 \*/2', texte), "l'ancienne cadence 2 h (lot 89) doit disparaître"
    assert not re.search(r'cron:\s*"\*/30', texte), "l'ancienne cadence 30 min doit disparaître"


def test_workflow_dispatch_conserve_pour_lancement_immediat() -> None:
    """La cadence baissée ne supprime pas le chemin immédiat (dispatch)."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert "workflow_dispatch:" in texte
    assert re.search(r"dry_run:\s*\n.*?default:\s*true", texte, re.S), (
        "dry_run doit rester coché par défaut (dispatch sans effet distant)"
    )


def test_rationale_du_cron_ecrite_dans_le_workflow() -> None:
    """Le pourquoi du 2 h (quota, image, congestion) vit dans le fichier."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert "quota" in texte and "best effort" in texte, (
        "le commentaire d'en-tête doit justifier la nouvelle cadence"
    )


# --------------------------------------------------------------------- GA-05


def test_notification_fin_de_run_presente_et_toujours_executee() -> None:
    """L'étape existe, en dernière position, avec always() (échec inclus) —
    conditionnée depuis le lot 90 à un run non sauté par la sonde."""
    texte = _lire(WORKFLOW_PIPELINE)
    bloc = _bloc_notification(texte)
    assert "always()" in bloc, (
        "la notification doit porter always() (run réussi OU échoué)"
    )
    assert "steps.sonde.outputs.todo != 'false'" in bloc, (
        "la notification doit rester silencieuse sur un run sauté (spam)"
    )
    # Dernière étape : après l'upload d'artifact.
    assert texte.find("upload-artifact@v4") < texte.find(
        "Notification Telegram de fin de run"
    ), "la notification doit venir APRÈS l'archivage des logs"


def test_notification_jamais_bloquante() -> None:
    """Une panne Telegram ne doit jamais transformer un pipeline vert en rouge."""
    texte = _lire(WORKFLOW_PIPELINE)
    bloc = _bloc_notification(texte)
    assert re.search(r"continue-on-error:\s*true", bloc), (
        "continue-on-error: true attendu sur l'étape de notification"
    )
    segment_script = bloc.split("run:", 1)[1]
    assert "exit 1" not in segment_script, (
        "l'étape de notification ne doit jamais appeler exit 1"
    )


def test_notification_silencieuse_sans_token_ou_chat() -> None:
    """Sans secret ni variable : echo explicatif et sortie 0, pas d'appel."""
    bloc = _bloc_notification(_lire(WORKFLOW_PIPELINE))
    segment_script = bloc.split("run:", 1)[1]
    assert '-z "$TELEGRAM_BOT_TOKEN"' in segment_script
    assert '-z "$TELEGRAM_CHAT_ID"' in segment_script
    assert "exit 0" in segment_script


def test_notification_contient_resultat_cible_duree_et_url() -> None:
    """Le message porte le minimum d'une supervision : quoi, où, combien de temps."""
    bloc = _bloc_notification(_lire(WORKFLOW_PIPELINE))
    segment_script = bloc.split("run:", 1)[1]
    assert "Résultat :" in segment_script, "conclusion du run attendue"
    assert "Déclencheur :" in segment_script, "schedule ou dispatch attendu"
    assert "Cible :" in segment_script, "issue ciblée ou toutes attendue"
    assert "Durée :" in segment_script, "durée du run attendue"
    assert "https://github.com/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID" in segment_script, (
        "URL du run construite depuis les variables standard du runner"
    )
    assert "$RUNNER_TEMP/run-start" in segment_script, (
        "la durée part de l'horodatage pris en début de run"
    )


def test_horodatage_premiere_etape_dans_runner_temp() -> None:
    """La prise de temps ouvre le travail mesuré du job, dans RUNNER_TEMP
    (jamais en artifact). Lot 101 : le gardien ALLOWED_AUTHORS précède
    l'horodatage (échec avant TOUT travail, ~0 s — la mesure reste la
    première chose faite une fois l'entrée validée)."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert re.search(
        r"steps:\s*\n\s*- name: Exige ALLOWED_AUTHORS.*?- name: Horodatage du début du run",
        texte, re.S,
    ), "l'horodatage doit suivre le gardien lot 101 (2e étape du job)"
    assert 'date +%s > "$RUNNER_TEMP/run-start"' in texte
    bloc_artifact = re.search(r"upload-artifact@v4.*?if-no-files-found", texte, re.S)
    assert bloc_artifact and "run-start" not in bloc_artifact.group(0), (
        "l'horodatage ne doit jamais partir en artifact"
    )


def test_jeton_telegram_jamais_en_dur_et_reponse_non_affichee() -> None:
    """Le jeton ne vit que dans l'URL curl (env) ; la réponse API n'est pas imprimée."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert not re.search(r"\d{6,}:[A-Za-z0-9_-]{30,}", texte), (
        "un littéral de jeton de bot serait commité"
    )
    assert "glpat-" not in texte, "un token GitLab littéral serait commité"
    assert '"https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage"' in texte
    bloc = _bloc_notification(texte)
    segment_script = bloc.split("run:", 1)[1]
    assert "-o /dev/null" in segment_script, (
        "la réponse de l'API (écho du message envoyé) ne doit pas être affichée"
    )
    assert "--max-time" in segment_script and "--connect-timeout" in segment_script, (
        "curl durci : timeouts réseau attendus"
    )


# ---------------------------------------------------------------- Correctif


def test_chat_id_est_une_variable_pas_un_secret() -> None:
    """TELEGRAM_CHAT_ID vient de vars.* — cohérent avec la classification pipeline."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert "vars.TELEGRAM_CHAT_ID" in texte, (
        "le chat id doit être une VARIABLE de dépôt (pas un secret)"
    )
    assert "secrets.TELEGRAM_CHAT_ID" not in texte, (
        "le chat id posé en secret resterait invisible : contract documenté"
    )
    durcissement = _lire(HARDENING)
    ligne = re.search(r"SECRET_ENV_VARS = \(([^)]*)\)", durcissement)
    assert ligne, "SECRET_ENV_VARS introuvable dans hardening.py"
    assert "TELEGRAM_CHAT_ID" not in ligne.group(1), (
        "le workflow doit suivre la classification du pipeline : le chat id "
        "n'est pas un secret"
    )


def test_secrets_autorises_inchanges_depuis_le_lot_88() -> None:
    """Aucun nouveau secret : le chat id n'a pas fait grossir la liste."""
    texte = _lire(WORKFLOW_PIPELINE)
    references = set(re.findall(r"secrets\.([A-Z_0-9]+)", texte))
    assert references == SECRETS_AUTORISES, (
        f"secrets référencés inattendus : {references ^ SECRETS_AUTORISES}"
    )


def test_env_genere_passe_le_chat_id_au_pipeline() -> None:
    """Correctif : le .env généré contient TELEGRAM_CHAT_ID (sinon notifications
    internes du pipeline silencieusement ignorées par telegram_client)."""
    texte = _lire(WORKFLOW_PIPELINE)
    # Lot 101 : l'écriture passe par ecrire() (une valeur vide n'écrit plus
    # de ligne — le chat id absent reste silencieux, comme avant).
    assert 'ecrire TELEGRAM_CHAT_ID "$TELEGRAM_CHAT_ID"' in texte, (
        "le .env généré doit porter TELEGRAM_CHAT_ID"
    )


def test_les_secrets_du_job_ne_sont_pas_interpoles_dans_les_scripts() -> None:
    """Convention lot 88 : les valeurs transitent par env: du step, jamais par
    interpolation directe dans le shell (aucun ${{ secrets.* }} dans un run:)."""
    texte = _lire(WORKFLOW_PIPELINE)
    for bloc_run in re.findall(r"run: \|(.*?)(?=\n\s+- name:|\Z)", texte, re.S):
        assert "${{ secrets." not in bloc_run, (
            "un secret interpolé directement dans un script finirait dans les logs"
        )


# ---------------------------------------------------------------- Cohérence


def test_concurrency_et_permissions_intactes() -> None:
    """Le lot 89 ne doit pas affaiblir les garde-fous posés au lot 88."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert re.search(r"cancel-in-progress:\s*false", texte)
    assert re.search(r"permissions:\s*\n\s*contents:\s*read", texte, re.MULTILINE)
    assert "status::todo" in texte

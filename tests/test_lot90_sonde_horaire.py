"""Lot 90 — cron chaque début d'heure et sonde GitLab (économie de quota).

Le lot 89 a réglé le cron sur « toutes les 2 heures à minute 17 ». L'opérateur
veut un déclenchement CHAQUE DÉBUT D'HEURE (13 h, 14 h, 15 h… — Dakar = UTC+0,
pas de décalage). Deux conséquences, traitées ensemble :
1. GA-06 — cron horaire `0 * * * *` : sans garde-fou, 720 runs/mois à ~15 min
   (construction froide de l'image ~2,5 Go à chaque fois — le runner Actions
   ne garde aucun cache de couches) fondraient le quota Free d'un dépôt privé
   (2 000 min/mois) en une semaine, même sans AUCUNE issue à faire.
2. SONDE — une étape `id: sonde` ouvre le job (schedule seulement, quelques
   secondes) : même requête que `list_todo_issues` (issues ouvertes + label
   status::todo, filtre ALLOWED_AUTHORS appliqué comme en aval). Pas d'issue
   à faire → sortie propre et les étapes lourdes sont sautées (~1 min
   facturée au lieu de ~15) ; erreur d'API → run sauté aussi (l'heure
   suivante retentera — le pipeline est un poller, rien ne se perd). La
   sonde est une OPTIMISATION DE COÛT, pas un filtre de sécurité : le
   pipeline reste l'autorité (auteurs, provenance du label, verrou
   DATA_DIR). Sur workflow_dispatch la sonde ne tourne pas — un lancement
   manuel va toujours au bout (conditions en `!= 'false'`, jamais
   `== 'true'`). La notification Telegram reste silencieuse sur un run
   sauté (pas de message « succès » chaque heure — spam).

Validations sans nouvelle dépendance (pas de PyYAML dans l'image de test :
contrôles par motifs précis — le parseur complet reste la référence).
"""
from __future__ import annotations

import re
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
WORKFLOW_PIPELINE = RACINE / ".github" / "workflows" / "pipeline.yml"

CRON_HORAIRE = r'cron:\s*"0 20 \* \* \*"'


def _lire(chemin: Path) -> str:
    assert chemin.is_file(), f"{chemin.name} absent de la racine"
    texte = chemin.read_text("utf-8")
    assert texte.strip(), f"{chemin.name} vide"
    return texte


def _bloc_sonde(texte: str) -> str:
    """Segment du workflow depuis l'étape sonde jusqu'à l'étape checkout."""
    debut = texte.find("Sonde GitLab")
    fin = texte.find("Checkout du dépôt du pipeline")
    assert debut != -1, "étape 'Sonde GitLab' absente"
    assert fin != -1 and fin > debut, "étape checkout introuvable après la sonde"
    return texte[debut:fin]


# ------------------------------------------------------------------ GA-06


def test_cron_une_fois_par_jour_a_20h() -> None:
    """Le cron `0 20 * * *` (lot 120) est supprimé de pipeline.yml : plus aucun cron, ni l'horaire ni les anciens."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert not re.search(r'^\s*- cron:', texte, re.MULTILINE), "pipeline.yml ne doit plus porter de cron"
    assert not re.search(r'cron:\s*"0 \* \* \* \*"', texte), "l'ancien cron horaire doit disparaître"
    assert not re.search(r'cron:\s*"17 \*/2', texte), "l'ancienne cadence 2 h doit disparaître"
    assert not re.search(r'cron:\s*"\*/30', texte), "l'ancienne cadence 30 min doit rester absente"


def test_dispatch_conserve_et_dry_run_par_defaut() -> None:
    """Le cron horaire ne supprime pas le lancement manuel ni le dry run."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert "workflow_dispatch:" in texte
    assert re.search(r"dry_run:\s*\n.*?default:\s*true", texte, re.S)


# ------------------------------------------------------------------ SONDE


def test_sonde_en_deuxieme_position_sur_schedule_seulement() -> None:
    """La sonde ouvre le job (après l'horodatage) et ne tourne qu'en schedule."""
    texte = _lire(WORKFLOW_PIPELINE)
    # Lot 101 : le gardien ALLOWED_AUTHORS ouvre le job (~0 s) — la sonde
    # reste AVANT tout travail coûteux (checkout, build, image).
    assert re.search(
        r"steps:\s*\n\s*- name: Exige ALLOWED_AUTHORS.*?- name: Horodatage.*?- name: Sonde GitLab.*?id: sonde",
        texte, re.S,
    ), "la sonde doit suivre horodatage (3e étape, après le gardien lot 101)"
    bloc = _bloc_sonde(texte)
    assert "github.event_name == 'schedule'" in bloc, (
        "la sonde ne doit tourner QUE sur schedule (un dispatch va au bout)"
    )


def test_sonde_meme_requete_que_list_todo_issues() -> None:
    """Miroir exact de la requête du pipeline (gitlab_client.list_todo_issues)."""
    bloc = _bloc_sonde(_lire(WORKFLOW_PIPELINE))
    assert "/api/v4/projects/" in bloc, "endpoint projets attendu"
    assert "state=opened&labels=status::todo&per_page=100" in bloc, (
        "paramètres identiques à list_todo_issues (ouvertes + label + pagination)"
    )
    assert '-H "PRIVATE-TOKEN: $GITLAB_TOKEN"' in bloc, (
        "authentification par en-tête (jamais le token dans l'URL)"
    )
    assert "sed 's|/|%2F|g'" in bloc, (
        "chemin namespace/projet URL-encodé comme le quote(safe='') du client"
    )


def test_sonde_filtre_auteurs_comme_le_pipeline() -> None:
    """ALLOWED_AUTHORS appliqué à la sonde : pas de run payé pour une issue
    que le pipeline refuserait de toute façon.

    Lot 109 (passe d'audit) : le filtre de la sonde doit appliquer la
    sémantique EXACTE de l'autorité aval (issue_trust.parse_allowlist +
    is_allowed_user) — minuscules, préfixe @, entrées id:<n>. La PARITÉ est
    exécutée pour de vrai par tests/test_lot109_sonde_filtre_auteurs.py ;
    ici on verrouille la structure du filtre miroir (l'ancienne ligne
    exacte, plus restrictive en casse/@/id:, est interdite)."""
    bloc = _bloc_sonde(_lire(WORKFLOW_PIPELINE))
    assert "ALLOWED_AUTHORS=\"$ALLOWED_AUTHORS\"" in bloc
    assert 'entrees = [e.strip().lower() for e in os.environ.get("ALLOWED_AUTHORS", "")' in bloc
    assert 'entree[len("id:"):]' in bloc
    assert 'lstrip("@")' in bloc
    assert '(i.get("author") or {}).get("username") in auteurs' not in bloc


def test_sonde_echec_api_saute_le_run_sans_le_payer() -> None:
    """Erreur d'API → todo=false (run sauté, l'heure suivante retentera)."""
    bloc = _bloc_sonde(_lire(WORKFLOW_PIPELINE))
    segment = bloc.split("run:", 1)[1]
    assert "|| true)" in segment, "le curl ne doit jamais faire échouer la sonde"
    # Réponse illisible et réponse inattendue → print("false") explicites ;
    # liste vide → ternaire final ; token/projet absents → todo="false" shell.
    assert segment.count('print("false")') == 2
    assert 'print("true" if issues else "false")' in segment
    assert 'todo="false"' in segment
    assert "PYSONDE" in segment, "filtre python isolé par heredoc quoté"


def test_sonde_ecrit_sa_decision_dans_les_sorties_de_step() -> None:
    bloc = _bloc_sonde(_lire(WORKFLOW_PIPELINE))
    assert 'echo "todo=$todo" >> "$GITHUB_OUTPUT"' in bloc


def test_sonde_documentee_optimisation_pas_filtre_securite() -> None:
    """Le contrat (coût, pas sécurité ; le pipeline reste l'autorité) vit dans
    le fichier — un lecteur ne doit pas pouvoir la prendre pour un filtre."""
    bloc = _bloc_sonde(_lire(WORKFLOW_PIPELINE))
    assert "OPTIMISATION DE COÛT, pas un filtre de sécurité" in bloc
    assert "verrou DATA_DIR" in bloc


# ------------------------------------------------- Étapes conditionnées


def test_etapes_lourdes_sautees_sans_issue_a_faire() -> None:
    """Checkout, préparation chemins opencode, clone, build, preuve cgroup,
    egress, check-config, run : conditionnés à la sonde. (Lot 110 : l'étape
    « Clone les repos » rejoint les étapes conditionnées — 8 → 9 ; lot 112 :
    l'étape « Preuve de l'attach cgroup réel » les rejoint à son tour — 9 → 10,
    adaptation tracée à LOTS.md ligne 112 ; lot 116 : l'étape « Prépare les
    chemins OpenCode » (fusion du correctif opérateur, EACCES workspace) les
    rejoint — 10 → 11.)"""
    texte = _lire(WORKFLOW_PIPELINE)
    exactes = re.findall(
        r"if:\s*\$\{\{ steps\.sonde\.outputs\.todo != 'false' \}\}", texte
    )
    assert len(exactes) == 11, (
        f"11 étapes lourdes conditionnées attendues (trouvé {len(exactes)})"
    )
    # L'étape auth combine la sonde avec la présence du secret.
    assert "steps.sonde.outputs.todo != 'false' && env.OPENCODE_AUTH_JSON != ''" in texte
    for ancre in (
        "- name: Checkout du dépôt du pipeline",
        "- name: Prépare les chemins OpenCode",
        "- name: Clone les repos dans data/",
        "- name: Construit l'image durcie",
        "- name: Preuve de l'attach cgroup réel",
        "- name: Lance le pipeline",
    ):
        position = texte.find(ancre)
        assert position != -1, f"{ancre} introuvable"
        # Le segment court jusqu'à la PROCHAINE étape (l'étape clone porte un
        # long commentaire lot 110 avant son if — une fenêtre figée à N octets
        # casserait pour de mauvaises raisons).
        fin = texte.find("\n      - name:", position)
        segment = texte[position:fin if fin != -1 else position + 400]
        assert "steps.sonde.outputs.todo != 'false'" in segment, (
            f"{ancre} doit être sauté quand la sonde ne trouve rien"
        )


def test_dispatch_jamais_bloque_par_la_sonde() -> None:
    """Conditions en `!= 'false'` (sortie vide d'un dispatch =_truthy) — JAMAIS
    `== 'true'`, qui tuerait tout lancement manuel."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert "steps.sonde.outputs.todo == 'true'" not in texte


def test_artifact_et_notification_sur_run_reel_meme_en_echec() -> None:
    """always() + sonde : archivées et notifiées dès qu'il y a eu du travail,
    y compris en échec ; silencieuses sur un run sauté (pas de spam horaire)."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert re.search(
        r"if:\s*\$\{\{ always\(\) && steps\.sonde\.outputs\.todo != 'false' \}\}",
        texte,
    ), "artifact et notification doivent porter always() && sonde"
    # Trois suites conditionnées : artifact, Telegram et Slack/e-mail.
    assert texte.count("always() && steps.sonde.outputs.todo != 'false'") == 3
    for etape in (
        "Archive les logs et l'historique du run (artifact)",
        "Notification Telegram de fin de run",
        "Notification Slack et e-mail de fin de run",
    ):
        debut = texte.index("- name: " + etape)
        fin = texte.find("\n      - name:", debut + 1)
        bloc = texte[debut:fin if fin != -1 else None]
        assert "always() && steps.sonde.outputs.todo != 'false'" in bloc
    assert "spam" in texte, "le silence sur run sauté doit être documenté (spam)"


def test_aucun_nouveau_secret_pour_la_sonde() -> None:
    """La sonde réutilise GITLAB_TOKEN ; les nouveaux secrets de notification
    ne doivent pas être interpolés directement dans le script de sonde."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert set(re.findall(r"secrets\.([A-Z_0-9]+)", texte)) == {
        "GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "OPENCODE_AUTH_JSON",
        "SLACK_WEBHOOK_URL", "RESEND_API_KEY",
    }
    bloc = _bloc_sonde(texte)
    assert "${{ secrets." not in bloc and "glpat-" not in bloc


# ---------------------------------------------------------------- Cohérence


def test_garde_fous_des_lots_88_et_89_intacts() -> None:
    """Le cron horaire n'affaiblit rien : concurrency, permissions, .env."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert re.search(r"cancel-in-progress:\s*false", texte)
    assert re.search(r"permissions:\s*\n\s*contents:\s*read", texte, re.MULTILINE)
    assert re.search(r"umask\s+077", texte) and re.search(r"chmod\s+600\s+\.env", texte)
    # Lot 101 : écriture par ecrire() (valeurs vides ignorées) — même contrat.
    assert 'ecrire TELEGRAM_CHAT_ID "$TELEGRAM_CHAT_ID"' in texte


def test_quota_documente_dans_le_workflow() -> None:
    """Le pourquoi du quota (2 000 min/mois Free) vit dans l'en-tête."""
    texte = _lire(WORKFLOW_PIPELINE)
    assert "2 000 min/mois" in texte
    assert "~1 min facturée au lieu de ~15" in texte

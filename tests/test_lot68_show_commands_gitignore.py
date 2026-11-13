"""Lot 68 : fermeture des deux NOTEs résiduelles documentées (demande opérateur).

- NOTE audit lot 67 (chaîne documentaire) : `SHOW_COMMANDS` était le dernier
  lecteur booléen indulgent DOCUMENTÉ (README §Lot 50 « Restent volontairement
  indulgents ... (SHOW_COMMANDS) ») : une valeur malformée était ignorée en
  silence (faux « éteint ») au lieu de refuser le démarrage, et l'exception
  README n'était pas portée par le bloc dialecte absolu du `.env.example` ;
- NOTE audit lot 64 (logique barrière) : un `.gitignore` touché par le diff
  publié ne produisait AUCUN signal (« publié sans signal ») alors que le
  scan de secrets porte sur le CONTENU indexé, pas sur les règles d'ignore.

Correctifs verrouillés ici (falsifiables) :
1. `hardening.py` lit SHOW_COMMANDS via `env_flags.env_bool` (source scannée,
   plus aucun `os.environ.get("SHOW_COMMANDS")` en lecteur) et le tuple
   `__post_init__` de `config.py` valide `("SHOW_COMMANDS", False)` ;
2. comportement réel : 1/true/yes/on (casse et espaces d'extrémité) -> True ;
   0/false/no/off/absent/vide -> False ; une valeur malformée REFUSE
   (ValueError) par `commandes_affichees()` ET par `Config()`, message citant
   la variable et le dialecte, JAMAIS la valeur fautive ;
3. décisions .gitignore inchangées : catégorie code, publié dans tous les
   modes (le périmètre de la barrière reste « ce qui valide »), exceptions
   et empreinte intacts ;
4. le rapport porte un champ « signaux » TOUJOURS présent (vide si rien à
   signaler), une entrée par .gitignore touché (racine ET imbriqué), et le
   signal est journalisé en INFO par `evaluate_publication` (dépôt réel) ;
5. README : la phrase « Restent volontairement indulgents » est remplacée
   par la vérité du code (plus AUCUN réglage indulgent, SHOW_COMMANDS strict
   au lot 68, PIPELINE_GIT_HOOKS validé par __post_init__ depuis le lot 50)
   et la puce « Rapport structuré » documente le signal ;
6. `.env.example` : bloc dialecte absolu et exemple commenté SHOW_COMMANDS
   intacts (le bloc absolu devient exact par ce lot, sans retouche) ;
7. défauts code et dialecte env_flags inchangés (TRUE/FALSE_VALUES,
   PUBLISH_TEST_CHANGE_MODE=additions, LOCK_STALE_MINUTES=120, opt-ins
   lot 67 toujours validés) ;
8. LOTS.md ligne 68 fidèle, lignes 65/66/67 non dégradées.
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from opencode_pipeline import env_flags, publish_gate
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.hardening import commandes_affichees
from opencode_pipeline.publish_gate import (
    CAT_CODE,
    DiffEntry,
    PolicyDecision,
    _build_report,
    _default_action,
    classify_path,
    evaluate_policy,
)

RACINE = Path(__file__).resolve().parent.parent
ENV_EX = (RACINE / ".env.example").read_text(encoding="utf-8")
LOTS = (RACINE / "LOTS.md").read_text(encoding="utf-8")
README = (RACINE / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
CFG = (RACINE / "opencode_pipeline" / "config.py").read_text(encoding="utf-8")
HARD = (RACINE / "opencode_pipeline" / "hardening.py").read_text(encoding="utf-8")

TROIS_LOT67 = ("MODEL_PROBE_ENABLED", "CHROMIUM_PROBE_ENABLED", "ECC_INTEGRITY_CHECK")


@pytest.fixture
def cfg(tmp_path):
    data = tmp_path / "data"
    (data / "todo-frontend").mkdir(parents=True)
    return Config(repos=[RepoConfig("todo-frontend", "angular")], data_dir=data,
                  state_dir=tmp_path / "state", gitlab_token="t", telegram_bot_token="t",
                  telegram_chat_id="1", secret_scan_enabled=True)


# ------------------------------------------------- 1. SHOW_COMMANDS : lecteur strict
def test_lecteur_strict_en_source() -> None:
    """hardening.py passe au parseur strict (source scannée) et config.py
    valide la variable dans le tuple __post_init__ ; l'en-tête env_flags
    liste hardening parmi les lecteurs runtime."""
    assert 'env_flags.env_bool("SHOW_COMMANDS", False)' in HARD
    assert 'os.environ.get("SHOW_COMMANDS"' not in HARD, (
        "hardening.py relit encore SHOW_COMMANDS à la main (lecteur indulgent)")
    assert '("SHOW_COMMANDS", False),' in CFG, "SHOW_COMMANDS absent de __post_init__"
    entete = (RACINE / "opencode_pipeline" / "env_flags.py").read_text(encoding="utf-8")
    assert "opencode_runner, hardening)" in entete, (
        "l'en-tête env_flags ne liste pas hardening parmi les lecteurs runtime")
    # Non-dégradation lot 67 : les trois opt-ins restent validés.
    for var in TROIS_LOT67:
        assert f'("{var}", False),' in CFG, f"{var} absent de __post_init__ (lot 67)"


def test_valeurs_canoniques_commandes_affichees(monkeypatch) -> None:
    """Contrat lot 30 inchangé pour les valeurs canoniques : 1/true/yes/on
    (casse et espaces d'extrémité ignorés) activent, 0/false/no/off, une
    valeur vide ou absente désactivent."""
    for valeur in ("1", "true", "True", "YES", "on", "ON", " true "):
        monkeypatch.setenv("SHOW_COMMANDS", valeur)
        assert commandes_affichees() is True, valeur
    for valeur in ("", "0", "false", "FALSE", "off", "  "):
        monkeypatch.setenv("SHOW_COMMANDS", valeur)
        assert commandes_affichees() is False, valeur
    monkeypatch.delenv("SHOW_COMMANDS", raising=False)
    assert commandes_affichees() is False


def test_valeur_malformee_refusee_par_lecteur(monkeypatch) -> None:
    """Une valeur malformée lève ValueError au lieu d'être ignorée en silence ;
    le message cite la variable et le dialecte, JAMAIS la valeur fautive
    (elle peut être un secret mal classé)."""
    monkeypatch.setenv("SHOW_COMMANDS", "peut-être")
    with pytest.raises(ValueError) as excinfo:
        commandes_affichees()
    message = str(excinfo.value)
    assert "SHOW_COMMANDS" in message
    assert "1/true/yes/on" in message
    assert "peut-être" not in message


def test_valeur_malformee_refusee_par_config(monkeypatch, tmp_path) -> None:
    """Second rempart : Config() refuse le démarrage sur la même valeur
    (tuple __post_init__), message identique en discipline."""
    data = tmp_path / "data"
    (data / "todo-frontend").mkdir(parents=True)
    monkeypatch.setenv("SHOW_COMMANDS", "oui")
    with pytest.raises(ValueError) as excinfo:
        Config(repos=[RepoConfig("todo-frontend", "angular")], data_dir=data,
               state_dir=tmp_path / "state", gitlab_token="t",
               telegram_bot_token="t", telegram_chat_id="1", secret_scan_enabled=True)
    message = str(excinfo.value)
    assert "SHOW_COMMANDS" in message
    assert "peut-être" not in message and "oui" not in message


# ------------------------------------------------- 2. .gitignore : décisions intactes
def test_classification_gitignore_code() -> None:
    """Un .gitignore (racine ou imbriqué) reste classé « code », racine et
    sous-dossier, ajout comme modification."""
    for chemin, statut in ((".gitignore", "A"), (".gitignore", "M"),
                           ("src/.gitignore", "A"), ("docs/.gitignore", "M")):
        categorie, detail = classify_path(chemin, statut)
        assert categorie == CAT_CODE, (chemin, statut, categorie, detail)
        assert detail == ""


def test_decisions_gitignore_inchangees() -> None:
    """Les décisions ne changent PAS avec le lot : un .gitignore (catégorie
    code, action par défaut « publie ») reste publié dans TOUS les modes — le
    rabais « mode allow » ne concerne que les entrées bloquées par défaut —
    seul le signal est nouveau."""
    entrees = [DiffEntry(status="A", path=".gitignore", category=CAT_CODE),
               DiffEntry(status="M", path="src/app.py", category=CAT_CODE)]
    for mode in ("block", "additions", "allow"):
        d = evaluate_policy(entrees, mode=mode, allowed_paths=[])
        assert not d.blocked, mode
        assert d.exceptions_used == (), mode
        verdicts = {f.path: f for f in d.files}
        assert verdicts[".gitignore"].action == "publie", mode
        assert verdicts[".gitignore"].category == CAT_CODE, mode
        assert verdicts[".gitignore"].exception == "", mode
    # En mode allow, un fichier bloqué par défaut est bien lui-même « signale » :
    d = evaluate_policy([DiffEntry(status="M", path="src/app.spec.ts",
                                   category="test", detail="")],
                        mode="allow", allowed_paths=[])
    assert not d.blocked and d.exceptions_used == ("src/app.spec.ts → mode allow",)
    # Le garde « toucher un test existant » reste entier en block :
    d = evaluate_policy([DiffEntry(status="M", path="tests/vieux.py", category="test")],
                        mode="block", allowed_paths=[])
    assert d.blocked and d.files[0].action == "bloque"
    assert _default_action(CAT_CODE, "M", "") == "publie"


# ------------------------------------------------- 3. .gitignore : signaux du rapport
def _decision(*chemins: tuple[str, str]) -> PolicyDecision:
    entrees = [DiffEntry(status=s, path=p, category=CAT_CODE) for p, s in chemins]
    return evaluate_policy(entrees, mode="additions", allowed_paths=[])


def test_signaux_racine_et_imbrique() -> None:
    """Le rapport porte une entrée par .gitignore touché (racine ET imbriqué),
    chaque signal cite le statut et la portée réelle du scan."""
    d = _decision((".gitignore", "A"), ("src/app.py", "M"), ("docs/.gitignore", "M"))
    rapport = _build_report("demo", "branche", d, "base", "arbre", controles={})
    signaux = rapport["signaux"]
    assert len(signaux) == 2, signaux
    assert all(".gitignore" in s for s in signaux)
    assert all("contenu indexé" in s and "sans effet sur la décision" in s for s in signaux)
    assert any("(A)" in s for s in signaux) and any("(M)" in s for s in signaux)
    # Un diff sans .gitignore ne produit AUCUN signal :
    d2 = _decision(("src/app.py", "M"), ("tests/nouveau.py", "A"))
    rapport2 = _build_report("demo", "branche", d2, "base", "arbre", controles={})
    assert rapport2["signaux"] == []


def test_cle_signaux_toujours_presente() -> None:
    """La clé « signaux » existe dans TOUT rapport (schéma stable), même sans
    décision évaluée (branche dépôt non git, décision par défaut)."""
    rapport = _build_report("demo", "branche", PolicyDecision(), None, None,
                            controles={}, note="dépôt non git, garde-fou inactif")
    assert rapport["signaux"] == []
    rapport2 = _build_report("demo", "branche", PolicyDecision(), None, None, controles={})
    assert "signaux" in rapport2 and rapport2["signaux"] == []


def test_signal_journaise_evaluate_publication(cfg, caplog, tmp_path) -> None:
    """Bout en bout sur un dépôt réel : evaluate_publication journalise le
    signal en INFO et le rapport écrit porte la même entrée."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("print('ok')\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "i"], cwd=repo, check=True, capture_output=True)
    base = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()
    (repo / ".gitignore").write_text("node_modules/\n")
    with caplog.at_level(logging.INFO, logger="opencode_pipeline.publish_gate"):
        verdict = publish_gate.evaluate_publication(
            cfg, repo, "repo-demo", "work", base, policy_active=True, tests_ok=True)
    assert not verdict.blocked, verdict.reasons
    signaux = verdict.report["signaux"]
    assert len(signaux) == 1 and ".gitignore" in signaux[0], signaux
    jour = [r.getMessage() for r in caplog.records if ".gitignore" in r.getMessage()]
    assert jour and "contenu indexé" in jour[0], jour


# ------------------------------------------------- 4. Documents : vérité du code
def test_readme_lot50_plus_aucun_indulgent() -> None:
    """La phrase qui autorisait l'exception (« Restent volontairement
    indulgents ... ») est remplacée par la vérité du code : SHOW_COMMANDS
    strict au lot 68, PIPELINE_GIT_HOOKS validé par __post_init__ depuis le
    lot 50 (la note « pour mémoire » de l'audit 67 est fermée par la même
    retouche)."""
    assert "Restent volontairement indulgents" not in README, (
        "l'exception SHOW_COMMANDS est encore documentée dans le README")
    assert "Plus aucun réglage ne reste volontairement indulgent" in README
    assert "`SHOW_COMMANDS`" in README and "lot 68" in README
    assert "`PIPELINE_GIT_HOOKS` est validé par la liste `__post_init__` depuis le lot 50" in README
    # La description HISTORIQUE du §Lot 50 (avant lot 50) reste exacte :
    assert "`on` vrai pour `SHOW_COMMANDS` mais faux pour" in README
    # Le contrat lot 30 du README reste exact :
    assert "SHOW_COMMANDS=true    # ou 1/yes/on ; absent ou false = comportement antérieur" in README


def test_readme_barriere_documente_le_signal() -> None:
    """La puce « Rapport structuré » du README (§ Barrière de publication)
    documente le signal .gitignore avec la portée exacte du scan."""
    assert "les signaux informatifs et horodatage" in README
    assert "Lot 68 : un `.gitignore` touché par le diff produit" in README
    assert "les règles d'ignore ne sont pas évaluées par le scan" in README
    assert "ne masquent rien de déjà indexé" in README
    assert "sans effet sur la décision" in README


def test_env_example_bloc_dialecte_devenu_exact_sans_retouche() -> None:
    """`.env.example` est intouché par le lot : le bloc dialecte absolu
    (« TOUTES ... Toute autre valeur REFUSE le démarrage ») devient exact pour
    SHOW_COMMANDS SANS retouche, et l'exemple commenté du lot 30 reste en place."""
    assert "TOUTES les variables de réglage booléennes" in ENV_EX
    assert "REFUSE le démarrage" in ENV_EX
    assert "# SHOW_COMMANDS=true" in ENV_EX
    assert "\nSHOW_COMMANDS=" not in ENV_EX, "la ligne ne doit pas devenir active"


def test_defauts_et_dialecte_inchanges() -> None:
    """AUCUN défaut de réglage changé : PUBLISH_TEST_CHANGE_MODE reste
    additions, LOCK_STALE_MINUTES reste 120, le dialecte env_flags reste
    1/true/yes/on vs 0/false/no/off, et le défaut SHOW_COMMANDS reste False."""
    assert 'os.environ.get("PUBLISH_TEST_CHANGE_MODE", "additions")' in CFG
    assert 'os.environ.get("LOCK_STALE_MINUTES", "120")' in CFG
    assert env_flags.TRUE_VALUES == frozenset({"1", "true", "yes", "on"})
    assert env_flags.FALSE_VALUES == frozenset({"0", "false", "no", "off"})
    with mock.patch.dict("os.environ", {}, clear=True):
        assert commandes_affichees() is False  # défaut : désactivé
    # La constante du signal reste fidèle à la portée documentée :
    assert "contenu indexé" in publish_gate._GITIGNORE_SIGNAL
    assert "sans effet sur la décision" in publish_gate._GITIGNORE_SIGNAL


def test_lots_md_ligne_68_fidele() -> None:
    """La table LOTS documente le lot 68 (les deux NOTEs, le lecteur strict,
    le champ signaux, la suite falsifiable, l'ancre README « Lot 50 ») sans
    dégrader les lignes 65/66/67."""
    l68 = [ligne for ligne in LOTS.splitlines() if ligne.startswith("| 68 |")]
    assert len(l68) == 1, f"ligne 68 absente ou dupliquée : {len(l68)}"
    for token in ("SHOW_COMMANDS", "env_flags.env_bool", "__post_init__", "signaux",
                  ".gitignore", "test_lot68_show_commands_gitignore.py", "Lot 50",
                  "publié sans signal", "JAMAIS la valeur"):
        assert token in l68[0], f"token absent de la ligne 68 : {token}"
    for n_lot, token in (("65", "cloudbuild.json"), ("66", "ECC_MODEL"),
                         ("67", "MR_DRAFT_PREFIX")):
        l_n = [ligne for ligne in LOTS.splitlines() if ligne.startswith(f"| {n_lot} |")]
        assert len(l_n) == 1 and token in l_n[0], f"ligne {n_lot} dégradée (!)"

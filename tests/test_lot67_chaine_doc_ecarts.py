"""Lot 67 — chaîne documentaire : les 5 écarts de l'audit fermés.

Fermeture des 5 ÉCARTS relevés par l'audit de la chaîne documentaire
README <-> .env.example <-> --check-config sur l'état lot 66 (36 OK /
5 écarts / 4 notes). Aucun défaut CODE de réglage n'est changé : seuls les
LECTEURS des trois opt-ins lot 37 sont unifiés sur le dialecte strict lot 50
et les COMMENTAIRES du modèle livré sont réalignés sur le comportement réel.

Écarts fermés (numérotation de l'audit) :
- E1 : `ECC_INTEGRITY_CHECK=on` traité comme DÉSACTIVÉ (lecteur local
  `in ("1", "true", "yes")` sans « on » dans config_check) ;
- E2 : `MODEL_PROBE_ENABLED` / `CHROMIUM_PROBE_ENABLED` relues indulgentes
  par startup_check — « on » laissait la sonde éteinte, une valeur malformée
  passait en silence, contre l'engagement « TOUTES … 1/true/yes/on » du bloc
  dialecte du `.env.example` ;
- E3 : la liste « production » du `.env.example` présentait
  `PUBLISH_TEST_CHANGE_MODE=block` parmi les obligations dont « Un manquement
  REFUSE le démarrage (exit 4) », alors que le code n'émet qu'un AVERTISSEMENT
  pour `additions` (seul `allow` refuse) et que le README §Lot 50 dit
  « avertissement simple, JAMAIS un refus » ;
- E4 : le commentaire `LOCK_STALE_MINUTES` décrivait le verrou à âge d'avant
  le flock (lot 14) et ignorait le rôle actuel de cutoff des issues
  orphelines `in_progress`, documenté par la table README et lock.py ;
- E5 : `MR_DRAFT_PREFIX=Draft:` (ligne active non quotée) perdait son espace
  finale au chargement python-dotenv/parseur check_env alors que le défaut
  code et la table README portent « Draft: » — valeur dépendante du chargeur.

Correctifs verrouillés ici (falsifiables) :
1. les trois lecteurs passent à `env_flags.env_bool` (source scannée) et
   aucun lecteur local indulgent ne subsiste (SHOW_COMMANDS, dernière
   exception README, a rejoint le lecteur strict au lot 68) ;
2. « on » active RÉELLEMENT les trois contrôles (appels réels des checks) ;
3. une valeur malformée REFUSE la construction de `Config()` (liste
   `__post_init__`), message citant la variable et le dialecte, jamais la
   valeur fautive ;
4. le commentaire production du modèle == refus réel de
   `check_profile_enforcement` (additions : 0 refus + avertissement ;
   allow : refus) ;
5. le commentaire LOCK_STALE == lock.py (flock, ancien format, orphelines) ;
6. `MR_DRAFT_PREFIX` n'est plus une ligne ACTIVE du modèle (le défaut code
   « Draft: » s'applique identiquement quel que soit le chargeur, python-dotenv
   réel à l'appui) et le défaut code/README reste exact ;
7. les défauts CODE et le dialecte env_flags restent inchangés ;
8. LOTS.md ligne 67 fidèle, lignes 65/66 non dégradées.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from unittest import mock

import pytest

from opencode_pipeline import config_check, env_flags, startup_check
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.git_ops import CmdResult

RACINE = Path(__file__).resolve().parent.parent
ENV_EX = (RACINE / ".env.example").read_text(encoding="utf-8")
LOTS = (RACINE / "LOTS.md").read_text(encoding="utf-8")
README = (RACINE / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
CFG = (RACINE / "opencode_pipeline" / "config.py").read_text(encoding="utf-8")
LOCK_SRC = (RACINE / "opencode_pipeline" / "lock.py").read_text(encoding="utf-8")
PIPE_SRC = (RACINE / "opencode_pipeline" / "pipeline.py").read_text(encoding="utf-8")

TROIS = ("MODEL_PROBE_ENABLED", "CHROMIUM_PROBE_ENABLED", "ECC_INTEGRITY_CHECK")


@pytest.fixture
def cfg(tmp_path):
    data = tmp_path / "data"
    (data / "todo-frontend").mkdir(parents=True)
    return Config(repos=[RepoConfig("todo-frontend", "angular")], data_dir=data,
                  state_dir=tmp_path / "state", gitlab_token="t", telegram_bot_token="t",
                  telegram_chat_id="1", secret_scan_enabled=True)


# ------------------------------------------------------------ E1 + E2 : lecteurs
def test_lecteurs_env_flags_stricts_sans_regressions() -> None:
    """Les trois opt-ins lot 37 sont lus par env_flags.env_bool (parseur strict
    lot 50) et plus AUCUN lecteur local `os.environ.get(...).strip().lower()
    not in (...)` ne subsiste — SHOW_COMMANDS, dernière exception README, a
    rejoint le lecteur strict au lot 68."""
    assert 'env_flags.env_bool("ECC_INTEGRITY_CHECK", False)' in (
        RACINE / "opencode_pipeline" / "config_check.py").read_text(encoding="utf-8")
    src_sc = (RACINE / "opencode_pipeline" / "startup_check.py").read_text(encoding="utf-8")
    assert 'env_flags.env_bool("MODEL_PROBE_ENABLED", False)' in src_sc
    assert 'env_flags.env_bool("CHROMIUM_PROBE_ENABLED", False)' in src_sc
    for var in TROIS:
        for nom in ("config_check.py", "startup_check.py"):
            src = (RACINE / "opencode_pipeline" / nom).read_text(encoding="utf-8")
            assert f'os.environ.get("{var}"' not in src, f"{nom} relit encore {var} à la main"
    loose = []
    for chemin in sorted((RACINE / "opencode_pipeline").glob("*.py")):
        for m in re.finditer(r'os\.environ\.get\("([A-Z][A-Z0-9_]+)"[^)]*\)'
                             r"\.strip\(\)\.lower\(\)\s+(?:not )?in\s+\(",
                             chemin.read_text(encoding="utf-8")):
            loose.append((chemin.name, m.group(1)))
    assert loose == [], f"lecteurs indulgents inattendus : {loose}"


def test_on_active_reellement_les_trois_controles(cfg, monkeypatch) -> None:
    """E1/E2 corrigés en conditions réelles : « on » (vrai canonique documenté)
    active l'intégrité ECC, la sonde de modèle et la sonde Chromium — au lieu
    de les laisser « désactivées » comme avant le lot."""
    monkeypatch.setenv("ECC_INTEGRITY_CHECK", "on")
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", "")  # activé, mais rien à vérifier
    res = config_check.check_ecc_integrity(cfg)
    assert "désactivée" not in res.detail, res.detail
    assert "activée" in res.detail, res.detail
    monkeypatch.setenv("MODEL_PROBE_ENABLED", "on")
    vu: dict = {}
    monkeypatch.setattr(startup_check, "probe_model",
                        lambda model, timeout: vu.update(model=model, timeout=timeout)
                        or (True, "réponse OK"))
    assert startup_check.check_model_probe(cfg).ok is True
    assert vu["model"] == cfg.model_dev, "« on » doit LANCER la sonde de modèle"
    monkeypatch.setenv("CHROMIUM_PROBE_ENABLED", "on")
    monkeypatch.setattr(startup_check, "run",
                        lambda *a, **k: CmdResult(0, "CHROMIUM_OK 141.0", ""))
    results = startup_check.check_chromium_probe(cfg)
    assert results[0].ok and "CHROMIUM_OK" in results[0].detail, (
        "« on » doit LANCER la sonde Chromium sur le repo angular")


def test_dialecte_complet_sur_lecteur_ecc(cfg, monkeypatch) -> None:
    """Le lecteur d'ECC_INTEGRITY_CHECK accepte TOUT le dialecte canonique
    (1/true/yes/on, casse et espaces d'extrémité ignorés) et rien d'autre :
    faux canoniques -> désactivée ; vide/absent -> défaut (désactivée)."""
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", "")
    for brut in ("1", "true", "yes", "on", "ON", " yes ", "True"):
        monkeypatch.setenv("ECC_INTEGRITY_CHECK", brut)
        assert "désactivée" not in config_check.check_ecc_integrity(cfg).detail, brut
    for brut in ("0", "false", "no", "off", "OFF", "", "  "):
        monkeypatch.setenv("ECC_INTEGRITY_CHECK", brut)
        assert "désactivée" in config_check.check_ecc_integrity(cfg).detail, brut
    monkeypatch.delenv("ECC_INTEGRITY_CHECK", raising=False)
    assert "désactivée" in config_check.check_ecc_integrity(cfg).detail


def test_dialecte_complet_sur_sondes(cfg, monkeypatch) -> None:
    """Même contrat pour les deux sondes : tout le dialecte vrai lance la sonde
    (probe_model détournée pour le modèle), tout le dialecte faux et l'absence
    la laissent « désactivée »."""
    for brut in ("1", "true", "yes", "on", "ON", " yes "):
        monkeypatch.setenv("MODEL_PROBE_ENABLED", brut)
        monkeypatch.setattr(startup_check, "probe_model", lambda model, timeout: (True, "OK"))
        assert startup_check.check_model_probe(cfg).detail == "OK", brut
        monkeypatch.setenv("CHROMIUM_PROBE_ENABLED", brut)
        monkeypatch.setattr(startup_check, "run",
                            lambda *a, **k: CmdResult(0, "CHROMIUM_OK", ""))
        assert "CHROMIUM_OK" in startup_check.check_chromium_probe(cfg)[0].detail, brut
    for brut in ("0", "false", "no", "off", ""):
        monkeypatch.setenv("MODEL_PROBE_ENABLED", brut)
        assert "désactivée" in startup_check.check_model_probe(cfg).detail, brut
        monkeypatch.setenv("CHROMIUM_PROBE_ENABLED", brut)
        assert "désactivée" in startup_check.check_chromium_probe(cfg)[0].detail, brut
    monkeypatch.delenv("MODEL_PROBE_ENABLED", raising=False)
    monkeypatch.delenv("CHROMIUM_PROBE_ENABLED", raising=False)
    assert "désactivée" in startup_check.check_model_probe(cfg).detail
    assert "désactivée" in startup_check.check_chromium_probe(cfg)[0].detail


@pytest.mark.parametrize("var", TROIS)
def test_valeur_malformee_refusee_par_config(var: str, monkeypatch) -> None:
    """Une valeur hors dialecte refuse la construction de Config() (fail-fast
    au démarrage, exit 1 documenté) : le message cite la variable et les
    valeurs acceptées, JAMAIS la valeur fautive (secret mal classé possible)."""
    monkeypatch.setenv(var, "peut-être")
    with pytest.raises(ValueError) as exc:
        Config()
    assert var in str(exc.value)
    assert "1/true/yes/on" in str(exc.value)
    assert "peut-être" not in str(exc.value)


# ------------------------------------------------------------------- E3 : production
BASE_PROD = {
    "SECURITY_PROFILE": "production", "GITLAB_TOKEN": "t", "ALLOWED_AUTHORS": "alice",
    "ISSUE_PROVENANCE_CHECK": "true", "SECRET_SCAN_ENABLED": "true",
    "SECRET_SCAN_BLOCKING": "true", "ECC_ENABLED": "true",
    "ECC_AGENTSHIELD_ENABLED": "true", "ECC_AGENTSHIELD_BLOCKING": "true",
    "AGENT_PERMISSIONS_ENABLED": "true", "AGENT_ALLOW_GIT_WRITE": "false",
    "PIPELINE_GIT_HOOKS": "false", "PUBLISH_INTEGRITY_CHECK": "true",
    "PUBLISH_TEST_CHANGE_MODE": "block", "ALLOW_UNPROTECTED_PROC": "false",
    "EGRESS_PROXY_REQUIRED": "true", "HTTPS_PROXY": "http://egress:3128",
    "DRY_RUN": "false", "DATA_DIR": "/tmp/lot67-data",
}


def test_commentaire_production_fidele_au_refus_reel() -> None:
    """E3 : la liste « production » du modèle ne présente plus
    PUBLISH_TEST_CHANGE_MODE=block parmi les obligations refusées ; elle nomme
    le comportement RÉEL (seul `allow` refuse ; `additions` = avertissement
    simple, JAMAIS un refus ; `block` = barrière stricte conseillée), et ce
    comportement est revérifié contre check_profile_enforcement."""
    debut = ENV_EX.index("production : protections OBLIGATOIRES")
    fin = ENV_EX.index("Chaque manquement REFUSE")
    seg, queue = ENV_EX[debut:fin], ENV_EX[fin:ENV_EX.index("SECURITY_PROFILE=")]
    liste = dict(re.findall(r"([A-Z][A-Z0-9_]+)=(true|false|block|additions|allow)", seg))
    assert "PUBLISH_TEST_CHANGE_MODE" not in liste, (
        "PUBLISH_TEST_CHANGE_MODE=block encore listé parmi les obligations REFUSÉES")
    assert "`allow` REFUSE" in queue and "additions" in queue and "block" in queue
    assert "AVERTISSEMENT" in queue and "JAMAIS un refus" in queue
    # Le comportement réel (code), variable de vérité du commentaire :
    with mock.patch.dict(os.environ, {**BASE_PROD, "PUBLISH_TEST_CHANGE_MODE": "additions"},
                         clear=True):
        additions = config_check.check_profile_enforcement(Config(), environ=dict(os.environ))
    refus = [r for r in additions if not r.ok and r.critical]
    avert = [r for r in additions if not r.ok and not r.critical]
    assert not refus and any("additions" in r.detail for r in avert), (
        "additions en production doit donner 0 refus + 1 avertissement")
    with mock.patch.dict(os.environ, {**BASE_PROD, "PUBLISH_TEST_CHANGE_MODE": "allow"},
                         clear=True):
        allow = config_check.check_profile_enforcement(Config(), environ=dict(os.environ))
    assert any("tests publiables sans blocage" in r.label
               for r in allow if not r.ok and r.critical), "allow doit REFUSER"


# ----------------------------------------------------------------- E4 : LOCK_STALE
def test_commentaire_lock_stale_aligne_sur_lock_py() -> None:
    """E4 : le commentaire LOCK_STALE_MINUTES du modèle décrit le comportement
    ACTUEL (flock noyau libéré à la mort du run ; âge résiduel = ancien format
    + cutoff des issues orphelines in_progress), aligné sur lock.py,
    pipeline.py et la table README — l'ancienne sémantique « verrou périmé par
    âge » a disparu."""
    i = ENV_EX.index("LOCK_STALE_MINUTES")
    com = ENV_EX[ENV_EX.rfind("# Verrou", 0, i):i]
    assert "flock" in com, "le flock (mécanisme réel depuis le lot 14) doit être nommé"
    assert "ANCIEN format" in com, "le rôle résiduel (ancien format) doit être nommé"
    assert "in_progress" in com and "status::error" in com, (
        "le cutoff des issues orphelines (rôle actuel) doit être documenté")
    assert "considéré périmé" not in com, "l'ancienne sémantique (vol par âge) persiste"
    # Le code décrit par le commentaire est bien celui-ci :
    assert "flock" in LOCK_SRC and "ancienne version" in LOCK_SRC
    assert "stale_minutes (LOCK_STALE_MINUTES)" in LOCK_SRC
    assert "timedelta(minutes=config.lock_stale_minutes)" in PIPE_SRC
    assert "ne sert plus pour le verrou" in README, "table README écartée du commentaire"


# -------------------------------------------------------------- E5 : MR_DRAFT_PREFIX
def test_mr_draft_prefix_inactif_defaut_identique_partout() -> None:
    """E5 : plus AUCUNE ligne active `MR_DRAFT_PREFIX=` dans le modèle —
    l'espace finale de « Draft: » n'est pas fiable dans un dotenv (perdue par
    python-dotenv/parseur check_env, gardée telle quelle par docker --env-file).
    Tant que la variable reste absente, le DÉFAUT code (« Draft: ») s'applique
    identiquement quel que soit le chargeur ; l'exemple commenté et
    l'explication restent sur place (anti-dérive), le défaut code et la table
    README restent exacts."""
    assert re.search(r"^MR_DRAFT_PREFIX=", ENV_EX, re.M) is None, (
        "la ligne active non quotée persiste : la valeur resterait dépendante du chargeur")
    assert re.search(r"^# MR_DRAFT_PREFIX=", ENV_EX, re.M), (
        "l'exemple commenté doit rester documenté (garde anti-dérive lot 37)")
    assert 'DÉFAUT (code et table README) : "Draft: " — espace finale incluse' in ENV_EX
    assert "docker run --env-file" in ENV_EX
    assert 'os.environ.get("MR_DRAFT_PREFIX", "Draft: ")' in CFG, "défaut code modifié (!)"
    assert "| `MR_DRAFT_PREFIX` | `Draft: ` |" in README, "table README modifiée (!)"
    try:
        from dotenv import dotenv_values
    except ImportError:  # pragma: no cover — environnement sans python-dotenv
        pytest.skip("python-dotenv indisponible")
    lu = dotenv_values(RACINE / ".env.example").get("MR_DRAFT_PREFIX")
    assert lu is None, f"python-dotenv charge encore {lu!r} : la ligne n'est pas inactive"
    # Et le défaut réel vu par un Config() construit sur le modèle chargé :
    with mock.patch.dict(os.environ, dict(dotenv_values(RACINE / ".env.example")), clear=True):
        assert Config().mr_draft_prefix == "Draft: "


# ------------------------------------------------------- non-régression + LOTS
def test_defauts_code_et_dialecte_inchanges() -> None:
    """Le lot ne change AUCUN défaut de réglage : PUBLISH_TEST_CHANGE_MODE
    reste additions, LOCK_STALE_MINUTES reste 120, le dialecte env_flags reste
    1/true/yes/on vs 0/false/no/off, et la validation __post_init__ porte bien
    les trois opt-ins (le rempart fail-fast est en place)."""
    assert 'os.environ.get("PUBLISH_TEST_CHANGE_MODE", "additions")' in CFG
    assert 'os.environ.get("LOCK_STALE_MINUTES", "120")' in CFG
    for var in TROIS:
        assert f'("{var}", False),' in CFG, f"{var} absent de la validation __post_init__"
    for base in ("AGENT_PERMISSIONS_ENABLED", "AGENT_ALLOW_GIT_WRITE", "PIPELINE_AGENT_RULES",
                 "PIPELINE_GIT_HOOKS", "PIPELINE_KILL_ESCAPED", "OPENCODE_FAIL_FAST"):
        assert f'("{base}",' in CFG, f"validation __post_init__ lot 50 dégradée : {base}"
    assert env_flags.TRUE_VALUES == frozenset({"1", "true", "yes", "on"})
    assert env_flags.FALSE_VALUES == frozenset({"0", "false", "no", "off"})


def test_lots_md_ligne_67_fidele() -> None:
    """La table LOTS documente le lot 67 (titre, écarts E1-E5, suite
    falsifiable, ancre README « Lot 50 ») sans dégrader les lignes 65/66."""
    l67 = [ligne for ligne in LOTS.splitlines() if ligne.startswith("| 67 |")]
    assert len(l67) == 1, f"ligne 67 absente ou dupliquée : {len(l67)}"
    for token in ("ECC_INTEGRITY_CHECK", "MODEL_PROBE_ENABLED", "CHROMIUM_PROBE_ENABLED",
                  "PUBLISH_TEST_CHANGE_MODE", "LOCK_STALE_MINUTES", "MR_DRAFT_PREFIX",
                  "env_flags", "test_lot67_chaine_doc_ecarts.py", "Lot 50",
                  "JAMAIS un refus"):
        assert token in l67[0], f"token absent de la ligne 67 : {token}"
    for n_lot, token in (("65", "cloudbuild.json"), ("66", "ECC_MODEL")):
        l_n = [ligne for ligne in LOTS.splitlines() if ligne.startswith(f"| {n_lot} |")]
        assert len(l_n) == 1 and token in l_n[0], f"ligne {n_lot} dégradée (!)"

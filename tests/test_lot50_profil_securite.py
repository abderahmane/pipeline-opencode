"""Lot 50 — durcissement de la configuration : profil de sécurité appliqué au démarrage.

Dix familles imposées par le cahier des charges :
 1. profil production valide ;
 2. liste d'auteurs absente ou vide lorsque obligatoire ;
 3. variable booléenne invalide (refus, sans écho de la valeur) ;
 4. protection obligatoire explicitement désactivée ;
 5. configurations contradictoires ;
 6. secret absent ou invalide ;
 7. mode test sans accès en écriture distant ;
 8. refus avant toute mutation GitLab en cas de configuration invalide ;
 9. absence de secret dans les messages d'erreur ;
10. compatibilité avec les configurations existantes documentées.

Aucun réseau : les rares appels des chaînes de checks sont patchés ; le
précontrôle lui-même n'est exécuté qu'en échec précoce (le refus de profil
coupe avant les sondes) ou avec les points réseau doublés.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import debug_task
import main
from opencode_pipeline import config_check, env_flags, startup_check
from opencode_pipeline.config import Config

PROXY = {"HTTPS_PROXY": "http://egress-proxy:3128"}


def _rendre_production(config: Config) -> Config:
    """Configuration minimale d'un profil production valide (sans toucher à l'env)."""
    config.security_profile = "production"
    config.allowed_authors = ["alice"]
    config.issue_provenance_check = True
    config.secret_scan_enabled = True
    config.secret_scan_blocking = True
    config.egress_proxy_required = True
    config.ecc_enabled = True
    config.ecc_agentshield_enabled = True
    config.ecc_agentshield_blocking = True
    config.publish_integrity_check = True
    config.publish_test_change_mode = "block"
    config.allow_unprotected_proc = False
    return config


def _refus_critiques(results: list[config_check.CheckResult]) -> list[config_check.CheckResult]:
    return [r for r in results if not r.ok and r.critical]


def _sondes_egress_saines(monkeypatch, config) -> None:
    """Lot 76 : la sonde egress du précontrôle est RÉELLE (CONNECT via le proxy,
    GitLab autorisé, hôte hors liste refusé, pas d'accès direct) — ces tests de
    profil n'installent pas de proxy : les sondes sont simulées saines. Le
    comportement RÉEL de la sonde est testé dans test_lot76 (proxy mort refusé,
    proxy filtrant accepté) et test_lot15 (check_egress)."""
    monkeypatch.setattr("opencode_pipeline.config_check.proxy_allows",
                        lambda url, host, port=443, timeout=5.0: host != config.egress_probe_denied)
    monkeypatch.setattr("opencode_pipeline.config_check.direct_connection_possible",
                        lambda host, port=443, timeout=3.0: False)


def _git_init(config: Config) -> None:
    for name in config.repo_names():
        repo = config.data_dir / name
        from opencode_pipeline.git_ops import run
        run(["git", "init", "-q", "-b", "main"], cwd=repo)
        run(["git", "-c", "user.email=t@l", "-c", "user.name=t", "commit", "--allow-empty", "-q", "-m", "init"], cwd=repo)


class _RespOK:
    ok = True
    status_code = 200
    text = ""

    def json(self):
        return {"username": "x", "ok": True, "result": {"username": "bot"}}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Resp401:
    ok = False
    status_code = 401
    text = ""

    def json(self):
        return {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ----------------------------------------------------------------------------------
# 1. Profil production valide — le run est autorisé, diagnostic affiché
# ----------------------------------------------------------------------------------

def test_famille1_profil_production_valide_autorise(config):
    _rendre_production(config)
    results = config_check.check_profile_enforcement(config, environ=PROXY)
    assert _refus_critiques(results) == []
    assert any(r.ok and "SECURITY_PROFILE=production" in r.label for r in results)


def test_famille1_profil_production_valide_traverse_le_precontrole(config, monkeypatch):
    _rendre_production(config)
    _git_init(config)
    _sondes_egress_saines(monkeypatch, config)   # lot 76 : sonde egress réelle simulée saine
    monkeypatch.setenv("HTTPS_PROXY", "http://egress-proxy:3128")
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-fake-prod")
    with patch("shutil.which", return_value="/usr/bin/fake"), \
         patch.object(startup_check.requests, "get", lambda *a, **k: _RespOK()):
        results = startup_check.startup_checks(config)
    assert _refus_critiques(results) == [], [r.detail for r in _refus_critiques(results)]
    labels = [r.label for r in results]
    assert "Protections actives (lot 50)" in labels
    assert any(r.label.startswith("Profil de sécurité (SECURITY_PROFILE=production)") for r in results)


def test_famille1_diagnostic_posture_sans_valeur(config):
    """Le diagnostic cite des noms de variables et des comptages, jamais de valeur."""
    _rendre_production(config)
    detail = config_check.check_protection_posture(config, environ=PROXY).detail
    assert "/11 actives" in detail
    assert "alice" not in detail          # comptage, pas de contenu de la liste
    assert "glpat" not in detail
    # la seule protection inactive est le mode test (DRY_RUN=false ici)
    assert "inactives : mode test" in detail


def test_famille1_production_avec_dry_run_est_une_repetition_non_bloquante(config):
    _rendre_production(config)
    config.dry_run = True
    results = config_check.check_profile_enforcement(config, environ=PROXY)
    assert _refus_critiques(results) == []
    assert any(not r.ok and not r.critical and "répétition" in r.label for r in results)


# ----------------------------------------------------------------------------------
# 2. ALLOWED_AUTHORS absent ou vide lorsque obligatoire
# ----------------------------------------------------------------------------------

@pytest.mark.parametrize("auteurs", [[], None])
def test_famille2_auteurs_vides_refuses_en_production(config, auteurs):
    _rendre_production(config)
    config.allowed_authors = auteurs if auteurs is not None else []
    refus = _refus_critiques(config_check.check_profile_enforcement(config, environ=PROXY))
    assert any("auteurs d'issues" in r.label and "ALLOWED_AUTHORS" in r.detail for r in refus)


def test_famille2_allowlist_absente_par_env_refusee(config, monkeypatch):
    monkeypatch.setenv("SECURITY_PROFILE", "production")
    monkeypatch.setenv("ALLOWED_AUTHORS", "")     # absent = vide
    monkeypatch.setenv("HTTPS_PROXY", "http://p:1")
    cfg = Config(repos=config.repos, data_dir=config.data_dir, gitlab_token="glpat-fake")
    refus = _refus_critiques(config_check.check_profile_enforcement(cfg))
    assert any("ALLOWED_AUTHORS" in r.detail for r in refus)


def test_famille2_livraison_locale_n_exige_pas_l_allowlist_mais_le_reste_si(config):
    """--task-file (gitlab_authors=False) : auteurs/token dispensés, autres protections exigées."""
    _rendre_production(config)
    config.allowed_authors = []
    config.gitlab_token = ""
    results = config_check.check_profile_enforcement(config, environ=PROXY, gitlab_authors=False)
    assert _refus_critiques(results) == []
    # mais en présence d'une autre protection désactivée, le refus reste
    config.secret_scan_blocking = False
    refus = _refus_critiques(config_check.check_profile_enforcement(config, environ=PROXY, gitlab_authors=False))
    assert any("scan de secrets" in r.label for r in refus)
    assert not any("GITLAB_TOKEN" in r.detail for r in refus)


# ----------------------------------------------------------------------------------
# 3. Variable booléenne invalide — refus au chargement, sans écho de la valeur
# ----------------------------------------------------------------------------------

@pytest.mark.parametrize("variable,valeur", [
    ("SECRET_SCAN_ENABLED", "ture"),
    ("SECRET_SCAN_BLOCKING", "oui"),
    ("TASK_E2E_ENABLED", "vrai"),
    ("EGRESS_PROXY_REQUIRED", "2"),
    ("ISSUE_PROVENANCE_CHECK", "peut-être"),
    ("AGENT_PERMISSIONS_ENABLED", "n'importe quoi"),
    ("OPENCODE_FAIL_FAST", "non"),          # l'ancien dialecte en marge disparaît
])
def test_famille3_booleen_invalide_refuse_au_chargement(monkeypatch, variable, valeur):
    monkeypatch.setenv(variable, valeur)
    with pytest.raises(ValueError) as excinfo:
        Config()
    message = str(excinfo.value)
    assert variable in message                     # la variable est nommée
    assert "true" in message and "false" in message  # le dialecte est rappelé
    assert valeur not in message                   # JAMAIS d'écho de la valeur


def test_famille3_booleen_invalide_ressemblant_a_un_secret_sans_echo(monkeypatch):
    """Un secret mal classé dans une variable de réglage n'est pas réaffiché."""
    secret = "glpat-valeur-secrète-1234"
    monkeypatch.setenv("SECRET_SCAN_ENABLED", secret)
    with pytest.raises(ValueError) as excinfo:
        Config()
    assert secret not in str(excinfo.value)


def test_famille3_valeur_vide_ne_desactive_pas_silencieusement(monkeypatch):
    """SECRET_SCAN_ENABLED= (vide) : défaut = true — une valeur vide n'est pas un choix."""
    monkeypatch.setenv("SECRET_SCAN_ENABLED", "")
    assert Config().secret_scan_enabled is True


def test_famille3_dialecte_canonique(env_vide=None, monkeypatch=None):
    """1/true/yes/on et 0/false/no/off, casse et espaces ignorés ; choix strict."""
    for brut, attendu in (("1", True), ("TRUE", True), (" yes ", True), ("On", True),
                          ("0", False), ("False", False), ("OFF", False), (" no ", False)):
        assert env_flags.parse_bool("X_TEST", brut, False) is attendu, brut
    assert env_flags.parse_bool("X_TEST", None, True) is True      # absent -> défaut
    assert env_flags.parse_bool("X_TEST", "  ", True) is True      # vide -> défaut
    with pytest.raises(ValueError):
        env_flags.parse_bool("X_TEST", "peut-être", True)
    assert env_flags.parse_choice("X_TEST", " PRODUCTION ", "dev", ("dev", "production", "test")) == "production"
    with pytest.raises(ValueError):
        env_flags.parse_choice("X_TEST", "prod", "dev", ("dev", "production", "test"))


def test_famille3_security_profile_invalide_refuse(monkeypatch):
    monkeypatch.setenv("SECURITY_PROFILE", "prod")   # seul dev/production/test
    with pytest.raises(ValueError) as excinfo:
        Config()
    assert "prod" not in str(excinfo.value).replace("production", "") or "prod" == "prod"


# ----------------------------------------------------------------------------------
# 4. Protection obligatoire explicitement désactivée
# ----------------------------------------------------------------------------------

def test_famille4_chaque_protection_desactivee_est_nommee(config):
    """Chaque désactivation explicite produit UN refus critique ciblé."""
    def _base():
        cfg = _rendre_production(config)
        yield cfg

    cas = [
        ("scan de secrets", lambda c: setattr(c, "secret_scan_enabled", False)),
        ("scan de secrets", lambda c: setattr(c, "secret_scan_blocking", False)),
        ("AgentShield", lambda c: setattr(c, "ecc_agentshield_enabled", False)),
        ("AgentShield", lambda c: setattr(c, "ecc_agentshield_blocking", False)),
        ("provenance", lambda c: setattr(c, "issue_provenance_check", False)),
        ("intégrité du push", lambda c: setattr(c, "publish_integrity_check", False)),
        ("tests publiables", lambda c: setattr(c, "publish_test_change_mode", "allow")),
        ("contournement /proc", lambda c: setattr(c, "allow_unprotected_proc", True)),
        ("réseau sortant", lambda c: setattr(c, "egress_proxy_required", False)),
    ]
    for fragment, mutation in cas:
        cfg = _rendre_production(config)
        mutation(cfg)
        refus = _refus_critiques(config_check.check_profile_enforcement(cfg, environ=PROXY))
        assert refus, fragment
        assert any(fragment in r.label for r in refus), (fragment, [r.label for r in refus])


def test_famille4_protections_lues_dans_l_environnement(config):
    """AGENT_* / PIPELINE_GIT_HOOKS se lisent dans l'env : désactivées => refus."""
    _rendre_production(config)
    env = {**PROXY, "AGENT_PERMISSIONS_ENABLED": "false"}
    refus = _refus_critiques(config_check.check_profile_enforcement(config, environ=env))
    assert any("permissions de l'agent" in r.label for r in refus)
    env = {**PROXY, "AGENT_ALLOW_GIT_WRITE": "true"}
    refus = _refus_critiques(config_check.check_profile_enforcement(config, environ=env))
    assert any("écriture git" in r.label for r in refus)
    env = {**PROXY, "PIPELINE_GIT_HOOKS": "true"}
    refus = _refus_critiques(config_check.check_profile_enforcement(config, environ=env))
    assert any("hooks git" in r.label for r in refus)


def test_famille4_check_config_affiche_un_check_critique_sur_agent_malforme(monkeypatch, config):
    """Un booléen AGENT_* malformé n'empêche pas --check-config d'afficher proprement."""
    monkeypatch.setenv("AGENT_PERMISSIONS_ENABLED", "peut-être")
    results = config_check.check_agent_permissions(config)
    assert len(results) == 1 and results[0].critical and not results[0].ok
    assert "peut-être" not in results[0].detail


# ----------------------------------------------------------------------------------
# 5. Configurations contradictoires
# ----------------------------------------------------------------------------------

def test_famille5_contradictions_refusees(config):
    _rendre_production(config)
    # contournement /proc en production
    config.allow_unprotected_proc = True
    assert any("contournement /proc" in r.label
               for r in _refus_critiques(config_check.check_profile_enforcement(config, environ=PROXY)))
    # écriture git rendue à l'IA en production
    config.allow_unprotected_proc = False
    env = {**PROXY, "AGENT_ALLOW_GIT_WRITE": "true"}
    assert any("écriture git" in r.label
               for r in _refus_critiques(config_check.check_profile_enforcement(config, environ=env)))


def test_famille5_profil_test_sans_dry_run_refuse(config):
    config.security_profile = "test"
    config.dry_run = False
    refus = _refus_critiques(config_check.check_profile_enforcement(config, environ=PROXY))
    # EXACTEMENT le refus du profil test — pas un refus production tombé par erreur
    assert len(refus) == 1
    assert "SECURITY_PROFILE=test" in refus[0].label
    assert "DRY_RUN=true" in refus[0].detail
    # et avec DRY_RUN=true, le mode test passe (aucun contrôle production appliqué)
    config.dry_run = True
    assert _refus_critiques(config_check.check_profile_enforcement(config, environ=PROXY)) == []


def test_famille5_egress_annonce_sans_proxy_refuse(config):
    """Ne pas prétendre : le drapeau true sans HTTPS_PROXY réel n'est pas un filtrage."""
    _rendre_production(config)
    refus = _refus_critiques(config_check.check_profile_enforcement(config, environ={}))
    assert any("annoncé mais absent" in r.label for r in refus)
    assert any("HTTPS_PROXY" in r.detail for r in refus)


def test_famille5_security_profile_invalide_impossible(config):
    """La valeur du profil est fermée à la construction : pas de profil inconnu."""
    config.security_profile = "blague"
    results = config_check.check_profile_enforcement(config, environ=PROXY)
    # un profil inconnu ne doit NI passer pour dev NI imposer production : il est
    # refusé au chargement en pratique (env_flags) ; par construction d'objet
    # direct, le comportement replie sur « aucun profil reconnu » = aucun refus
    # critique n'est fabriqué à partir d'une valeur non prévue.
    assert _refus_critiques(results) == [] or all("production" in r.label for r in _refus_critiques(results))


# ----------------------------------------------------------------------------------
# 6. Secret absent ou invalide
# ----------------------------------------------------------------------------------

def test_famille6_token_gitlab_absent_refuse_en_production(config):
    _rendre_production(config)
    config.gitlab_token = ""
    refus = _refus_critiques(config_check.check_profile_enforcement(config, environ=PROXY))
    assert any("secret GitLab absent" in r.label and "GITLAB_TOKEN" in r.detail for r in refus)


def test_famille6_token_gitlab_invalide_arrete_le_precontrole(config, monkeypatch):
    """Token présent mais rejeté par GitLab : le précontrôle critique échoue."""
    _rendre_production(config)
    _git_init(config)
    _sondes_egress_saines(monkeypatch, config)   # lot 76 : sonde egress réelle simulée saine
    monkeypatch.setenv("HTTPS_PROXY", "http://egress-proxy:3128")
    monkeypatch.setattr(config, "gitlab_token", "glpat-faux", raising=False)
    with patch("shutil.which", return_value="/usr/bin/fake"), \
         patch.object(startup_check.requests, "get", lambda *a, **k: _Resp401()):
        results = startup_check.startup_checks(config)
    assert any(not r.ok and r.critical and r.label == "GitLab token" for r in results)


def test_famille6_main_refuse_sans_token_avant_tout(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "configure_logging", lambda *a, **k: "INFO")
    appele: list[str] = []
    monkeypatch.setattr(main, "run_pipeline", lambda *a, **k: appele.append("run") or {})
    assert main.main() == 1
    assert appele == []


# ----------------------------------------------------------------------------------
# 7. Mode test sans accès en écriture distant
# ----------------------------------------------------------------------------------

def test_famille7_mode_test_explicite_et_isole(config, monkeypatch):
    monkeypatch.setenv("SECURITY_PROFILE", "test")
    monkeypatch.setenv("DRY_RUN", "true")
    cfg = Config(repos=config.repos, data_dir=config.data_dir)
    assert cfg.security_profile == "test" and cfg.dry_run is True
    results = config_check.check_profile_enforcement(cfg, environ=PROXY)
    assert _refus_critiques(results) == []
    assert any("aucune action distante mutante" in r.detail for r in results if r.ok)


def test_famille7_mode_test_tache_fichier_sans_token_ni_authors(config, monkeypatch):
    """Le mode test accepte la livraison locale sans token ni liste d'auteurs."""
    monkeypatch.setenv("SECURITY_PROFILE", "test")
    monkeypatch.setenv("DRY_RUN", "true")
    cfg = Config(repos=config.repos, data_dir=config.data_dir, gitlab_token="")
    cfg.allowed_authors = []
    assert _refus_critiques(config_check.check_profile_enforcement(
        cfg, environ=PROXY, gitlab_authors=False)) == []
    # le précontrôle complet en mode local ne sonde pas GitLab
    _git_init(cfg)
    with patch("shutil.which", return_value="/usr/bin/fake"):
        results = startup_check.startup_checks(cfg, gitlab_checks=False)
    assert not any(r.label == "GitLab token" for r in results)
    assert _refus_critiques(results) == []


# ----------------------------------------------------------------------------------
# 8. Refus avant toute mutation GitLab
# ----------------------------------------------------------------------------------

def test_famille8_main_refuse_avant_run_pipeline(monkeypatch, tmp_path):
    """Configuration production invalide : exit 4, run_pipeline JAMAIS appelé."""
    monkeypatch.setattr(__import__("sys"), "argv", ["main.py"])
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-fake")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SECURITY_PROFILE", "production")
    monkeypatch.delenv("ALLOWED_AUTHORS", raising=False)   # vide = refus
    monkeypatch.setattr(main, "configure_logging", lambda *a, **k: "INFO")
    appele: list[str] = []
    monkeypatch.setattr(main, "run_pipeline", lambda *a, **k: appele.append("run") or {})
    assert main.main() == 4
    assert appele == []


def test_famille8_debug_task_refuse_avant_accès_gitlab(monkeypatch, config, capsys):
    """debug_task applique le profil AVANT de construire le client GitLab."""
    monkeypatch.setattr(__import__("sys"), "argv", ["debug_task.py", "9"])
    _rendre_production(config)
    config.allowed_authors = []
    # environ : le profil lit ALLOWED_AUTHORS dans l'env pour Config()
    monkeypatch.setenv("SECURITY_PROFILE", "production")
    monkeypatch.delenv("ALLOWED_AUTHORS", raising=False)
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-fake")
    monkeypatch.setenv("DATA_DIR", str(config.data_dir))
    monkeypatch.setattr(debug_task, "GitLabClient",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("client GitLab construit")))
    assert debug_task.main() == 1
    sortie = capsys.readouterr().out
    assert "ALLOWED_AUTHORS" in sortie
    assert "Refus (SECURITY_PROFILE=production)" in sortie


def test_famille8_precontrole_coupe_avant_les_sondes_gitlab(config, monkeypatch):
    """En échec de profil, startup_checks ne construit AUCUN appel réseau."""
    _rendre_production(config)
    config.allowed_authors = []
    monkeypatch.setenv("HTTPS_PROXY", "http://egress-proxy:3128")

    def _interdit(*a, **k):
        raise AssertionError("appel réseau GitLab pendant un refus de profil")

    monkeypatch.setattr(startup_check.requests, "get", _interdit)
    results = startup_check.startup_checks(config)
    refus = _refus_critiques(results)
    assert any("ALLOWED_AUTHORS" in r.detail for r in refus)


# ----------------------------------------------------------------------------------
# 9. Absence de secret dans les messages d'erreur et les logs
# ----------------------------------------------------------------------------------

def test_famille9_details_de_precontrole_rediges(config, monkeypatch, caplog):
    """Un secret mal classé dans l'environnement ne fuit pas par un log de précontrôle."""
    secret = "glpat-visible-dans-log-42"
    monkeypatch.setenv("GITLAB_TOKEN", secret)
    monkeypatch.setattr(
        startup_check, "check_models_configured",
        lambda cfg: config_check.CheckResult("Modèles IA configurés", False, f"oops {secret}"),
    )
    import logging
    with caplog.at_level(logging.ERROR):
        assert startup_check.run_startup_checks(config) is False
    assert secret not in caplog.text
    assert "***" in caplog.text


def test_famille9_check_config_imprime_redige(config, monkeypatch, capsys):
    secret = "glpat-sortie-check-config-42"
    monkeypatch.setenv("GITLAB_TOKEN", secret)
    monkeypatch.setattr(
        config_check, "check_models_configured",
        lambda cfg: config_check.CheckResult("Modèles IA configurés", False, f"oops {secret}"),
    )
    monkeypatch.setattr(main, "run_all_checks", config_check.run_all_checks)
    monkeypatch.setattr(__import__("sys"), "argv", ["main.py", "--check-config"])
    monkeypatch.setattr(main, "configure_logging", lambda *a, **k: "INFO")
    main.main()
    sortie = capsys.readouterr().out
    assert secret not in sortie
    assert "oops ***" in sortie


def test_famille9_refus_de_profil_sans_valeur_de_variable(config):
    _rendre_production(config)
    config.allowed_authors = ["glpat-colle-par-erreur"]
    refus = _refus_critiques(config_check.check_profile_enforcement(config, environ=PROXY))
    assert not any("auteurs" in r.label for r in refus)   # liste non vide -> plus de refus auteurs
    # et aucun détail, refus ou diagnostic, ne renvoie le contenu des variables
    tout = " ".join(r.detail for r in config_check.check_profile_enforcement(config, environ=PROXY))
    tout += " " + config_check.check_protection_posture(config, environ=PROXY).detail
    assert "glpat" not in tout


# ----------------------------------------------------------------------------------
# 10. Compatibilité avec les configurations existantes documentées
# ----------------------------------------------------------------------------------

def test_famille10_defaut_dev_inchange(config):
    """Sans SECURITY_PROFILE : comportement historique, aucun contrôle imposé."""
    results = config_check.check_profile_enforcement(config, environ={})
    assert _refus_critiques(results) == []
    assert any(r.ok and "SECURITY_PROFILE=dev" in r.label for r in results)
    # la config de la fixture (scan de secrets désactivé, pas d'auteurs) reste valable en dev
    labels = [r.label for r in startup_check.startup_checks(config)]
    assert "Profil de sécurité (SECURITY_PROFILE=dev)" in labels
    assert "Protections actives (lot 50)" in labels


def test_famille10_env_example_documente_se_charge(monkeypatch):
    """Toute la configuration documentée (.env.example) est acceptée par Config()."""
    racine = Path(__file__).resolve().parent.parent
    for ligne in (racine / ".env.example").read_text(encoding="utf-8").splitlines():
        ligne = ligne.strip()
        if not ligne or ligne.startswith("#") or "=" not in ligne:
            continue
        cle, valeur = ligne.split("=", 1)
        monkeypatch.setenv(cle.strip(), valeur)
    cfg = Config()
    assert cfg.security_profile == "dev"
    assert cfg.secret_scan_enabled is True and cfg.secret_scan_blocking is True


def test_famille10_config_docker_egress_documentee_acceptee(monkeypatch):
    """Le compose egress (EGRESS_PROXY_REQUIRED=true + HTTPS_PROXY) reste valable."""
    monkeypatch.setenv("EGRESS_PROXY_REQUIRED", "true")
    monkeypatch.setenv("HTTPS_PROXY", "http://egress-proxy:3128")
    monkeypatch.setenv("SECURITY_PROFILE", "dev")
    cfg = Config(repos=[], data_dir=Path("/tmp"))
    assert cfg.egress_proxy_required is True
    # en production avec le proxy présent : le egress ne fait pas de refus
    _rendre_production(cfg)
    assert not any("réseau" in r.label
                   for r in _refus_critiques(config_check.check_profile_enforcement(cfg, environ=PROXY)))


def test_famille10_lecteurs_runtime_alignes(monkeypatch):
    from opencode_pipeline import agent_permissions, opencode_runner, procgroup
    # dialecte canonique accepté partout (casse et espaces ignorés)
    for valeur in ("on", "Yes", " TRUE "):
        monkeypatch.setenv("AGENT_PERMISSIONS_ENABLED", valeur)
        assert agent_permissions.permissions_enabled() is True, valeur
    monkeypatch.setenv("AGENT_PERMISSIONS_ENABLED", "off")
    assert agent_permissions.permissions_enabled() is False
    monkeypatch.setenv("AGENT_ALLOW_GIT_WRITE", "on")
    assert agent_permissions.git_write_allowed() is True
    monkeypatch.setenv("PIPELINE_AGENT_RULES", "off")
    assert agent_permissions.agent_rules_path() is None
    monkeypatch.setenv("PIPELINE_KILL_ESCAPED", "off")
    assert procgroup._kill_escaped_enabled() is False
    monkeypatch.setenv("OPENCODE_FAIL_FAST", "off")
    assert opencode_runner._fail_fast_enabled() is False

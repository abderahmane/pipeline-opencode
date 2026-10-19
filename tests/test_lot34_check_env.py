"""Lot 34 — scripts/check_env.py : vérification du fichier .env.

Couvre : l'analyse KEY=VALUE (commentaires, préfixe export, guillemets,
doublons, lignes invalides), les trois questions du script (fichier présent ?
paramètres obligatoires présents et non vides ? recommandations de sécurité ?),
la détection des variables inconnues (faute de frappe) et obsolètes, les droits
du fichier, le mode --show (exemples factices, jamais de valeur réelle), le
rapport --json et les codes de retour (0 OK, 1 échec, 2 option invalide).
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "scripts" / "check_env.py"
_EXAMPLE = _ROOT / ".env.example"

# Chargement par chemin : scripts/ n'est pas un paquet (pas de __init__.py).
# Le module DOIT être enregistré dans sys.modules avant exec_module, sinon les
# dataclasses à annotations différées ne retrouvent pas leur module.
_spec = importlib.util.spec_from_file_location("check_env_lot34", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_env = importlib.util.module_from_spec(_spec)
sys.modules["check_env_lot34"] = check_env
_spec.loader.exec_module(check_env)


def _write(tmp_path: Path, content: str, name: str = ".env", mode: int = 0o600) -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)
    return path


def _report(tmp_path: Path, content: str, mode: int = 0o600) -> check_env.EnvReport:
    return check_env.build_report(_write(tmp_path, content, mode=mode), _EXAMPLE)


# ---------------------------------------------------------------- analyse KEY=VALUE


def test_parse_env_lit_valeurs_commentaires_et_export(tmp_path: Path):
    env = tmp_path / "a.env"
    env.write_text(
        "# commentaire de tête\n"
        "GITLAB_URL=https://gitlab.exemple:8443/gitlab\n"
        "export DRY_RUN=true\n"
        "\n"
        "   # commentaire indenté\n"
        "ALLOWED_AUTHORS=alice,bob\n",
        encoding="utf-8",
    )
    values, problems, duplicates = check_env.parse_env_file(env)
    assert values == {
        "GITLAB_URL": "https://gitlab.exemple:8443/gitlab",
        "DRY_RUN": "true",
        "ALLOWED_AUTHORS": "alice,bob",
    }
    assert problems == [] and duplicates == []


def test_parse_env_guillemets_et_commentaires_en_ligne(tmp_path: Path):
    env = tmp_path / "a.env"
    env.write_text(
        'A="x # y"   # le # entre guillemets fait partie de la valeur\n'
        "B='tok''en'\n"
        "C=abc # note\n"
        "D= # commentaire sans valeur\n"
        "E=valeur#collee\n"          # un # collé n'est pas un commentaire
        'F="fin" # note après fermeture\n',
        encoding="utf-8",
    )
    values, problems, _ = check_env.parse_env_file(env)
    assert values == {
        "A": "x # y",
        "B": "tok''en",        # guillemets simples non appariés : retirés en bord seulement
        "C": "abc",
        "D": "",
        "E": "valeur#collee",
        "F": "fin",
    }
    assert problems == []


def test_parse_env_doublon_derniere_valeur_gagne(tmp_path: Path):
    env = tmp_path / "a.env"
    env.write_text("DRY_RUN=true\nDRY_RUN=false\n", encoding="utf-8")
    values, _, duplicates = check_env.parse_env_file(env)
    assert values["DRY_RUN"] == "false"
    assert duplicates == ["DRY_RUN"]


def test_parse_env_lignes_invalides_signalees_sans_bloquer_les_autres(tmp_path: Path):
    env = tmp_path / "a.env"
    env.write_text(
        "sans_egale\n"
        "BAD-KEY=x\n"
        "DRY_RUN=true\n",
        encoding="utf-8",
    )
    values, problems, _ = check_env.parse_env_file(env)
    assert values == {"DRY_RUN": "true"}
    assert len(problems) == 2
    assert "ligne 1" in problems[0] and "ligne 2" in problems[1]


# ---------------------------------------------------------------- rapport de vérification


def test_fichier_absent_est_bloquant_avec_le_conseil_de_creation(tmp_path: Path):
    report = check_env.build_report(tmp_path / "absent.env", _EXAMPLE)
    assert report.exists is False and report.readable is False
    blocking = check_env.blocking_issues(report)
    assert len(blocking) == 1 and "absent" in blocking[0]
    texte = check_env.format_human(report, _EXAMPLE)
    assert "cp .env.example" in texte and "absent.env" in texte


def test_obligatoires_absentes_ou_vides_bloquent(tmp_path: Path):
    report = _report(tmp_path, "DRY_RUN=true\n")
    names = {s.name: s.state for s in report.missing_required}
    assert names == {"GITLAB_TOKEN": "absent", "TELEGRAM_BOT_TOKEN": "absent"}
    assert [s.name for s in report.required_ok] == ["MODEL_DEV", "MODEL_FIX"]
    assert all(s.state == "absent" for s in report.required_ok)
    texte = check_env.format_human(report, _EXAMPLE)
    assert "GITLAB_TOKEN : absent" in texte and "TELEGRAM_BOT_TOKEN : absent" in texte
    assert "Exemple : GITLAB_TOKEN=" in texte  # rôle + exemple pour chaque manque


def test_obligatoire_vide_est_signale_comme_vide(tmp_path: Path):
    report = _report(tmp_path, "GITLAB_TOKEN=\nTELEGRAM_BOT_TOKEN=t2\n")
    assert [(s.name, s.state) for s in report.missing_required] == [("GITLAB_TOKEN", "vide")]


def test_model_dev_present_mais_vide_bloque_absent_passe(tmp_path: Path):
    # only_if_present : absent -> défaut du projet appliqué ; vide -> refus de démarrer.
    report = _report(tmp_path, "GITLAB_TOKEN=t1\nTELEGRAM_BOT_TOKEN=t2\nMODEL_DEV=\n")
    assert [s.name for s in report.empty_forbidden] == ["MODEL_DEV"]
    assert check_env.blocking_issues(report)
    report_ok = _report(tmp_path, "GITLAB_TOKEN=t1\nTELEGRAM_BOT_TOKEN=t2\n")
    assert not report_ok.empty_forbidden
    assert not check_env.blocking_issues(report_ok)


def test_recommandees_manquantes_avertissent_sans_bloquer(tmp_path: Path):
    report = _report(tmp_path, "GITLAB_TOKEN=t1\nTELEGRAM_BOT_TOKEN=t2\n")
    assert {s.name for s in report.recommended_missing} == {
        "ALLOWED_AUTHORS", "ECC_AGENTSHIELD_ENABLED", "EGRESS_PROXY_REQUIRED",
    }
    assert not check_env.blocking_issues(report)
    texte = check_env.format_human(report, _EXAMPLE)
    assert "Profil de sécurité" in texte and "ALLOWED_AUTHORS" in texte


def test_profil_de_securite_complet_n_avertit_pas(tmp_path: Path):
    report = _report(
        tmp_path,
        "GITLAB_TOKEN=t1\nTELEGRAM_BOT_TOKEN=t2\n"
        "ALLOWED_AUTHORS=alice\nECC_AGENTSHIELD_ENABLED=true\nEGRESS_PROXY_REQUIRED=true\n",
    )
    assert report.recommended_missing == []
    assert check_env.other_warnings(report) == []


def test_variables_inconnues_et_obsoletes_sont_signalees(tmp_path: Path):
    report = _report(
        tmp_path,
        "GITLAB_TOKEN=t1\nTELEGRAM_BOT_TOKEN=t2\n"
        "GITLAB_TOKKEN=oops\nECC_SECURITY_SCAN_ENABLED=true\n",
    )
    assert report.unknown == ["GITLAB_TOKKEN"]
    assert report.obsolete == ["ECC_SECURITY_SCAN_ENABLED (remplacé par ECC_SECURITY_REVIEW_ENABLED)"]


def test_doublon_et_lignes_invalides_arrivent_dans_les_avertissements(tmp_path: Path):
    report = _report(tmp_path, "GITLAB_TOKEN=t1\nGITLAB_TOKEN=t2\nTELEGRAM_BOT_TOKEN=t3\noops\n")
    assert report.duplicates == ["GITLAB_TOKEN"]
    assert any("ligne 4" in w for w in check_env.other_warnings(report))


def test_droits_permissifs_avertissent_droits_600_passent(tmp_path: Path):
    large = _report(tmp_path, "GITLAB_TOKEN=t1\nTELEGRAM_BOT_TOKEN=t2\n", mode=0o644)
    assert large.mode == "644" and large.mode_warning is True
    strict = _report(tmp_path, "GITLAB_TOKEN=t1\nTELEGRAM_BOT_TOKEN=t2\n", mode=0o600)
    assert strict.mode == "600" and strict.mode_warning is False


def test_variables_documentees_absentes_comptees_en_info(tmp_path: Path):
    report = _report(tmp_path, "GITLAB_TOKEN=t1\nTELEGRAM_BOT_TOKEN=t2\n")
    assert "DRY_RUN" in report.documented_absent
    assert "GITLAB_TOKEN" not in report.documented_absent  # obligatoires hors liste info
    texte = check_env.format_human(report, _EXAMPLE, show_all=True)
    assert "DRY_RUN" in texte and "défauts du projet appliqués" in texte


# ---------------------------------------------------------------- sorties et codes


def test_json_structure_et_aucune_valeur_reelle(tmp_path: Path):
    secret = "glpat-VRAI-SECRET-a-ne-pas-afficher"
    report = _report(tmp_path, f"GITLAB_TOKEN={secret}\nTELEGRAM_BOT_TOKEN=123:abc\n")
    payload = json.loads(check_env.format_json(report))
    assert payload["exists"] is True and payload["ok"] is True
    assert {"name": "GITLAB_TOKEN", "state": "present", "ok": True} in payload["required"]
    assert payload["required_problems"] == []
    assert "GITLAB_TOKKEN" not in payload["unknown"]
    assert secret not in check_env.format_json(report)
    assert secret not in check_env.format_human(report, _EXAMPLE)


def test_json_fichier_absent_est_structurer(tmp_path: Path):
    report = check_env.build_report(tmp_path / "absent.env", _EXAMPLE)
    payload = json.loads(check_env.format_json(report))
    assert payload["exists"] is False and payload["ok"] is False
    assert payload["blocking"] and payload["required_problems"] == []


def test_show_affiche_obligatoires_exemples_et_descriptions(capsys):
    assert check_env.main(["--show", "--example", str(_EXAMPLE)]) == 0
    out = capsys.readouterr().out
    for name in ("GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "MODEL_DEV", "MODEL_FIX"):
        assert name in out
        assert f"{name}=" in out          # exemple factice affiché
    assert "glpat-xxxxxxxxxxxxxxxxxxxx" in out
    assert "scope « api »" in out
    # sans --all, pas de recommandées ni d'optionnelles
    assert "ECC_AGENTSHIELD_ENABLED" not in out and "DRY_RUN" not in out


def test_show_all_ajoute_recommandees_et_optionnelles(capsys):
    assert check_env.main(["--show", "--all", "--example", str(_EXAMPLE)]) == 0
    out = capsys.readouterr().out
    assert "ECC_AGENTSHIELD_ENABLED" in out and "true" in out
    assert "DRY_RUN" in out               # optionnelle documentée par .env.example


def test_show_ne_lit_jamais_le_env_reel(tmp_path: Path, capsys):
    secret = "glpat-JAMAIS-AFFICHE-9999"
    _write(tmp_path, f"GITLAB_TOKEN={secret}\nTELEGRAM_BOT_TOKEN=t2\n")
    assert check_env.main(["--show", "--env", str(tmp_path / ".env"),
                           "--example", str(_EXAMPLE)]) == 0
    assert secret not in capsys.readouterr().out


def test_codes_retour_ok_echec_et_strict(tmp_path: Path):
    ok = _write(tmp_path, "GITLAB_TOKEN=t1\nTELEGRAM_BOT_TOKEN=t2\n", name="ok.env")
    assert check_env.main(["--env", str(ok), "--example", str(_EXAMPLE)]) == 0
    assert check_env.main(["--env", str(ok), "--example", str(_EXAMPLE), "--strict"]) == 1
    assert check_env.main(["--env", str(tmp_path / "rien.env"),
                           "--example", str(_EXAMPLE)]) == 1
    assert check_env.main(["--env", str(ok), "--example", str(_EXAMPLE), "--json"]) == 0


def test_cli_sous_processus_option_invalide_code_2():
    r = subprocess.run([sys.executable, str(_SCRIPT), "--option-fantome"],
                       capture_output=True, text=True)
    assert r.returncode == 2


def test_modele_env_example_livre_est_complet(tmp_path: Path):
    """Garde-fou catalogue <-> modèle : chaque paramètre obligatoire a une
    entrée NON VIDE dans le .env.example livré — sinon l'exemple fourni aux
    utilisateurs serait lui-même incomplet."""
    env = tmp_path / ".env"
    env.write_text(_EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    report = check_env.build_report(env, _EXAMPLE)
    assert report.missing_required == []
    assert report.empty_forbidden == []
    assert report.parse_problems == []
    assert report.unknown == []          # le modèle ne documente rien d'inconnu


def test_liste_obsolete_en_phase_avec_config_check():
    """Le miroir _OBSOLETE du script doit suivre _REMOVED_ECC_SETTINGS du
    module de vérification — sinon une variable retirée passerait inaperçue."""
    from opencode_pipeline.config_check import _REMOVED_ECC_SETTINGS
    assert set(check_env._OBSOLETE) == set(_REMOVED_ECC_SETTINGS)

"""Mode développement, liens de logs, surveillance des commandes de l'agent, Flutter et timeout des tests."""
from __future__ import annotations

import logging
import os
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from opencode_pipeline import agent_server as server
from opencode_pipeline import (
    autocorrect,
    devmode,
    hardening,
    logging_setup,
    run_logs,
    tests_runner,
)
from opencode_pipeline.git_ops import CmdResult


@pytest.fixture(autouse=True)
def _env_propre(monkeypatch):
    for name in ("DEV_MODE", "DEV_PROMPT_MAX_CHARS", "LOG_LEVEL", "SHOW_COMMANDS", "HOST_DATA_DIR",
                 "FLUTTER_TEST_CONCURRENCY", "AUTOCORRECT_ON_TIMEOUT", "AGENT_AI_STALL_SEC",
                 "AGENT_AI_QUIET_SEC", "AGENT_FLUTTER_TEST_MAX_SEC", "AGENT_RUNNER_URL", "LOG_BASE_URL",
                 "PIPELINE_DESIGN_READONLY"):
        monkeypatch.delenv(name, raising=False)


# --- DEV_MODE --------------------------------------------------------------------------------------------

def test_dev_mode_desactive_par_defaut_et_aucun_prompt_journalise(caplog):
    assert devmode.enabled() is False
    with caplog.at_level(logging.INFO):
        devmode.log_prompt("de test", "secret de tâche")
    assert "secret de tâche" not in caplog.text


def test_dev_mode_journalise_le_prompt_complet_masque(monkeypatch, caplog):
    monkeypatch.setenv("DEV_MODE", "true")
    prompt = "Fais ceci.\nToken : glpat-AAAAAAAAAAAAAAAAAAAA\nFin."
    with caplog.at_level(logging.INFO):
        devmode.log_prompt("de test", prompt)
    assert "Fais ceci." in caplog.text and "Fin." in caplog.text
    assert "glpat-AAAAAAAAAAAAAAAAAAAA" not in caplog.text


def test_dev_mode_borne_la_longueur_du_prompt(monkeypatch, caplog):
    monkeypatch.setenv("DEV_MODE", "1")
    monkeypatch.setenv("DEV_PROMPT_MAX_CHARS", "50")
    with caplog.at_level(logging.INFO):
        devmode.log_prompt("long", "x" * 500)
    assert "tronqué : 500 caractères" in caplog.text and "x" * 51 not in caplog.text


def test_dev_mode_valeur_invalide_refusee(monkeypatch):
    monkeypatch.setenv("DEV_MODE", "peut-etre")
    with pytest.raises(ValueError):
        devmode.enabled()


def test_dev_mode_implique_affichage_des_commandes(monkeypatch):
    assert hardening.commandes_affichees() is False
    monkeypatch.setenv("DEV_MODE", "on")
    assert hardening.commandes_affichees() is True


def test_dev_mode_niveau_debug_sauf_log_level_explicite(monkeypatch):
    monkeypatch.setenv("DEV_MODE", "true")
    try:
        assert logging_setup.configure_logging() == "DEBUG"
        monkeypatch.setenv("LOG_LEVEL", "warning")
        assert logging_setup.configure_logging() == "WARNING"
    finally:
        logging.getLogger().handlers.clear()
        logging.getLogger().setLevel(logging.WARNING)


# --- chemin complet et lien des logs ---------------------------------------------------------------------

def test_log_locations_avec_dossier_hote(monkeypatch):
    monkeypatch.setenv("HOST_DATA_DIR", "/srv/pipeline/data")
    name = "run-" + "a" * 32 + "-issue-1-x-12345678-abcdef12.log"
    found = run_logs.log_locations(Path("/data/.pipeline-logs") / name)
    assert found["conteneur"] == f"/data/.pipeline-logs/{name}"
    assert found["hôte"] == f"/srv/pipeline/data/.pipeline-logs/{name}"
    assert found["fichier"] == f"file:///srv/pipeline/data/.pipeline-logs/{name}"
    assert found["visionneuse"].endswith(f"?log={name}")


def test_log_locations_sans_dossier_hote_ou_relatif(monkeypatch):
    path = Path("/data/.pipeline-logs/run-" + "b" * 32 + "-x-12345678-abcdef12.log")
    assert set(run_logs.log_locations(path)) == {"conteneur", "visionneuse"}
    monkeypatch.setenv("HOST_DATA_DIR", "./data")   # relatif : aucun chemin d'hôte inventé
    assert "hôte" not in run_logs.log_locations(path)


def test_allocate_log_annonce_le_chemin(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HOST_DATA_DIR", "/srv/d")
    with caplog.at_level(logging.INFO, logger="opencode_pipeline.run_logs"):
        path = run_logs.allocate_log(tmp_path / ".pipeline-logs", "tache", repo="r", issue=1)
    assert "[logs] Fichier de log" in caplog.text
    assert str(path) in caplog.text and "file:///srv/d/.pipeline-logs/" in caplog.text


# --- Flutter ---------------------------------------------------------------------------------------------

def test_concurrence_flutter_defaut_et_validation(monkeypatch):
    assert tests_runner.flutter_test_concurrency() == 1
    monkeypatch.setenv("FLUTTER_TEST_CONCURRENCY", "4")
    assert tests_runner.flutter_test_concurrency() == 4
    for bad in ("0", "17", "abc", "-2"):
        monkeypatch.setenv("FLUTTER_TEST_CONCURRENCY", bad)
        assert tests_runner.flutter_test_concurrency() == 1


def test_flutter_test_recoit_la_concurrence(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUTTER_TEST_CONCURRENCY", "2")
    (tmp_path / ".git").mkdir()
    (tmp_path / "pubspec.yaml").write_text("name: app\n", encoding="utf-8")
    calls = []

    def fake(cmd, cwd, timeout=None, may_fail=False, env=None):
        calls.append(list(cmd))
        if cmd[:3] == ["flutter", "pub", "get"]:
            (cwd / ".dart_tool").mkdir(exist_ok=True)
            (cwd / ".dart_tool" / "package_config.json").write_text("{}", encoding="utf-8")
        return CmdResult(0, "", "")

    with patch.object(tests_runner, "run", fake):
        assert tests_runner.run_tests(tmp_path, "flutter", 60).ok
    assert ["flutter", "test", "--no-pub", "--concurrency=2"] in calls


def test_enveloppe_flutter_impose_la_concurrence(tmp_path):
    """L'enveloppe de l'image agent : concurrence ajoutée à `flutter test`, jamais écrasée, rien d'autre touché."""
    fake_sdk = tmp_path / "flutter"
    fake_sdk.write_text('#!/bin/sh\necho "$@"\n')
    fake_sdk.chmod(0o755)
    wrapper = (Path(__file__).resolve().parent.parent / "docker" / "flutter-wrapper.sh").read_text()
    script = tmp_path / "wrap.sh"
    script.write_text(wrapper.replace("/opt/flutter/bin/flutter", str(fake_sdk)))
    script.chmod(0o755)

    def run(*args, **env):
        out = subprocess.run([str(script), *args], capture_output=True, text=True, check=True,
                             env={"PATH": os.environ["PATH"], **env})
        return out.stdout.strip()

    assert run("test", "--no-pub") == "test --concurrency=1 --no-pub"
    assert run("test", "--no-pub", FLUTTER_TEST_CONCURRENCY="3") == "test --concurrency=3 --no-pub"
    assert run("test", "--concurrency=5", "x") == "test --concurrency=5 x"
    assert run("test", "-j", "2") == "test -j 2"
    assert run("analyze", "--no-pub") == "analyze --no-pub"
    assert run("pub", "get") == "pub get"


def test_run_journalise_lancement_et_fin(tmp_path, caplog):
    with patch.object(tests_runner, "_local_run", lambda *a, **k: CmdResult(0, "ok", "")), \
         caplog.at_level(logging.INFO, logger="opencode_pipeline.tests_runner"):
        tests_runner.run(["npm", "test"], cwd=tmp_path, timeout=5)
    assert "[tests] lancement : npm test" in caplog.text
    assert "[tests] terminé : npm test -> code 0" in caplog.text


# --- timeout des tests : pas de correction IA ------------------------------------------------------------

def _outcome(config, tmp_path, result):
    calls = []

    def fake_agent(*args, **kwargs):
        calls.append(args)
        return 0, ""

    outcome = autocorrect.test_with_autocorrect(
        config, "app", tmp_path, "node",
        run_tests=lambda *a, **k: result, run_agent=fake_agent, snapshot_tree=lambda p: None,
    )
    return outcome, calls


def test_timeout_des_tests_ne_lance_pas_de_correction_ia(config, tmp_path):
    config.test_fix_max_attempts = 2
    outcome, calls = _outcome(config, tmp_path, CmdResult(124, "", "[timeout dépassé]"))
    assert calls == [] and outcome.attempts == 0
    assert outcome.env_failure and "code 124" in outcome.env_failure


def test_timeout_corrige_quand_demande(config, tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOCORRECT_ON_TIMEOUT", "true")
    config.test_fix_max_attempts = 1
    results = iter([CmdResult(124, "", "t"), CmdResult(0, "ok", "")])
    calls = []

    def fake_agent(*args, **kwargs):
        calls.append(args)
        return 0, ""

    outcome = autocorrect.test_with_autocorrect(
        config, "app", tmp_path, "node",
        run_tests=lambda *a, **k: next(results), run_agent=fake_agent, snapshot_tree=lambda p: None,
    )
    assert len(calls) == 1 and outcome.attempts == 1 and outcome.result.ok


def test_echec_ordinaire_est_toujours_corrige(config, tmp_path):
    config.test_fix_max_attempts = 1
    results = iter([CmdResult(1, "", "AssertionError"), CmdResult(0, "ok", "")])
    calls = []

    def fake_agent(*args, **kwargs):
        calls.append(args)
        return 0, ""

    outcome = autocorrect.test_with_autocorrect(
        config, "app", tmp_path, "node",
        run_tests=lambda *a, **k: next(results), run_agent=fake_agent, snapshot_tree=lambda p: None,
    )
    assert len(calls) == 1 and outcome.attempts == 1


# --- agent : outils de surveillance ----------------------------------------------------------------------

def _git(path, *args):
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "T")
    (path / "a.txt").write_text("1")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "i")
    return path


def test_empreinte_change_pour_un_fichier_non_suivi_modifie_ou_supprime(tmp_path):
    repo = _repo(tmp_path / "r")
    base = server._repo_fingerprint(repo)
    assert base == server._repo_fingerprint(repo)          # stable sans changement
    (repo / "test").mkdir()
    (repo / "test" / "new_test.dart").write_text("x")      # fichier non suivi, dans un nouveau dossier
    created = server._repo_fingerprint(repo)
    assert created != base
    time.sleep(0.02)
    (repo / "test" / "new_test.dart").write_text("yy")     # même statut git, contenu modifié
    assert server._repo_fingerprint(repo) != created
    (repo / "a.txt").unlink()
    assert server._repo_fingerprint(repo) != created


def test_empreinte_ignore_les_fichiers_ignores_et_vaut_none_hors_git(tmp_path):
    repo = _repo(tmp_path / "r")
    (repo / ".gitignore").write_text("build/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "ignore")
    base = server._repo_fingerprint(repo)
    (repo / "build").mkdir()
    (repo / "build" / "out.bin").write_text("x")
    assert server._repo_fingerprint(repo) == base
    (tmp_path / "hors").mkdir()
    assert server._repo_fingerprint(tmp_path / "hors") is None


def test_tree_et_is_ai_run_et_env_float(monkeypatch):
    table = {1: (0, "init", "S", []), 2: (1, "a", "S", []), 3: (2, "b", "S", []), 4: (1, "c", "S", [])}
    assert server._tree(table, {2}) == {2, 3}
    assert server._is_ai_run(["opencode", "run", "x"]) and server._is_ai_run(["/usr/bin/opencode", "run"])
    assert not server._is_ai_run(["opencode", "debug"]) and not server._is_ai_run(["npm", "test"])
    monkeypatch.setenv("AGENT_AI_STALL_SEC", "12")
    assert server._env_float("AGENT_AI_STALL_SEC", 300) == 12
    for bad in ("abc", "-1", "nan", "inf"):
        monkeypatch.setenv("AGENT_AI_STALL_SEC", bad)
        assert server._env_float("AGENT_AI_STALL_SEC", 300) == 300


def test_chien_de_garde_flutter_tue_apres_la_limite(monkeypatch):
    snapshot = b"/opt/flutter/bin/cache/flutter_tools.snapshot"
    table = {
        10: (1, "dart", "S", [b"dart", snapshot, b"test", b"--no-pub"]),
        11: (10, "frontend_server", "S", []),
        20: (1, "dart", "S", [b"dart", snapshot, b"analyze"]),     # pas un test : jamais touché
    }
    killed = []
    clock = {"t": 1000.0}
    monkeypatch.setattr(server, "_process_table", lambda: table)
    monkeypatch.setattr(server.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(server.time, "monotonic", lambda: clock["t"])
    server._SEEN.clear()
    server._kill_stuck_flutter_tests(300)          # première observation
    clock["t"] += 200
    server._kill_stuck_flutter_tests(300)          # 200 s : sous la limite
    assert killed == []
    clock["t"] += 150
    server._kill_stuck_flutter_tests(300)          # 350 s : tué avec ses enfants, enfants d'abord
    assert killed == [11, 10]
    server._SEEN.clear()
    killed.clear()
    server._kill_stuck_flutter_tests(0)            # 0 : désactivé
    assert killed == []


def _fake_opencode(directory: Path, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "opencode"
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_garde_d_inactivite_arrete_opencode_et_dit_pourquoi(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    script = _fake_opencode(tmp_path / "bin", "import time\ntime.sleep(30)\n")
    monkeypatch.setattr(server, "HEARTBEAT_SEC", 0.1)
    monkeypatch.setenv("AGENT_AI_STALL_SEC", "0.3")
    monkeypatch.setenv("AGENT_AI_QUIET_SEC", "0.2")
    started = time.monotonic()
    result = server.execute([str(script), "run", "x"], repo, 20, {}, True)
    assert time.monotonic() - started < 10
    assert result["returncode"] != 0 and not result["timed_out"]
    assert "opencode inactif" in result["stderr"] and result["stderr"].startswith("[agent]")


def test_garde_d_inactivite_ne_tue_pas_une_conception_lecture_seule(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    script = _fake_opencode(tmp_path / "bin", f"""
        import os, time
        assert os.environ.get("PIPELINE_DESIGN_READONLY") is None
        time.sleep(0.8)  # aucun fichier ne change et aucune sortie n'est produite
    """)
    monkeypatch.setattr(server, "HEARTBEAT_SEC", 0.1)
    monkeypatch.setenv("AGENT_AI_STALL_SEC", "0.3")
    monkeypatch.setenv("AGENT_AI_QUIET_SEC", "0.2")
    result = server.execute([str(script), "run", "--model", "fake"], repo, 2,
                            {"PIPELINE_DESIGN_READONLY": "true"}, True)
    assert result["returncode"] == 0


def test_garde_d_inactivite_epargne_un_agent_qui_modifie_des_fichiers(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    script = _fake_opencode(tmp_path / "bin", f"""
        import time
        for i in range(12):
            open({str(repo)!r} + f"/f{{i}}.txt", "w").write(str(i))
            time.sleep(0.1)
    """)
    monkeypatch.setattr(server, "HEARTBEAT_SEC", 0.1)
    monkeypatch.setenv("AGENT_AI_STALL_SEC", "2")
    monkeypatch.setenv("AGENT_AI_QUIET_SEC", "0")
    result = server.execute([str(script), "run", "x"], repo, 20, {}, True)
    assert result["returncode"] == 0 and "inactif" not in result["stderr"]


def test_garde_d_inactivite_epargne_un_agent_bavard(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    script = _fake_opencode(tmp_path / "bin", """
        import sys, time
        for i in range(12):
            print("travail", i, flush=True)
            time.sleep(0.1)
    """)
    monkeypatch.setattr(server, "HEARTBEAT_SEC", 0.1)
    monkeypatch.setenv("AGENT_AI_STALL_SEC", "2")
    monkeypatch.setenv("AGENT_AI_QUIET_SEC", "0.5")    # sortie régulière : jamais « silencieux »
    result = server.execute([str(script), "run", "x"], repo, 20, {}, True)
    assert result["returncode"] == 0


def test_garde_d_inactivite_ne_concerne_que_opencode_run(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    monkeypatch.setattr(server, "HEARTBEAT_SEC", 0.1)
    monkeypatch.setenv("AGENT_AI_STALL_SEC", "0.2")
    monkeypatch.setenv("AGENT_AI_QUIET_SEC", "0")
    result = server.execute([sys.executable, "-c", "import time; time.sleep(0.8)"], repo, 20, {}, True)
    assert result["returncode"] == 0


def test_battement_journalise_et_mode_dev_montre_la_sortie(tmp_path, monkeypatch, caplog):
    from opencode_pipeline import output_redaction

    monkeypatch.setattr(server, "HEARTBEAT_SEC", 0.1)
    monkeypatch.setenv("DEV_MODE", "true")
    # Le masqueur de secrets retient les derniers octets (longueur du plus long secret de l'environnement) : sans
    # secret connu, la sortie courte de ce test est visible tout de suite, quel que soit l'environnement d'exécution.
    monkeypatch.setattr(output_redaction, "known_values", lambda *environments: ())
    code = "import time,sys; print('étape visible', flush=True); time.sleep(0.6)"
    with caplog.at_level(logging.INFO, logger=server.logger.name):
        result = server.execute([sys.executable, "-c", code], tmp_path, 20, {}, True)
    assert result["returncode"] == 0
    assert "[agent] en cours depuis" in caplog.text
    assert "[agent][DEV] dernière sortie : étape visible" in caplog.text


def test_commande_non_lancee_est_annoncee_dans_les_logs(tmp_path, caplog):
    with patch.object(server, "run_in_process_group", side_effect=OSError("cgroup absent")), \
         caplog.at_level(logging.ERROR, logger=server.logger.name):
        result = server.execute(["node", "-v"], tmp_path, 5, {}, True)
    assert result["returncode"] == 126
    assert "NON lancée (code 126)" in caplog.text

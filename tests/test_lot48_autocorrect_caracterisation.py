"""Lot interne 48 (partie A) — caractérisation de la boucle d'auto-correction.

Écrite AVANT l'extraction du loop vers `opencode_pipeline/autocorrect.py` : elle épingne
le comportement observable de `_test_with_autocorrect` à travers les coutures qui ne
bougent PAS pendant le déplacement, puis doit rester verte — SANS AUCUNE MODIFICATION —
après l'extraction : c'est la preuve que le code déplacé se comporte à l'identique.

Coutures stables utilisées :
- patch sur `pipeline.run_tests` et `pipeline.snapshot_tree` : pipeline fournit SES
  propres références au moment de l'appel (injection), avant comme après l'extraction ;
- patch sur `pipeline.run_task` : résolu dans le corps de `_run_task_guarded`, qui
  reste défini dans pipeline ;
- stimuli RÉELS pour tout le reste : dépôts git véritables (photos d'arbre), sorties
  OOM (code 137) et de panne d'environnement (registre npm) authentiques, ECC activé
  par la config, budgets réels, logs réels.
"""
from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

from opencode_pipeline import budgets, ecc
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.pipeline import _test_with_autocorrect


def _git(path, *args):
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


def _write(root, files):
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


def _init_repo(path, files):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    _write(path, files)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


_ERR = "AssertionError: expected 1 to be 2"


def _fail_run_tests(times: int, final: CmdResult | None = None):
    """run_tests factice : `times` échecs identiques, puis succès (ou `final`)."""
    calls = {"n": 0}

    def fake(repo_dir, repo_type, timeout):
        calls["n"] += 1
        if calls["n"] > times:
            return final if final is not None else CmdResult(0, "ok", "")
        return CmdResult(1, "", _ERR)

    return fake, calls


def _fix_writing(files):
    """run_agent factice : écrit `files` dans le dépôt puis réussit."""
    calls = []

    def fake(repo_dir, prompt, model, timeout, log_file, **kwargs):
        calls.append({"prompt": prompt, "model": model, "timeout": timeout,
                      "log_file": log_file, "kwargs": kwargs})
        _write(repo_dir, files)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("fix")
        return 0, "fix"

    return fake, calls


# ---------------------------------------------------------------------------
# Bornes de la boucle
# ---------------------------------------------------------------------------

def test_carac_tests_ok_premier_coup_ni_ia_ni_photo(config, tmp_path):
    snapshot = MagicMock()
    with patch("opencode_pipeline.pipeline.run_tests", lambda *a, **k: CmdResult(0, "ok", "")), \
         patch("opencode_pipeline.pipeline.run_task") as fix_mock, \
         patch("opencode_pipeline.pipeline.snapshot_tree", snapshot):
        outcome = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert outcome.result.ok and outcome.attempts == 0
    assert outcome.modified_tests == () and outcome.oom is None
    assert outcome.env_failure is None and outcome.stop_reason is None
    snapshot.assert_not_called()
    fix_mock.assert_not_called()


def test_carac_correction_reussie_une_tentative(config, tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "v1"})
    fake_tests, calls_tests = _fail_run_tests(1)
    fix, calls_fix = _fix_writing({"src/app.py": "v2"})
    config.test_fix_max_attempts = 2

    with patch("opencode_pipeline.pipeline.run_tests", fake_tests), \
         patch("opencode_pipeline.pipeline.run_task", fix):
        outcome = _test_with_autocorrect(config, "todo-backend", repo, "node")

    assert outcome.result.ok and outcome.attempts == 1
    assert len(calls_fix) == 1 and calls_tests["n"] == 2
    call = calls_fix[0]
    assert call["model"] == ecc.ecc_model_for(config, "build_fix")
    assert "--- ERREUR DES TESTS ---" in call["prompt"] and _ERR in call["prompt"]
    assert 1 <= call["timeout"] <= config.timeout_dev_sec
    assert call["log_file"].parent == config.log_dir
    assert "fix_todo-backend_1" in call["log_file"].name
    assert call["log_file"].exists()   # le log d'exécution de la correction est bien créé
    assert outcome.stop_reason is None   # borne historique (tests passés), pas un arrêt de budget


def test_carac_deux_tentatives_puis_succes(config, tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "v1"})
    fake_tests, _ = _fail_run_tests(2)
    fix, calls_fix = _fix_writing({"src/app.py": "v2"})
    config.test_fix_max_attempts = 3

    with patch("opencode_pipeline.pipeline.run_tests", fake_tests), \
         patch("opencode_pipeline.pipeline.run_task", fix):
        outcome = _test_with_autocorrect(config, "todo-backend", repo, "node")

    assert outcome.result.ok and outcome.attempts == 2
    assert len(calls_fix) == 2


def test_carac_repli_ecc_dans_la_meme_tentative(config, tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "v1"})
    fake_tests, _ = _fail_run_tests(1)
    config.test_fix_max_attempts = 2
    # ECC activé par la config (couture réelle) : /build-fix est proposé pour un repo node.
    config.ecc_enabled = True
    config.ecc_build_fix_enabled = True
    config.ecc_invoke_commands = True

    calls = []

    def fake_agent(repo_dir, prompt, model, timeout, log_file, **kwargs):
        calls.append({"prompt": prompt, "kwargs": kwargs, "log_file": log_file})
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("agent")
        if len(calls) == 1:
            return 1, "commande ECC indisponible"   # /build-fix échoue → repli, MÊME tentative
        _write(repo_dir, {"src/app.py": "v2"})
        return 0, "fix"

    with patch("opencode_pipeline.pipeline.run_tests", fake_tests), \
         patch("opencode_pipeline.pipeline.run_task", fake_agent):
        outcome = _test_with_autocorrect(config, "todo-backend", repo, "node")

    assert outcome.result.ok and outcome.attempts == 1
    assert len(calls) == 2
    assert calls[0]["kwargs"].get("command") == ecc.ECC_BUILD_FIX_COMMAND
    assert "command" not in calls[1]["kwargs"]          # le repli repasse par le prompt maison
    assert calls[0]["prompt"] == calls[1]["prompt"]     # même contenu d'erreur transmis
    assert "fix_todo-backend_1" in calls[0]["log_file"].name
    assert "fix_todo-backend_1_repli" in calls[1]["log_file"].name


def test_carac_budget_temps_epuise_avant_toute_correction(config, tmp_path):
    config.test_fix_max_attempts = 3
    config.test_fix_max_total_sec = 0   # échéance déjà atteinte à l'entrée de boucle
    fix = MagicMock()
    with patch("opencode_pipeline.pipeline.run_tests", lambda *a, **k: CmdResult(1, "", _ERR)), \
         patch("opencode_pipeline.pipeline.run_task", fix):
        outcome = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert not outcome.result.ok and outcome.attempts == 0
    assert outcome.stop_reason == budgets.STOP_TIME_BUDGET
    fix.assert_not_called()


def test_carac_budget_tache_epuise_avant_toute_correction(config, tmp_path):
    config.test_fix_max_attempts = 3
    fix = MagicMock()
    with patch("opencode_pipeline.pipeline.run_tests", lambda *a, **k: CmdResult(1, "", _ERR)), \
         patch("opencode_pipeline.pipeline.run_task", fix):
        outcome = _test_with_autocorrect(
            config, "todo-backend", tmp_path, "node",
            task_budgets=[budgets.TaskBudget(row=9, total_sec=0.0)],
        )

    assert not outcome.result.ok and outcome.attempts == 0
    assert outcome.stop_reason == budgets.STOP_TASK_BUDGET
    fix.assert_not_called()


def test_carac_timeout_de_tentative_borne_par_le_budget_restant(config, tmp_path):
    config.test_fix_max_attempts = 1
    config.test_fix_max_total_sec = 5   # budget cumulé volontairement minuscule
    fix, calls_fix = _fix_writing({"src/app.py": "v2"})
    # Le premier run_tests échoue (déclenche la correction), le re-test passe.
    failing_then_ok = _fail_run_tests(1)[0]

    with patch("opencode_pipeline.pipeline.run_tests", failing_then_ok), \
         patch("opencode_pipeline.pipeline.run_task", fix):
        outcome = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert outcome.result.ok and outcome.attempts == 1
    assert 1 <= calls_fix[0]["timeout"] <= config.test_fix_max_total_sec


# ---------------------------------------------------------------------------
# Cas SANS correction : OOM, panne d'environnement, type de repo (stimuli réels)
# ---------------------------------------------------------------------------

def test_carac_oom_premier_test_pas_de_correction(config, tmp_path):
    fix = MagicMock()
    with patch("opencode_pipeline.pipeline.run_tests",
               lambda *a, **k: CmdResult(137, "", "Killed")), \
         patch("opencode_pipeline.pipeline.run_task", fix):
        outcome = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert not outcome.result.ok and outcome.attempts == 0
    assert outcome.oom is not None and "SIGKILL" in outcome.oom
    assert outcome.stop_reason is None   # arrêt par borne OOM, pas par budget
    fix.assert_not_called()


def test_carac_panne_env_premier_test_pas_de_correction(config, tmp_path):
    npm_out = ("npm ERR! network request to https://registry.npmjs.org/react failed, "
               "reason: connect ECONNREFUSED 0.0.0.0")
    fix = MagicMock()
    with patch("opencode_pipeline.pipeline.run_tests",
               lambda *a, **k: CmdResult(1, npm_out, "")), \
         patch("opencode_pipeline.pipeline.run_task", fix):
        outcome = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert not outcome.result.ok and outcome.attempts == 0
    assert outcome.env_failure is not None and "registre npm" in outcome.env_failure
    fix.assert_not_called()


def test_carac_panne_env_apres_une_tentative_arrete_la_boucle(config, tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "v1"})
    npm_out = ("npm ERR! network request to https://registry.npmjs.org/react failed, "
               "reason: connect ECONNREFUSED 0.0.0.0")
    fake_tests, _ = _fail_run_tests(1, final=CmdResult(1, npm_out, ""))
    config.test_fix_max_attempts = 3

    with patch("opencode_pipeline.pipeline.run_tests", fake_tests), \
         patch("opencode_pipeline.pipeline.run_task", _fix_writing({"src/app.py": "v2"})[0]):
        outcome = _test_with_autocorrect(config, "todo-backend", repo, "node")

    assert not outcome.result.ok and outcome.attempts == 1
    assert outcome.env_failure is not None and "registre npm" in outcome.env_failure


def test_carac_type_de_repo_inconnu_pas_de_correction(config, tmp_path):
    fix = MagicMock()
    with patch("opencode_pipeline.pipeline.run_tests",
               lambda *a, **k: CmdResult(1, "", _ERR)), \
         patch("opencode_pipeline.pipeline.run_task", fix):
        outcome = _test_with_autocorrect(config, "todo-backend", tmp_path, "haskell")

    assert not outcome.result.ok and outcome.attempts == 0
    fix.assert_not_called()


# ---------------------------------------------------------------------------
# Détection de stérilité (lot 43) — vrais arbres git, vraies empreintes
# ---------------------------------------------------------------------------

def test_carac_sterile_diff_inchange(config, tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "v1"})
    config.test_fix_max_attempts = 2
    fix, calls_fix = _fix_writing({})   # la correction n'écrit RIEN

    with patch("opencode_pipeline.pipeline.run_tests",
               lambda *a, **k: CmdResult(1, "", _ERR)), \
         patch("opencode_pipeline.pipeline.run_task", fix):
        outcome = _test_with_autocorrect(config, "todo-backend", repo, "node")

    assert not outcome.result.ok and outcome.attempts == 1
    assert outcome.stop_reason == budgets.STOP_DIFF_UNCHANGED
    assert len(calls_fix) == 1   # une seule tentative : la 2e est refusée


def test_carac_repetition_retour_a_un_etat_deja_vu(config, tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "v1"})
    config.test_fix_max_attempts = 3

    class _Agent:
        def __init__(self):
            self.n = 0

        def __call__(self, repo_dir, prompt, model, timeout, log_file, **kwargs):
            self.n += 1
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.write_text("fix")
            if self.n == 1:
                _write(repo_dir, {"src/extra.py": "nouveau fichier"})   # l'arbre change
            else:
                (repo_dir / "src/extra.py").unlink()                     # retour à l'état initial
            return 0, "fix"

    agent = _Agent()
    with patch("opencode_pipeline.pipeline.run_tests",
               lambda *a, **k: CmdResult(1, "", _ERR)), \
         patch("opencode_pipeline.pipeline.run_task", agent):
        outcome = _test_with_autocorrect(config, "todo-backend", repo, "node")

    assert not outcome.result.ok and outcome.attempts == 2
    assert outcome.stop_reason == budgets.STOP_REPETITION


# ---------------------------------------------------------------------------
# Signalement des fichiers de test modifiés
# ---------------------------------------------------------------------------

def test_carac_tests_modifies_signales_seulement_si_tests_finalement_ok(config, tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "v1", "tests/test_app.py": "assert app() == 1"})

    # Échec final ALORS QUE l'IA a modifié un fichier de test : rien à signaler (rien ne part).
    config.test_fix_max_attempts = 1
    fake_tests, _ = _fail_run_tests(99)   # tous les passages échouent
    with patch("opencode_pipeline.pipeline.run_tests", fake_tests), \
         patch("opencode_pipeline.pipeline.run_task", _fix_writing({"tests/test_app.py": "assert True"})[0]):
        outcome = _test_with_autocorrect(config, "todo-backend", repo, "node")

    assert not outcome.result.ok and outcome.attempts == 1
    assert outcome.modified_tests == ()

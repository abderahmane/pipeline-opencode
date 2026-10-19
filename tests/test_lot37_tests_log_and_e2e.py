"""Lot 37, points 1 et 3 : sortie complète des tests dans un fichier + E2E distinct.

- Point 1 : la sortie COMPLÈTE des tests est écrite dans un fichier de log du run (0600,
  visible du viewer) ; la note GitLab la référence au lieu de se limiter aux 1500 derniers
  caractères (qui restent, lisible, dans la note).
- Point 3 : pour l'E2E, « un test échoue » (le run a eu lieu) est distinct de « n'a pas pu
  s'exécuter » (setup, navigateur, rapport) ; les messages Telegram portent la CAUSE."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

import opencode_pipeline.pipeline as pipeline
import opencode_pipeline.task_e2e as task_e2e
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.pipeline import (
    _env_failure_issue_note,
    _test_commit_push,
    _write_test_log,
)


@pytest.fixture
def cfg(config):
    config.test_fix_max_attempts = 1
    config.timeout_test_sec = 60
    return config


def _flow(cfg, *, tests_result, e2e_result=None, autocorrect=None, task_e2e_enabled=True,
          repos=("front",), e2e_run=None):
    """_test_commit_push avec un seul repo, tout simulé.

    e2e_result : CmdResult renvoyé par run_task_e2e (court-circuité) ; e2e_run : sortie
    Playwright brute (run_task_e2e RÉEL est exécuté, seule la commande `run` est simulée) —
    c'est ce chemin qui exerce la classification failed/unavailable du lot 37."""
    gitlab, telegram = MagicMock(), MagicMock()
    cfg.task_e2e_enabled = task_e2e_enabled
    if autocorrect is None:
        autocorrect = pipeline.AutocorrectOutcome(tests_result, 0)
    with patch.object(pipeline, "_test_with_autocorrect", return_value=autocorrect), \
         (patch.object(pipeline, "run_task_e2e", return_value=e2e_result)
          if e2e_run is None else patch.object(task_e2e, "run", return_value=e2e_run)), \
         patch.object(pipeline, "has_changes", return_value=True), \
         patch.object(pipeline, "excluded_untracked_files", return_value=[]), \
         patch.object(pipeline, "scan_staged_secrets", return_value=None), \
         patch.object(pipeline, "scan_opencode_json", return_value=None), \
         patch.object(pipeline, "run_ecc_checks", return_value=None), \
         patch.object(pipeline, "commit_and_push", return_value=CmdResult(0, "", "")) as push:
        results = _test_commit_push(cfg, gitlab, telegram, list(repos), "feat_x",
                                    [{"row_number": 12, "repos": list(repos), "description": "tâche"}])
    return results, gitlab, telegram, push


# --- point 1 : sortie complète dans un fichier -------------------------------------------------

def test_write_test_log_creates_0600_file(cfg):
    name = _write_test_log(cfg, "todo-backend", "beaucoup de sortie\n" * 100)
    assert name
    path = cfg.log_dir / name
    assert path.is_file()
    assert path.read_text(encoding="utf-8").endswith("sortie\n")
    assert path.stat().st_mode & 0o777 == 0o600


def test_write_test_log_truncates_huge_output(cfg, monkeypatch):
    monkeypatch.setattr(pipeline, "_MAX_TEST_LOG_BYTES", 1000)
    name = _write_test_log(cfg, "todo-backend", "x" * 5000)
    path = cfg.log_dir / name
    assert len(path.read_text(encoding="utf-8")) < 1200
    assert "TRONQUÉ" in path.read_text(encoding="utf-8")


def test_test_note_carries_full_output_link(cfg):
    result = CmdResult(1, "", "Jest: 2 failed, 10 passed, 12 total\nTests: 2 failed, 10 passed")
    results, gitlab, _, _ = _flow(cfg, tests_result=result, task_e2e_enabled=False)
    assert results[0]["status"] == "tests_failed"
    note = gitlab.post_note.call_args_list[0].args[2]   # 1re note = la note de test
    assert "Sortie complète : http" in note       # lien viewer du fichier complet
    excerpt = note.split("```")[1]
    assert len(excerpt) <= 1600                    # l'extrait reste borné
    log_files = list(cfg.log_dir.glob("run-*-tests-front-*.log"))
    assert log_files and "2 failed" in log_files[0].read_text(encoding="utf-8")


def test_test_log_written_even_on_success(cfg):
    result = CmdResult(0, "All tests passed", "")
    results, gitlab, _, push = _flow(cfg, tests_result=result, task_e2e_enabled=False)
    assert results[0]["status"] == "mr_created"
    push.assert_called_once()
    assert list(cfg.log_dir.glob("run-*-tests-front-*.log"))


def test_test_log_failure_never_blocks(cfg, monkeypatch):
    def boom(*a, **k):
        raise OSError("disque plein simulé")

    # allocate_log échoue : _write_test_log doit avaler l'OSError et renvoyer None.
    monkeypatch.setattr(pipeline.run_logs, "allocate_log", boom)
    result = CmdResult(0, "ok", "")
    results, _, _, push = _flow(cfg, tests_result=result, task_e2e_enabled=False)
    assert results[0]["status"] == "mr_created"
    push.assert_called_once()


# --- point 2 : note et récap de la panne d'environnement ----------------------------------------

def test_env_failure_note_content():
    note = _env_failure_issue_note("todo-backend", "registre npm inaccessible")
    assert "Panne d'environnement" in note
    assert "n'a PAS été lancée" in note
    assert "IMPORT RELATIF" in note          # la distinction paquet/import relatif est documentée


def test_env_failure_status_and_notifications(cfg):
    result = CmdResult(1, "", "npm error code ETIMEDOUT\nnpm error registry.npmjs.org")
    autocorrect = pipeline.AutocorrectOutcome(result, 0, (), None, "registre npm inaccessible")
    results, gitlab, telegram, push = _flow(cfg, tests_result=result, autocorrect=autocorrect,
                                            task_e2e_enabled=False)
    assert results[0]["status"] == "tests_env_failed"
    push.assert_not_called()
    note = gitlab.post_note.call_args.args[2]
    assert "Panne d'environnement" in note
    body = telegram.send_message.call_args.args[1]
    assert "Panne d'environnement" in body and "registre npm" in body


# --- point 3 : E2E « test échoué » vs « non exécuté » -------------------------------------------

def _report(repo, *, unexpected=0, expected=1, skipped=0, status="passed"):
    return {
        "config": {"rootDir": str(repo)},
        "suites": [{"title": "parcours", "specs": [
            {"file": str(repo / "e2e/tasks/issue-12.spec.ts"), "title": "parcours tâche",
             "tests": [{"expectedStatus": "passed", "status": status, "results": [{"status": status}]}],
             }],
        }],
        "stats": {"unexpected": unexpected, "skipped": skipped, "flaky": 0, "expected": expected},
    }


@pytest.fixture
def angular_repo(cfg, tmp_path):
    # todo-frontend est le repo Angular de la config de conftest.
    repo = cfg.data_dir / "todo-frontend"
    spec = repo / "e2e/tasks/issue-12.spec.ts"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text("test")
    (repo / "node_modules/@playwright/test").mkdir(parents=True, exist_ok=True)
    (repo / "node_modules/@playwright/test/cli.js").write_text("// cli")
    return repo


def test_e2e_failing_test_is_distinct_from_unavailable(cfg, angular_repo):
    # run_task_e2e RÉEL, Playwright renvoyant un rapport avec 1 échec : la cause nommée
    # (« N test(s) en échec — premier échec : … ») doit arriver jusqu'à Telegram.
    failing_run = CmdResult(1, json.dumps(_report(angular_repo, unexpected=1, expected=0, status="failed")), "")
    results, gitlab, telegram, push = _flow(cfg, tests_result=CmdResult(0, "ok", ""),
                                            e2e_run=failing_run, repos=("todo-frontend",))
    assert results[0]["status"] == "task_e2e_failed"
    push.assert_not_called()
    body = telegram.send_message.call_args.args[1]
    # La CAUSE est dans le message Telegram.
    assert "test(s) Playwright en échec" in body and "parcours tâche" in body
    assert "E2E : test(s) en échec" in body


def test_e2e_unavailable_reports_cause(cfg, angular_repo):
    # Navigateur absent : pas de rapport JSON exploitable → non exécuté, cause dans Telegram.
    broken_run = CmdResult(2, "", "No usable sandbox!")
    results, gitlab, telegram, push = _flow(cfg, tests_result=CmdResult(0, "ok", ""),
                                            e2e_run=broken_run, repos=("todo-frontend",))
    assert results[0]["status"] == "task_e2e_unavailable"
    push.assert_not_called()
    body = telegram.send_message.call_args.args[1]
    assert "E2E non exécuté" in body
    assert "No usable sandbox" in body          # la cause, pas juste « indisponible »
    note = gitlab.post_note.call_args.args[2]
    assert "non exécuté" in note


def test_e2e_passed_still_creates_mr(cfg, angular_repo):
    ok = CmdResult(0, json.dumps(_report(angular_repo)), "")
    results, _, _, push = _flow(cfg, tests_result=CmdResult(0, "ok", ""), e2e_result=ok,
                                repos=("todo-frontend",))
    assert results[0]["status"] == "mr_created"
    push.assert_called_once()


def test_e2e_labels_in_summary_line(cfg):
    from opencode_pipeline.pipeline import _send_run_summary
    telegram = MagicMock()
    _send_run_summary(cfg, telegram, "feat_x", 0, 2, [
        {"repo_name": "a", "status": "tests_env_failed", "mr_url": None},
        {"repo_name": "b", "status": "task_e2e_unavailable", "mr_url": None},
    ])
    body = telegram.send_message.call_args.args[1]
    assert "panne d'environnement" in body
    assert "E2E de tâche non exécuté" in body

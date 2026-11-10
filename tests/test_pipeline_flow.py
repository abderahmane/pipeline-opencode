"""Tests de caractérisation du flux principal de opencode_pipeline.pipeline.

Ces tests figent le comportement ACTUEL de _run_tasks, _test_commit_push et
run_pipeline (le cœur du projet, jusque-là sans aucun test) pour qu'on puisse
ensuite le faire évoluer sans rien casser sans le voir.

Tout ce qui touche au réseau ou à l'IA est remplacé par des doubles qui
enregistrent leurs appels (FakeGitLab, FakeTelegram) ; git, lui, n'est jamais
appelé ici (create_or_checkout_branch, commit_and_push... sont patchés).
Le comportement réel de git est couvert dans test_git_ops.py.

Les tests marqués "COMPORTEMENT ACTUEL" documentent un comportement qu'on a
l'intention de changer : ils sont là pour que le changement soit explicite.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from opencode_pipeline import history
from opencode_pipeline.autocorrect_guard import ChangedTestFile
from opencode_pipeline.ecc import EccOutcome
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.pipeline import (
    AutocorrectOutcome,
    _run_tasks,
    _send_run_summary,
    _test_commit_push,
    _test_with_autocorrect,
    filter_allowed_tasks,
    run_pipeline,
)

# ---------------------------------------------------------------------------
# Doubles de test
# ---------------------------------------------------------------------------

class FakeGitLab:
    """Enregistre les appels au lieu de contacter GitLab."""

    def __init__(self, issues=None, mr_error=None, orphans=None, orphans_error=None):
        self.issues = issues or []
        self.mr_error = mr_error
        self.orphans = orphans or []            # issues renvoyées pour status::in_progress
        self.orphans_error = orphans_error
        self.orphan_calls: list[tuple] = []     # (label, updated_before)
        self.statuses: list[tuple] = []   # (iid, label ajouté, labels retirés)
        self.notes: list[tuple] = []      # (iid, texte)
        self.mrs: list[dict] = []
        self.label_events: dict = {}      # lot 17 : iid -> resource_label_events
        self.system_notes: dict = {}      # lot 17 : iid -> notes système

    def list_todo_issues(self, project):
        return self.issues

    def get_issue(self, project, iid):
        return None

    def list_issues_by_label(self, project, label, updated_before=None):
        self.orphan_calls.append((label, updated_before))
        if self.orphans_error:
            raise self.orphans_error
        return self.orphans

    def list_label_events(self, project, iid):
        return self.label_events.get(iid, [])

    def list_system_notes(self, project, iid):
        return self.system_notes.get(iid, [])

    def current_username(self):
        return "pipeline-bot"

    def set_status(self, project, iid, add_label, remove_labels):
        self.statuses.append((iid, add_label, list(remove_labels)))

    def set_status_confirmed(self, project, iid, add_label, remove_labels, expected_text_fingerprint=None):
        self.set_status(project, iid, add_label, remove_labels)

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))

    def create_merge_request(self, project, source_branch, target_branch, title, description, draft):
        if self.mr_error:
            raise self.mr_error
        mr = {
            "project": project, "source": source_branch, "target": target_branch,
            "title": title, "description": description, "draft": draft,
            "web_url": f"https://gitlab.example/{project}/-/merge_requests/{len(self.mrs) + 1}",
        }
        self.mrs.append(mr)
        return mr

    def statuses_of(self, iid):
        return [s[1] for s in self.statuses if s[0] == iid]


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []
        self.suppressed_count = 0

    def send_message(self, chat_id, text, parse_mode="Markdown", bypass_rate_limit=False):
        self.messages.append(text)
        return True

    def sent(self, fragment: str) -> bool:
        return any(fragment in m for m in self.messages)


def _task(row, repo="todo-backend", description="Ajouter un truc", prompt="Fais le truc", groupe=""):
    return {"row_number": row, "Repo": repo, "Groupe": groupe, "Description": description, "Prompt": prompt}


def _desc(row, repos=("todo-backend",), description="Ajouter un truc"):
    return {"row_number": row, "repos": list(repos), "description": description}


OK = CmdResult(0, "", "")


# ---------------------------------------------------------------------------
# _run_tasks
# ---------------------------------------------------------------------------

def test_run_tasks_success_sets_in_progress_and_leaves_to_test_to_publish(config):
    """Lot 71 : _run_tasks pose in_progress et réussit la tâche ; le label
    status::to_test n'est posé qu'APRÈS la publication (_confirm_to_test_after_publish) —
    une interruption entre les deux laisse l'issue en in_progress, récupérable."""
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch("opencode_pipeline.pipeline.run_task", return_value=(0, "ok")) as run_task:
        repos, results = _run_tasks(config, gitlab, telegram, [_task(1)], ["todo-backend"], "feat_x")

    assert gitlab.statuses_of(1) == ["status::in_progress"]
    assert repos == ["todo-backend"]
    assert [(r["row_number"], r["success"]) for r in results] == [(1, True)]
    assert run_task.call_args.args[0] == config.data_dir / "todo-backend"
    assert run_task.call_args.args[1] == "Fais le truc"
    assert telegram.messages == []


def test_run_tasks_failure_marks_error_posts_note_and_drops_repo(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch("opencode_pipeline.pipeline.run_task", return_value=(1, "boom : cause de l'échec")):
        repos, results = _run_tasks(config, gitlab, telegram, [_task(1)], ["todo-backend"], "feat_x")

    assert gitlab.statuses_of(1)[-1] == "status::error"
    assert any(iid == 1 and "boom : cause de l'échec" in body for iid, body in gitlab.notes)
    assert telegram.sent("Tâche en erreur")
    assert repos == []
    assert [(r["row_number"], r["success"]) for r in results] == [(1, False)]


def test_run_tasks_unknown_repo_fails_without_calling_the_ai(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch("opencode_pipeline.pipeline.run_task") as run_task:
        repos, results = _run_tasks(config, gitlab, telegram, [_task(1, repo="repo-inconnu")], [], "feat_x")

    run_task.assert_not_called()
    assert gitlab.statuses_of(1) == ["status::error"]
    assert results[0]["success"] is False


def test_run_tasks_empty_repo_label_fails_without_calling_the_ai(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch("opencode_pipeline.pipeline.run_task") as run_task:
        _, results = _run_tasks(config, gitlab, telegram, [_task(1, repo="")], [], "feat_x")

    run_task.assert_not_called()
    assert gitlab.statuses_of(1) == ["status::error"]
    assert results[0]["success"] is False


def test_run_tasks_failure_on_one_repo_does_not_stop_other_repos(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    batch = [_task(1, repo="todo-backend"), _task(2, repo="todo-frontend")]
    outcomes = iter([(1, "échec backend"), (0, "ok frontend")])
    with patch("opencode_pipeline.pipeline.run_task", side_effect=lambda *a, **k: next(outcomes)):
        repos, results = _run_tasks(config, gitlab, telegram, batch, ["todo-backend", "todo-frontend"], "feat_x")

    assert repos == ["todo-frontend"]
    assert [(r["row_number"], r["success"]) for r in results] == [(1, False), (2, True)]


def test_run_tasks_multi_repo_task_runs_the_ai_in_each_repo(config):
    """Option b (lot 6) : l'IA tourne dans CHAQUE repo de la tâche, prompt recadré, un log par repo."""
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch("opencode_pipeline.pipeline.run_task", return_value=(0, "ok")) as run_task:
        repos, results = _run_tasks(
            config, gitlab, telegram, [_task(1, repo="todo-backend,todo-frontend")],
            ["todo-backend", "todo-frontend"], "feat_x",
        )
    calls = run_task.call_args_list
    assert [c.args[0] for c in calls] == [config.data_dir / "todo-backend", config.data_dir / "todo-frontend"]
    assert "« todo-backend »" in calls[0].args[1] and "Fais le truc" in calls[0].args[1]
    assert "« todo-frontend »" in calls[1].args[1]
    assert calls[0].args[4] != calls[1].args[4]  # un fichier de log par repo
    assert repos == ["todo-backend", "todo-frontend"]
    assert gitlab.statuses_of(1)[-1] == "status::in_progress"   # lot 71 : to_test après publication
    assert [(r["row_number"], r["success"]) for r in results] == [(1, True)]


def test_run_tasks_multi_repo_failure_in_one_repo_fails_the_whole_task(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    outcomes = iter([(0, "ok"), (1, "boom front")])
    with patch("opencode_pipeline.pipeline.run_task", side_effect=lambda *a, **k: next(outcomes)) as run_task:
        repos, results = _run_tasks(
            config, gitlab, telegram, [_task(1, repo="todo-backend,todo-frontend")],
            ["todo-backend", "todo-frontend"], "feat_x",
        )
    assert run_task.call_count == 2
    assert repos == []  # pas de MR partielle
    assert [(r["row_number"], r["success"]) for r in results] == [(1, False)]
    assert gitlab.statuses_of(1)[-1] == "status::error"
    assert any("todo-frontend" in body for _, body in gitlab.notes)


def test_run_tasks_multi_repo_stops_at_the_first_failing_repo(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch("opencode_pipeline.pipeline.run_task", return_value=(1, "boom")) as run_task:
        _run_tasks(
            config, gitlab, telegram, [_task(1, repo="todo-backend,todo-frontend")],
            ["todo-backend", "todo-frontend"], "feat_x",
        )
    assert run_task.call_count == 1  # le frontend n'est pas lancé pour rien


def test_run_tasks_failure_discards_the_repo_and_moves_successful_siblings_to_error(config):
    """Si une tâche échoue, le repo entier est écarté (rien n'est testé/poussé).
    Une tâche du même repo qui avait réussi plus tôt ne doit PAS rester en
    status::to_test : elle passe en error avec une note qui explique pourquoi."""
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    batch = [_task(1), _task(2)]
    outcomes = iter([(0, "ok"), (1, "échec")])
    with patch("opencode_pipeline.pipeline.run_task", side_effect=lambda *a, **k: next(outcomes)):
        repos, results = _run_tasks(config, gitlab, telegram, batch, ["todo-backend"], "feat_x")

    assert repos == []
    assert [(r["row_number"], r["success"]) for r in results] == [(1, False), (2, False)]
    assert gitlab.statuses_of(2)[-1] == "status::error"
    # Lot 71 : le to_test n'est plus posé à l'avance — le frère passe directement
    # de in_progress à error quand le repo est écarté.
    assert gitlab.statuses_of(1) == ["status::in_progress", "status::error"]
    sibling_note = next(body for iid, body in gitlab.notes if iid == 1)
    assert "Tâche écartée" in sibling_note and "#2" in sibling_note
    assert len(telegram.messages) == 1  # seule la tâche réellement en échec est notifiée


def test_run_tasks_unexpected_exception_marks_the_task_in_error_and_continues(config):
    """Une exception inattendue de run_task (ex. E2BIG : prompt trop long) ne doit
    ni laisser la tâche en in_progress ni bloquer le reste du lot."""
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    batch = [_task(1, repo="todo-backend"), _task(2, repo="todo-frontend")]
    effects = iter([OSError("Argument list too long"), (0, "ok")])

    def fake_run_task(*a, **k):
        effect = next(effects)
        if isinstance(effect, Exception):
            raise effect
        return effect

    with patch("opencode_pipeline.pipeline.run_task", side_effect=fake_run_task):
        repos, results = _run_tasks(config, gitlab, telegram, batch, ["todo-backend", "todo-frontend"], "feat_x")

    assert gitlab.statuses_of(1)[-1] == "status::error"
    note = next(body for iid, body in gitlab.notes if iid == 1)
    assert "OSError" in note and "Argument list too long" in note
    assert [(r["row_number"], r["success"]) for r in results] == [(1, False), (2, True)]
    assert repos == ["todo-frontend"]


def test_run_tasks_interruption_hands_the_task_back_to_todo(config):
    """docker stop / Ctrl-C pendant une tâche : elle n'a pas échoué, donc elle
    repasse en status::todo (et l'interruption continue de remonter)."""
    for interruption in (SystemExit(143), KeyboardInterrupt()):
        gitlab, telegram = FakeGitLab(), FakeTelegram()
        with patch("opencode_pipeline.pipeline.run_task", side_effect=interruption):
            with pytest.raises(type(interruption)):
                _run_tasks(config, gitlab, telegram, [_task(1)], ["todo-backend"], "feat_x")
        assert gitlab.statuses_of(1) == ["status::in_progress", "status::todo"], type(interruption).__name__
        assert telegram.messages == []  # une interruption n'est pas une erreur de tâche


def test_run_tasks_does_not_launch_the_ai_for_a_repo_already_dropped(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    batch = [_task(1), _task(2)]
    with patch("opencode_pipeline.pipeline.run_task", return_value=(1, "échec")) as run_task:
        repos, results = _run_tasks(config, gitlab, telegram, batch, ["todo-backend"], "feat_x")

    assert run_task.call_count == 1  # la tâche 2 n'a pas brûlé 30 min d'IA pour rien
    assert gitlab.statuses_of(2) == ["status::error"]
    assert "#1" in next(body for iid, body in gitlab.notes if iid == 2)
    assert [(r["row_number"], r["success"]) for r in results] == [(1, False), (2, False)]


def test_run_tasks_does_not_launch_the_ai_when_branch_creation_failed_on_its_repo(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    batch = [_task(1, repo="todo-backend"), _task(2, repo="todo-frontend")]
    with patch("opencode_pipeline.pipeline.run_task", return_value=(0, "ok")) as run_task:
        # la branche n'a pu être créée que sur le frontend
        repos, results = _run_tasks(config, gitlab, telegram, batch, ["todo-frontend"], "feat_x")

    assert run_task.call_count == 1
    assert run_task.call_args.args[0] == config.data_dir / "todo-frontend"
    assert gitlab.statuses_of(1) == ["status::error"]
    assert "préparation de la branche" in next(body for iid, body in gitlab.notes if iid == 1)
    assert [(r["row_number"], r["success"]) for r in results] == [(1, False), (2, True)]
    assert repos == ["todo-frontend"]


def test_run_tasks_sibling_task_on_another_repo_is_not_discarded(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    batch = [_task(1, repo="todo-backend"), _task(2, repo="todo-frontend")]
    outcomes = iter([(0, "ok"), (1, "échec")])
    with patch("opencode_pipeline.pipeline.run_task", side_effect=lambda *a, **k: next(outcomes)):
        repos, results = _run_tasks(config, gitlab, telegram, batch, ["todo-backend", "todo-frontend"], "feat_x")

    assert repos == ["todo-backend"]
    assert gitlab.statuses_of(1) == ["status::in_progress"]   # lot 71 : to_test après publication
    assert [(r["row_number"], r["success"]) for r in results] == [(1, True), (2, False)]


def test_run_tasks_multi_repo_task_is_discarded_when_one_repo_is_lost(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    batch = [_task(1, repo="todo-backend,todo-frontend"), _task(2, repo="todo-frontend")]
    outcomes = iter([(0, "ok"), (0, "ok"), (1, "échec")])  # tâche 1 : backend puis frontend
    with patch("opencode_pipeline.pipeline.run_task", side_effect=lambda *a, **k: next(outcomes)):
        repos, results = _run_tasks(config, gitlab, telegram, batch, ["todo-backend", "todo-frontend"], "feat_x")

    assert repos == []  # jamais de livraison d'un sous-ensemble de tâche
    assert gitlab.statuses_of(1)[-1] == "status::error"
    assert [(r["row_number"], r["success"]) for r in results] == [(1, False), (2, False)]


# ---------------------------------------------------------------------------
# _test_commit_push
# ---------------------------------------------------------------------------

_UNSET = object()


def _run_commit_push(config, gitlab, telegram, repos, descriptions, *, tests=None, changes=True,
                     push=OK, ecc=_UNSET, baselines=None, fix=(0, "corrigé")):
    """Exécute _test_commit_push avec tests/has_changes/commit_and_push simulés.
    `tests` : liste de (CmdResult, nb_tentatives[, fichiers de test modifiés]) consommée repo par repo.
    `ecc` : si fourni, valeur de retour simulée de run_ecc_checks (sinon la vraie fonction
    s'exécute : désactivée par défaut, elle retourne None).
    `baselines` (lot 40) : état de départ par repo, transmis à _test_commit_push (None : appel
    hors pipeline, la politique de contenu n'est pas évaluée). Si `push` est une EXCEPTION,
    commit_and_push la lève (PublicationMismatch...) au lieu de la retourner."""
    import contextlib

    tests = iter(tests or [(CmdResult(0, "tests ok", ""), 0)] * len(repos))
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch("opencode_pipeline.pipeline._test_with_autocorrect", side_effect=lambda *a, **k: AutocorrectOutcome(*next(tests))))
        stack.enter_context(patch("opencode_pipeline.pipeline.has_changes", return_value=changes))
        stack.enter_context(patch("opencode_pipeline.pipeline.excluded_untracked_files", return_value=[]))
        if isinstance(push, BaseException):
            commit = stack.enter_context(patch("opencode_pipeline.pipeline.commit_and_push", side_effect=push))
        else:
            commit = stack.enter_context(patch("opencode_pipeline.pipeline.commit_and_push", return_value=push))
        if ecc is _UNSET:
            commit.ecc_mock = None
        elif isinstance(ecc, list):   # réponses successives (une correction relance la chaîne)
            commit.ecc_mock = stack.enter_context(patch("opencode_pipeline.pipeline.run_ecc_checks", side_effect=ecc))
        else:
            commit.ecc_mock = stack.enter_context(patch("opencode_pipeline.pipeline.run_ecc_checks", return_value=ecc))
        commit.agent_mock = stack.enter_context(
            patch("opencode_pipeline.pipeline._run_task_guarded", return_value=fix))
        results = _test_commit_push(config, gitlab, telegram, repos, "feat_x", descriptions,
                                    baselines=baselines)
    return results, commit


def test_commit_push_full_success_creates_mr(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1, description="Ajouter ping")])

    assert [(r["repo_name"], r["status"]) for r in results] == [("todo-backend", "mr_created")]
    assert results[0]["mr_url"] == gitlab.mrs[0]["web_url"]
    mr = gitlab.mrs[0]
    assert mr["project"] == "abdasidi/todo-backend"
    assert (mr["source"], mr["target"]) == ("feat_x", "main")
    assert mr["title"] == f"{config.mr_draft_prefix}Auto: todo-backend - feat_x"
    assert mr["draft"] is config.mr_draft
    assert "- Ajouter ping" in mr["description"]
    assert commit.call_args.args[2] == "Ajouter ping"  # message de commit = description de la tâche
    assert commit.call_args.kwargs["conventional"] is False  # préfixe "Auto: " conservé


def test_commit_push_mr_title_has_no_prefix_when_not_draft(config):
    config.mr_draft = False
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)])
    assert gitlab.mrs[0]["title"] == "Auto: todo-backend - feat_x"
    assert gitlab.mrs[0]["draft"] is False


def test_commit_push_tests_failed_blocks_push_and_mr(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    failing = [(CmdResult(1, "", "AssertionError: x != y"), 2)]
    results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], tests=failing)

    assert results[0]["status"] == "tests_failed"
    assert results[0]["fix_attempts"] == 2
    commit.assert_not_called()
    assert gitlab.mrs == []
    assert telegram.sent("Tests échoués")
    # La note de test est postée sur l'issue concernée
    assert any(iid == 1 and "fail" in body and "AssertionError" in body for iid, body in gitlab.notes)


def test_commit_push_no_changes_skips_commit_and_mr(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], changes=False)

    assert results[0]["status"] == "no_changes"
    commit.assert_not_called()
    assert gitlab.mrs == []


def test_commit_push_push_failure_blocks_mr(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    results, _ = _run_commit_push(
        config, gitlab, telegram, ["todo-backend"], [_desc(1)], push=CmdResult(1, "", "remote: rejected"),
    )
    assert results[0]["status"] == "push_failed"
    assert gitlab.mrs == []
    assert telegram.sent("Échec du push")


def test_commit_push_mr_failure_is_reported_not_raised(config):
    gitlab, telegram = FakeGitLab(mr_error=RuntimeError("HTTP 409")), FakeTelegram()
    results, _ = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)])

    assert results[0]["status"] == "mr_failed"
    assert results[0]["mr_url"] is None
    assert telegram.sent("Échec création MR")


def _git_init_repo(repo, files):
    """Vrai dépôt git minimal (lot 40 : la politique de publication décide sur un
    diff réel, pas sur un mock) — fichiers committés, agent non exécuté."""
    import subprocess
    repo.mkdir(parents=True, exist_ok=True)
    for args in (["git", "init", "-q"], ["git", "config", "user.email", "t@example.com"],
                 ["git", "config", "user.name", "T"]):
        subprocess.run(args, cwd=repo, check=True, capture_output=True)
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=repo, check=True, capture_output=True)


def test_commit_push_blocked_by_publication_policy(config):
    """Lot 40 : le diff publié contient un test existant modifié → publication bloquée
    AVANT le commit : pas de commit/push, pas de MR, note d'issue + Telegram."""
    import subprocess

    from opencode_pipeline.autocorrect_guard import snapshot_tree

    gitlab, telegram = FakeGitLab(), FakeTelegram()
    repo = config.data_dir / "todo-backend"
    _git_init_repo(repo, {
        "src/ping.py": "def ping():\n    return 'pong'\n",
        "tests/test_ping.py": "def test_ping():\n    assert ping() == 'pong'\n",
    })
    baseline = snapshot_tree(repo)
    (repo / "tests" / "test_ping.py").write_text("def test_ping():\n    assert True\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)

    results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"],
                                       [_desc(1, description="Ajouter ping")],
                                       baselines={"todo-backend": baseline})

    assert results[0]["status"] == "publication_blocked"
    commit.assert_not_called()
    assert gitlab.mrs == []
    assert telegram.sent("Push bloqué")
    assert any(iid == 1 and "Publication bloquée" in body and "tests/test_ping.py" in body
               for iid, body in gitlab.notes)


def test_commit_push_publication_invalidated_when_tree_changed(config):
    """Lot 40 : commit_and_push constate une empreinte différente de celle calculée
    après les tests → publication invalidée (rien de poussé), note + Telegram."""
    from opencode_pipeline.git_ops import PublicationMismatch

    gitlab, telegram = FakeGitLab(), FakeTelegram()
    results, _ = _run_commit_push(
        config, gitlab, telegram, ["todo-backend"], [_desc(1)],
        push=PublicationMismatch("contenu modifié depuis la validation (empreinte attendue abc, "
                                 "actuelle def) — validation invalidée, rien n'est commité ni poussé"),
    )

    assert results[0]["status"] == "publication_invalidated"
    assert gitlab.mrs == []
    assert telegram.sent("Publication invalidée")
    assert any(iid == 1 and "invalidée" in body for iid, body in gitlab.notes)


def test_commit_push_failure_on_one_repo_does_not_stop_the_next(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    tests = [(CmdResult(1, "", "KO"), 0), (CmdResult(0, "ok", ""), 0)]
    descs = [_desc(1, ("todo-backend",)), _desc(2, ("todo-frontend",))]
    results, _ = _run_commit_push(config, gitlab, telegram, ["todo-backend", "todo-frontend"], descs, tests=tests)

    assert [(r["repo_name"], r["status"]) for r in results] == [
        ("todo-backend", "tests_failed"), ("todo-frontend", "mr_created"),
    ]


def test_commit_push_notes_only_go_to_issues_of_that_repo(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    descs = [_desc(1, ("todo-backend",)), _desc(2, ("todo-frontend",))]
    _run_commit_push(config, gitlab, telegram, ["todo-backend"], descs)

    assert {iid for iid, _ in gitlab.notes} == {1}


def test_commit_push_failures_move_issues_to_error_with_an_explanatory_note(config):
    """Quand les tests, le push ou la MR échouent, les issues concernées passent
    en status::error avec une note — elles ne restent plus en to_test alors que
    rien n'a été poussé."""
    expectations = {"tests": "Tests en échec", "push": "Push échoué", "mr": "Création de la MR échouée"}
    for scenario, expected_note in expectations.items():
        gitlab = FakeGitLab(mr_error=RuntimeError("409") if scenario == "mr" else None)
        telegram = FakeTelegram()
        kwargs = {}
        if scenario == "tests":
            kwargs["tests"] = [(CmdResult(1, "", "KO"), 0)]
        if scenario == "push":
            kwargs["push"] = CmdResult(1, "", "rejected")
        _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], **kwargs)
        assert gitlab.statuses_of(1) == ["status::error"], scenario
        assert any(iid == 1 and expected_note in body for iid, body in gitlab.notes), scenario


def test_commit_push_failure_only_moves_issues_of_that_repo_to_error(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    descs = [_desc(1, ("todo-backend",)), _desc(2, ("todo-frontend",))]
    tests = [(CmdResult(1, "", "KO"), 0), (CmdResult(0, "ok", ""), 0)]
    _run_commit_push(config, gitlab, telegram, ["todo-backend", "todo-frontend"], descs, tests=tests)

    assert gitlab.statuses_of(1) == ["status::error"]
    assert gitlab.statuses_of(2) == []  # le frontend a réussi : son issue n'est pas touchée


def test_commit_push_no_changes_leaves_issue_status_untouched(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], changes=False)
    assert gitlab.statuses == []


def test_commit_push_push_error_never_leaks_the_token(config):
    leaky = CmdResult(1, "", "fatal: unable to access 'https://oauth2:SECRET123@gitlab.com/ns/repo.git/': 403")
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], push=leaky)

    everything = " ".join(telegram.messages) + " ".join(body for _, body in gitlab.notes)
    assert "SECRET123" not in everything
    # Lot 73 : le userinfo ENTIER est masqué par le motif générique (https://***@),
    # plus fort que l'ancien « oauth2:***@ ».
    assert "https://***@" in everything


# ---------------------------------------------------------------------------
# run_pipeline : orchestration complète (verrou, heartbeat, historique)
# ---------------------------------------------------------------------------

def _run(config, gitlab, telegram, **kwargs):
    """Lance run_pipeline avec les clients simulés et git/IA patchés."""
    target = kwargs.pop("target_issue", None)
    branch = kwargs.pop("branch", OK)
    run_task = kwargs.pop("run_task", (0, "ok"))
    tests = kwargs.pop("tests", (CmdResult(0, "tests ok", ""), 0))
    assert not kwargs, kwargs
    with patch("opencode_pipeline.pipeline.GitLabClient", return_value=gitlab), \
         patch("opencode_pipeline.pipeline.TelegramClient", return_value=telegram), \
         patch("opencode_pipeline.pipeline.generate_local_branch_name", return_value="feat_x_1"), \
         patch("opencode_pipeline.pipeline.create_or_checkout_branch", return_value=branch) as checkout, \
         patch("opencode_pipeline.pipeline.run_task",
               **({"side_effect": run_task} if isinstance(run_task, BaseException) else {"return_value": run_task})
               ) as run_task_mock, \
         patch("opencode_pipeline.pipeline._test_with_autocorrect", return_value=AutocorrectOutcome(*tests)), \
         patch("opencode_pipeline.pipeline.has_changes", return_value=True), \
         patch("opencode_pipeline.pipeline.excluded_untracked_files", return_value=[]), \
         patch("opencode_pipeline.pipeline.commit_and_push", return_value=OK):
        run_pipeline(config, target_issue=target)
    return checkout, run_task_mock


def _last_record(config):
    records = history.read_records(config)
    assert records, "aucun enregistrement d'historique"
    return records[-1]


def test_run_pipeline_happy_path(config, sample_issue):
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    checkout, _ = _run(config, gitlab, telegram)

    record = _last_record(config)
    assert record["outcome"] == "completed"
    assert (record["tasks_ok"], record["tasks_ko"]) == (1, 0)
    assert record["branch_name"] == "feat_x_1"
    assert [(r["repo_name"], r["status"]) for r in record["repo_results"]] == [("todo-backend", "mr_created")]
    assert gitlab.statuses_of(9) == ["status::in_progress", "status::to_test"]
    assert len(gitlab.mrs) == 1
    assert telegram.sent("Run terminé")
    assert checkout.call_args.args[0] == config.data_dir / "todo-backend"
    assert not config.lock_file.exists()       # verrou libéré
    assert config.heartbeat_file.exists()      # heartbeat écrit


def test_run_pipeline_no_tasks(config):
    gitlab, telegram = FakeGitLab([]), FakeTelegram()
    checkout, run_task = _run(config, gitlab, telegram)

    assert _last_record(config)["outcome"] == "no_tasks"
    checkout.assert_not_called()
    run_task.assert_not_called()
    assert not config.lock_file.exists()


def test_run_pipeline_missing_repos(config, sample_issue):
    (config.data_dir / "todo-frontend").rmdir()
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    _, run_task = _run(config, gitlab, telegram)

    assert _last_record(config)["outcome"] == "missing_repos"
    run_task.assert_not_called()
    assert telegram.sent("Repos manquants")


def test_run_pipeline_lock_already_held_is_not_released(config, sample_issue):
    from opencode_pipeline.lock import acquire_lock

    assert acquire_lock(config.lock_file)[0]
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    _, run_task = _run(config, gitlab, telegram)

    assert _last_record(config)["outcome"] == "locked"
    run_task.assert_not_called()
    assert telegram.sent("Run ignoré")
    assert config.lock_file.exists()       # le verrou de l'AUTRE run n'est pas supprimé
    assert not config.heartbeat_file.exists()  # lot 2 : un run refusé ne prouve pas la santé


def test_run_pipeline_no_valid_branches(config, sample_issue):
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    _, run_task = _run(config, gitlab, telegram, branch=CmdResult(1, "", "fatal: merge conflict"))

    assert _last_record(config)["outcome"] == "no_valid_branches"
    run_task.assert_not_called()
    assert telegram.sent("Création de branche échouée")


def test_run_pipeline_all_tasks_failed_ends_with_no_repos_to_test(config, sample_issue):
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    _run(config, gitlab, telegram, run_task=(1, "échec IA"))

    record = _last_record(config)
    assert record["outcome"] == "no_repos_to_test"
    assert (record["tasks_ok"], record["tasks_ko"]) == (0, 1)
    assert gitlab.statuses_of(9)[-1] == "status::error"
    assert gitlab.mrs == []
    assert telegram.sent("Run terminé")  # le récap part même en cas d'échec total


def test_run_pipeline_target_issue_not_found(config, sample_issue):
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    _, run_task = _run(config, gitlab, telegram, target_issue=99)

    record = _last_record(config)
    assert record["outcome"] == "target_not_found"
    assert record["target_issue"] == 99
    run_task.assert_not_called()


def test_run_pipeline_target_issue_ignores_the_group(config, sample_issue_grouped):
    gitlab, telegram = FakeGitLab(sample_issue_grouped), FakeTelegram()
    _, run_task = _run(config, gitlab, telegram, target_issue=6)

    assert run_task.call_count == 1
    assert run_task.call_args.args[0] == config.data_dir / "todo-frontend"
    assert gitlab.statuses_of(5) == []  # la tâche #5 (même groupe) n'est PAS touchée


def test_run_pipeline_group_runs_all_tasks_of_the_group(config, sample_issue_grouped):
    gitlab, telegram = FakeGitLab(sample_issue_grouped), FakeTelegram()
    _, run_task = _run(config, gitlab, telegram)

    assert run_task.call_count == 2
    assert _last_record(config)["tasks_ok"] == 2


def test_run_pipeline_unexpected_error_releases_lock_and_records_history(config, sample_issue):
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    with patch("opencode_pipeline.pipeline.GitLabClient", return_value=gitlab), \
         patch("opencode_pipeline.pipeline.TelegramClient", return_value=telegram), \
         patch("opencode_pipeline.pipeline._run_pipeline_locked", side_effect=RuntimeError("kaboom")):
        try:
            run_pipeline(config)
            raised = False
        except RuntimeError:
            raised = True

    assert raised
    assert not config.lock_file.exists()
    record = _last_record(config)
    assert record["outcome"] == "error"
    assert "kaboom" in record["error"]


def test_run_pipeline_dry_run_is_recorded_in_history(config, sample_issue):
    config.dry_run = True
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    _run(config, gitlab, telegram)
    assert _last_record(config)["dry_run"] is True


# ---------------------------------------------------------------------------
# Récupération des tâches orphelines et interruptions
# ---------------------------------------------------------------------------

def test_run_pipeline_recovers_orphaned_in_progress_tasks(config):
    gitlab, telegram = FakeGitLab([], orphans=[{"iid": 4}, {"iid": 7}]), FakeTelegram()
    _run(config, gitlab, telegram)

    assert gitlab.statuses_of(4) == ["status::error"]
    assert gitlab.statuses_of(7) == ["status::error"]
    assert any(iid == 4 and "Run précédent interrompu" in body for iid, body in gitlab.notes)
    assert telegram.sent("orpheline")
    assert _last_record(config)["outcome"] == "no_tasks"  # la récupération n'empêche pas le run normal

    label, updated_before = gitlab.orphan_calls[0]
    assert label == "status::in_progress"
    cutoff = datetime.strptime(updated_before, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    expected = datetime.now(UTC) - timedelta(minutes=config.lock_stale_minutes)
    assert abs((cutoff - expected).total_seconds()) < 300


def test_run_pipeline_without_orphans_stays_silent(config, sample_issue):
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    _run(config, gitlab, telegram)
    assert not telegram.sent("orpheline")
    assert gitlab.statuses_of(9) == ["status::in_progress", "status::to_test"]


def test_run_pipeline_orphan_recovery_failure_does_not_stop_the_run(config, sample_issue):
    gitlab = FakeGitLab([sample_issue], orphans_error=RuntimeError("GitLab indisponible"))
    _run(config, gitlab, FakeTelegram())
    assert _last_record(config)["outcome"] == "completed"


def test_run_pipeline_recovers_orphans_even_when_repos_are_missing(config, sample_issue):
    (config.data_dir / "todo-frontend").rmdir()
    gitlab, telegram = FakeGitLab([sample_issue], orphans=[{"iid": 4}]), FakeTelegram()
    _run(config, gitlab, telegram)

    assert _last_record(config)["outcome"] == "missing_repos"
    assert gitlab.statuses_of(4) == ["status::error"]


def test_run_pipeline_interruption_releases_lock_and_is_recorded(config, sample_issue):
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    with patch("opencode_pipeline.pipeline.GitLabClient", return_value=gitlab), \
         patch("opencode_pipeline.pipeline.TelegramClient", return_value=telegram), \
         patch("opencode_pipeline.pipeline._run_pipeline_locked", side_effect=SystemExit(143)):
        with pytest.raises(SystemExit):
            run_pipeline(config)

    assert not config.lock_file.exists()
    record = _last_record(config)
    assert record["outcome"] == "error"
    assert "SystemExit" in record["error"]


def test_run_pipeline_sigterm_during_a_task_end_to_end(config, sample_issue):
    """Scénario `docker stop` en pleine tâche : la tâche repasse en todo, le
    verrou est libéré et le run apparaît dans l'historique."""
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    with pytest.raises(SystemExit):
        _run(config, gitlab, telegram, run_task=SystemExit(143))

    assert gitlab.statuses_of(9) == ["status::in_progress", "status::todo"]
    assert not config.lock_file.exists()
    assert _last_record(config)["outcome"] == "error"


# ---------------------------------------------------------------------------
# ALLOWED_AUTHORS : seuls les comptes de confiance peuvent déclencher l'IA
# ---------------------------------------------------------------------------

def _issue_by(base, iid, username):
    issue = dict(base)
    issue["iid"] = iid
    if username is not None:
        issue["author"] = {"username": username}
    return issue


def test_filter_allowed_tasks_without_allowlist_keeps_everything():
    tasks = [{"row_number": 1, "Author": "x"}, {"row_number": 2, "Author": ""}]
    kept, rejected = filter_allowed_tasks(tasks, [])
    assert kept == tasks and rejected == []


def test_filter_allowed_tasks_splits_authorized_and_rejected_case_insensitively():
    tasks = [
        {"row_number": 1, "Author": "Alice"},
        {"row_number": 2, "Author": "mallory"},
        {"row_number": 3, "Author": ""},        # auteur inconnu : rejeté (fail closed)
        {"row_number": 4},                       # clé absente : rejeté aussi
    ]
    kept, rejected = filter_allowed_tasks(tasks, ["alice"])
    assert [t["row_number"] for t in kept] == [1]
    assert [t["row_number"] for t in rejected] == [2, 3, 4]


def test_run_pipeline_never_executes_issues_from_unauthorized_authors(config, sample_issue):
    config.allowed_authors = ["alice"]
    gitlab = FakeGitLab([_issue_by(sample_issue, 10, "mallory")])
    telegram = FakeTelegram()
    _, run_task = _run(config, gitlab, telegram)

    run_task.assert_not_called()
    assert gitlab.statuses == []          # l'issue n'est même pas touchée
    assert _last_record(config)["outcome"] == "no_tasks"


def test_run_pipeline_executes_issues_from_authorized_authors_only(config, sample_issue):
    config.allowed_authors = ["alice"]
    gitlab = FakeGitLab([_issue_by(sample_issue, 10, "mallory"), _issue_by(sample_issue, 9, "ALICE")])
    _, run_task = _run(config, gitlab, FakeTelegram())

    assert run_task.call_count == 1
    assert gitlab.statuses_of(9) == ["status::in_progress", "status::to_test"]
    assert gitlab.statuses_of(10) == []


def test_run_pipeline_rejects_issues_without_author_when_filter_is_active(config, sample_issue):
    config.allowed_authors = ["alice"]
    gitlab = FakeGitLab([_issue_by(sample_issue, 9, None)])
    _, run_task = _run(config, gitlab, FakeTelegram())
    run_task.assert_not_called()


def test_run_pipeline_without_allowlist_does_not_filter(config, sample_issue):
    config.allowed_authors = []
    gitlab = FakeGitLab([_issue_by(sample_issue, 9, "mallory")])
    _, run_task = _run(config, gitlab, FakeTelegram())
    assert run_task.call_count == 1


def test_rejected_issue_is_notified_once_not_at_every_run(config, sample_issue):
    config.allowed_authors = ["alice"]
    gitlab = FakeGitLab([_issue_by(sample_issue, 10, "mallory")])
    telegram = FakeTelegram()

    _run(config, gitlab, telegram)
    _run(config, gitlab, telegram)   # même issue toujours en status::todo au run suivant
    _run(config, gitlab, telegram)

    alerts = [m for m in telegram.messages if "ignorée" in m]
    assert len(alerts) == 1
    assert "#10" in alerts[0] and "mallory" in alerts[0]


def test_a_new_rejected_issue_is_notified_even_if_another_was_already(config, sample_issue):
    config.allowed_authors = ["alice"]
    telegram = FakeTelegram()
    _run(config, FakeGitLab([_issue_by(sample_issue, 10, "mallory")]), telegram)
    _run(config, FakeGitLab([_issue_by(sample_issue, 10, "mallory"), _issue_by(sample_issue, 11, "eve")]), telegram)

    alerts = [m for m in telegram.messages if "ignorée" in m]
    assert len(alerts) == 2
    assert "#11" in alerts[1] and "#10" not in alerts[1]


def test_no_notification_at_all_when_every_author_is_allowed(config, sample_issue):
    config.allowed_authors = ["alice"]
    telegram = FakeTelegram()
    _run(config, FakeGitLab([_issue_by(sample_issue, 9, "alice")]), telegram)
    assert not any("ignorée" in m for m in telegram.messages)


def test_targeted_run_on_a_rejected_issue_explains_why(config, sample_issue):
    config.allowed_authors = ["alice"]
    gitlab = FakeGitLab([_issue_by(sample_issue, 10, "mallory")])
    telegram = FakeTelegram()
    _, run_task = _run(config, gitlab, telegram, target_issue=10)

    run_task.assert_not_called()
    assert _last_record(config)["outcome"] == "target_not_found"
    assert telegram.sent("ALLOWED_AUTHORS") and telegram.sent("mallory")


# ---------------------------------------------------------------------------
# ECC dans le flux : directives, profil de hooks, relectures, blocage
# ---------------------------------------------------------------------------

def test_run_tasks_adds_ecc_directives_and_hook_profile_when_enabled(config):
    config.ecc_enabled = True
    config.ecc_hook_profile = "strict"
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch("opencode_pipeline.pipeline.run_task", return_value=(0, "ok")) as run_task:
        _run_tasks(config, gitlab, telegram, [_task(1)], ["todo-backend"], "feat_x")

    prompt = run_task.call_args.args[1]
    assert prompt.startswith("Avant de coder") and prompt.endswith("Fais le truc")
    assert run_task.call_args.kwargs["extra_env"] == {"ECC_HOOK_PROFILE": "strict"}


def test_run_tasks_is_unchanged_when_ecc_is_disabled(config):
    config.ecc_enabled = False
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch("opencode_pipeline.pipeline.run_task", return_value=(0, "ok")) as run_task:
        _run_tasks(config, gitlab, telegram, [_task(1)], ["todo-backend"], "feat_x")

    assert run_task.call_args.args[1] == "Fais le truc"
    assert "extra_env" not in run_task.call_args.kwargs


def test_autocorrect_ai_runs_with_the_same_hook_profile(config, tmp_path):
    config.ecc_enabled = True
    config.ecc_hook_profile = "standard"
    config.test_fix_max_attempts = 1
    outcomes = iter([CmdResult(1, "", "boom"), CmdResult(0, "ok", "")])
    with patch("opencode_pipeline.pipeline.run_tests", side_effect=lambda *a, **k: next(outcomes)), \
         patch("opencode_pipeline.pipeline.run_task", return_value=(0, "corrigé")) as run_task:
        result, attempts, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "spring")

    assert result.ok and attempts == 1
    assert run_task.call_args.kwargs["extra_env"] == {"ECC_HOOK_PROFILE": "standard"}


def test_commit_push_posts_ecc_notes_on_the_issues_of_that_repo_and_uses_its_commit_message(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    descs = [_desc(1, ("todo-backend",)), _desc(2, ("todo-frontend",))]
    outcome = EccOutcome(notes=["NOTE-RELECTURE"], commit_message="feat(api): ajoute /ping")
    results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], descs, ecc=outcome)

    assert [(iid, body) for iid, body in gitlab.notes if body == "NOTE-RELECTURE"] == [(1, "NOTE-RELECTURE")]
    assert commit.call_args.args[2] == "feat(api): ajoute /ping"
    assert commit.call_args.kwargs["conventional"] is True  # message ECC utilisé sans "Auto: "
    assert results[0]["status"] == "mr_created"
    commit.ecc_mock.assert_called_once()
    assert commit.ecc_mock.call_args.args[3] == "Ajouter un truc"   # repli = description de la tâche


def test_commit_push_keeps_the_task_description_when_ecc_has_no_commit_message(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    _, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1, description="Ajouter ping")],
                                 ecc=EccOutcome())
    assert commit.call_args.args[2] == "Ajouter ping"
    assert commit.call_args.kwargs["conventional"] is False


def test_commit_push_never_commits_a_repo_left_modified_by_an_ecc_call(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    outcome = EccOutcome(notes=["NOTE"], tree_clean=False)
    results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], ecc=outcome)

    assert results[0]["status"] == "review_dirty"
    commit.assert_not_called()
    assert gitlab.mrs == []
    assert gitlab.statuses_of(1) == ["status::error"]
    assert telegram.sent("ECC") and telegram.sent("rien n'a été poussé")


def _fail(text="injection SQL ligne 12"):
    return EccOutcome(notes=["NOTE-FAIL"], blocked="la revue de sécurité ECC a rendu VERDICT: FAIL",
                      security_fail_text=text, blocked_by_fail=True)


def test_review_fail_triggers_one_fix_then_the_whole_chain_runs_again(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    results, commit = _run_commit_push(
        config, gitlab, telegram, ["todo-backend"], [_desc(1)],
        tests=[(CmdResult(0, "ok", ""), 0), (CmdResult(0, "ok", ""), 0)], ecc=[_fail(), EccOutcome()])

    assert [(r["repo_name"], r["status"]) for r in results] == [("todo-backend", "mr_created")]
    assert commit.ecc_mock.call_count == 2           # revue refaite sur le contenu corrigé
    commit.agent_mock.assert_called_once()
    assert "injection SQL ligne 12" in commit.agent_mock.call_args.args[1]
    commit.assert_called_once()                       # un seul commit/push
    assert gitlab.statuses_of(1) != ["status::error"]


def test_review_fail_after_the_fix_is_final_when_the_credit_is_spent(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    results, commit = _run_commit_push(
        config, gitlab, telegram, ["todo-backend"], [_desc(1)],
        tests=[(CmdResult(0, "ok", ""), 0), (CmdResult(0, "ok", ""), 0)], ecc=[_fail(), _fail("toujours là")])

    assert [r["status"] for r in results] == ["review_blocked"]   # une seule entrée, pas de boucle
    assert commit.agent_mock.call_count == 1 and commit.ecc_mock.call_count == 2
    commit.assert_not_called()
    assert gitlab.statuses_of(1) == ["status::error"]


def test_review_fail_is_refused_directly_when_fix_attempts_are_zero(config):
    config.ecc_review_fix_max_attempts = 0
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], ecc=_fail())
    assert results[0]["status"] == "review_blocked"
    commit.agent_mock.assert_not_called()
    commit.assert_not_called()


def test_a_review_without_verdict_is_never_fixed(config):
    outcome = EccOutcome(notes=["N"], blocked="la revue de sécurité ECC n'a fourni aucun verdict exploitable",
                         security_fail_text="")
    results, commit = _run_commit_push(config, FakeGitLab(), FakeTelegram(), ["todo-backend"], [_desc(1)], ecc=outcome)
    assert results[0]["status"] == "review_blocked"
    commit.agent_mock.assert_not_called()


def test_a_failed_fix_keeps_the_task_blocked_with_the_reason(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], ecc=_fail(),
                                       fix=(1, "boom"))
    assert results[0]["status"] == "review_blocked"
    commit.assert_not_called()
    assert any("correction automatique impossible" in body for _, body in gitlab.notes)


def test_commit_push_blocked_by_the_security_review_posts_notes_then_stops(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    outcome = EccOutcome(notes=["NOTE-SÉCU : injection SQL"], blocked="la revue de sécurité ECC a rendu VERDICT: FAIL")
    results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], ecc=outcome)

    assert results[0]["status"] == "review_blocked"
    commit.assert_not_called()
    assert gitlab.mrs == []
    assert any("injection SQL" in body for _, body in gitlab.notes)      # les conclusions restent visibles
    assert any("Push bloqué" in body for _, body in gitlab.notes)
    assert gitlab.statuses_of(1) == ["status::error"]
    assert telegram.sent("Push bloqué")


def test_ecc_checks_do_not_run_when_tests_failed_or_nothing_changed(config):
    for kwargs in ({"tests": [(CmdResult(1, "", "KO"), 0)]}, {"changes": False}):
        gitlab, telegram = FakeGitLab(), FakeTelegram()
        _, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], ecc=EccOutcome(), **kwargs)
        commit.ecc_mock.assert_not_called()


def test_run_summary_labels_the_ecc_statuses(config):
    telegram = FakeTelegram()
    _send_run_summary(
        config, telegram, "feat_x", tasks_ok=2, tasks_ko=0,
        repo_results=[
            {"repo_name": "todo-backend", "status": "review_blocked", "mr_url": None},
            {"repo_name": "todo-frontend", "status": "review_dirty", "mr_url": None},
        ],
    )
    text = telegram.messages[-1]
    assert "bloqué par la revue de sécurité" in text and "non restauré" in text
    assert text.startswith("⚠️")


# ---------------------------------------------------------------------------
# Garde-fou : fichiers de test modifiés par l'auto-correction (push accepté + note)
# ---------------------------------------------------------------------------

_MODIFIED_TESTS = (ChangedTestFile("M", "tests/test_api.py"), ChangedTestFile("D", "tests/test_old.py"))


def _tests_modified_notes(gitlab):
    return [(iid, body) for iid, body in gitlab.notes if "fichiers de test modifiés" in body]


def test_commit_push_accepts_tests_modified_by_autocorrect_but_flags_them_on_the_issue_and_the_mr(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    descs = [_desc(1, ("todo-backend",)), _desc(2, ("todo-frontend",))]
    results, commit = _run_commit_push(
        config, gitlab, telegram, ["todo-backend"], descs, tests=[(CmdResult(0, "ok", ""), 2, _MODIFIED_TESTS)],
    )

    commit.assert_called_once()                       # push accepté
    assert results[0]["status"] == "mr_created"
    assert results[0]["modified_tests"] == ["tests/test_api.py", "tests/test_old.py"]
    notes = _tests_modified_notes(gitlab)
    assert [iid for iid, _ in notes] == [1]           # seulement l'issue de ce repo
    assert "tests/test_api.py" in notes[0][1] and "pas** été bloqué" in notes[0][1]
    assert "tests/test_old.py" in gitlab.mrs[0]["description"]
    assert gitlab.statuses_of(1) == []                # pas de passage en status::error


def test_commit_push_without_modified_tests_adds_no_note_nor_mr_section(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    results, _ = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)])

    assert _tests_modified_notes(gitlab) == []
    assert "Fichiers de test modifiés" not in gitlab.mrs[0]["description"]
    assert results[0]["modified_tests"] == []


def test_modified_tests_note_is_not_posted_when_nothing_was_pushed(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    results, _ = _run_commit_push(
        config, gitlab, telegram, ["todo-backend"], [_desc(1)],
        tests=[(CmdResult(0, "ok", ""), 1, _MODIFIED_TESTS)], push=CmdResult(1, "", "rejected"),
    )
    assert results[0]["status"] == "push_failed"
    assert _tests_modified_notes(gitlab) == []


def test_run_summary_flags_tests_modified_by_autocorrect(config):
    telegram = FakeTelegram()
    _send_run_summary(
        config, telegram, "feat_x", tasks_ok=1, tasks_ko=0,
        repo_results=[{"repo_name": "todo-backend", "status": "mr_created", "mr_url": None,
                       "fix_attempts": 1, "modified_tests": ["tests/test_api.py"]}],
    )
    assert telegram.sent("1 fichier(s) de test modifié(s)")



def test_excluded_files_are_listed_in_the_issue_note_and_the_mr_section():
    from opencode_pipeline.pipeline import (
        _excluded_files_mr_section,
        _excluded_files_note,
    )

    note = _excluded_files_note("todo-backend", [".env", "dist/"], "feat_x")
    assert "`.env`" in note and "`dist/`" in note and ".gitignore" in note and "feat_x" in note
    section = _excluded_files_mr_section([f"f{i}.log" for i in range(25)])
    assert "et 5 autre(s)" in section


# ---------------------------------------------------------------------------
# Lot 8 : tests tués faute de mémoire (OOM), pic mémoire
# ---------------------------------------------------------------------------

def test_autocorrect_is_not_started_when_tests_are_killed_by_oom(config, tmp_path):
    config.test_fix_max_attempts = 3
    with patch("opencode_pipeline.pipeline.run_tests", return_value=CmdResult(137, "", "Killed")), \
         patch("opencode_pipeline.pipeline.run_task") as run_task:
        out = _test_with_autocorrect(config, "todo-backend", tmp_path, "spring")
    assert not out.result.ok and out.attempts == 0
    assert out.oom and "137" in out.oom
    run_task.assert_not_called()


def test_autocorrect_stops_when_a_retry_is_killed_by_oom(config, tmp_path):
    config.test_fix_max_attempts = 3
    outcomes = iter([
        CmdResult(1, "", "AssertionError: x != y"),
        CmdResult(1, "", "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory"),
    ])
    with patch("opencode_pipeline.pipeline.run_tests", side_effect=lambda *a, **k: next(outcomes)), \
         patch("opencode_pipeline.pipeline.snapshot_tree", return_value=None), \
         patch("opencode_pipeline.pipeline.run_task", return_value=(0, "corrigé")) as run_task:
        out = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")
    assert out.attempts == 1 and run_task.call_count == 1
    assert out.oom and "JavaScript heap" in out.oom


def test_ordinary_failure_has_no_oom_cause(config, tmp_path):
    config.test_fix_max_attempts = 0
    with patch("opencode_pipeline.pipeline.run_tests", return_value=CmdResult(1, "", "AssertionError")):
        out = _test_with_autocorrect(config, "todo-backend", tmp_path, "spring")
    assert out.oom is None


def test_commit_push_oom_marks_error_without_push_and_says_why(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    oom = [(CmdResult(137, "", ""), 0, (), "processus tué par SIGKILL (code 137)")]
    results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)], tests=oom)
    assert results[0]["status"] == "tests_oom"
    commit.assert_not_called()
    assert gitlab.mrs == []
    assert telegram.sent("Mémoire insuffisante")
    assert not telegram.sent("Tests échoués")
    assert any("faute de mémoire" in body for iid, body in gitlab.notes if iid == 1)


def test_run_summary_shows_oom_status_and_memory_peak(config):
    telegram = FakeTelegram()
    line = "🧠 Pic mémoire : 2.4 Go / 2.5 Go (96 %) ⚠️ proche de la limite"
    with patch("opencode_pipeline.pipeline.memory_summary_line", return_value=line):
        _send_run_summary(config, telegram, "feat_x", 1, 0, [
            {"repo_name": "todo-frontend", "status": "tests_oom", "mr_url": None, "fix_attempts": 0, "modified_tests": []},
        ])
    msg = telegram.messages[-1]
    assert msg.startswith("⚠️")
    assert "tests tués faute de mémoire" in msg and "Pic mémoire" in msg


def test_history_record_contains_memory_peak(config):
    from datetime import datetime

    from opencode_pipeline.pipeline import _blank_outcome, _record_history
    with patch("opencode_pipeline.pipeline.read_memory_peak", return_value=123456789):
        _record_history(config, datetime.now(UTC), 1.0, None, _blank_outcome("no_tasks"))
    assert _last_record(config)["memory_peak_bytes"] == 123456789


# ---------------------------------------------------------------------------
# Lot 9 : AgentShield avant l'IA, /build-fix dans l'auto-correction
# ---------------------------------------------------------------------------

from opencode_pipeline.agentshield import ShieldOutcome  # noqa: E402


def test_run_tasks_blocked_by_agentshield_does_not_launch_the_ai(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    shield = ShieldOutcome(blocked="AgentShield a trouvé 1 constat(s) critique(s)",
                           note="🛡️ **AgentShield** : 1 critique", critical=1, scanned=True)
    with patch("opencode_pipeline.pipeline.scan_repo", return_value=shield), \
         patch("opencode_pipeline.pipeline.run_task") as run_task:
        repos, results = _run_tasks(config, gitlab, telegram, [_task(1)], ["todo-backend"], "feat_x")
    run_task.assert_not_called()
    assert repos == [] and results[0]["success"] is False
    assert "status::error" in gitlab.statuses_of(1)
    assert any("AgentShield" in body for _, body in gitlab.notes)


def test_run_tasks_rescans_each_repo_before_every_task(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    shield = ShieldOutcome(note="🛡️ **AgentShield** : 1 élevé", high=1, scanned=True)
    with patch("opencode_pipeline.pipeline.scan_repo", return_value=shield) as scan, \
         patch("opencode_pipeline.pipeline.run_task", return_value=(0, "ok")) as run_task:
        _run_tasks(config, gitlab, telegram, [_task(1), _task(2)], ["todo-backend"], "feat_x")
    assert scan.call_count == 2 and run_task.call_count == 2
    assert [iid for iid, body in gitlab.notes if "AgentShield" in body] == [1, 2]


def _build_fix_on(config):
    config.ecc_enabled = True
    config.ecc_build_fix_enabled = True
    config.ecc_invoke_commands = True
    config.test_fix_max_attempts = 1
    return config


def test_autocorrect_uses_ecc_build_fix_for_node_repos(config, tmp_path):
    _build_fix_on(config)
    outcomes = iter([CmdResult(1, "", "TS2322: Type 'x' is not assignable"), CmdResult(0, "ok", "")])
    with patch("opencode_pipeline.pipeline.run_tests", side_effect=lambda *a, **k: next(outcomes)), \
         patch("opencode_pipeline.pipeline.snapshot_tree", return_value=None), \
         patch("opencode_pipeline.pipeline.run_task", return_value=(0, "corrigé")) as run_task:
        out = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")
    assert out.result.ok and run_task.call_count == 1
    assert run_task.call_args.kwargs["command"] == "build-fix"
    assert "TS2322" in run_task.call_args.args[1]


def test_autocorrect_falls_back_to_the_plain_prompt_when_build_fix_fails(config, tmp_path):
    _build_fix_on(config)
    outcomes = iter([CmdResult(1, "", "boom"), CmdResult(0, "ok", "")])
    with patch("opencode_pipeline.pipeline.run_tests", side_effect=lambda *a, **k: next(outcomes)), \
         patch("opencode_pipeline.pipeline.snapshot_tree", return_value=None), \
         patch("opencode_pipeline.pipeline.run_task",
               side_effect=[(1, "Unknown command: build-fix"), (0, "corrigé")]) as run_task:
        out = _test_with_autocorrect(config, "todo-frontend", tmp_path, "angular")
    assert out.result.ok and out.attempts == 1 and run_task.call_count == 2
    first, second = run_task.call_args_list
    assert first.kwargs["command"] == "build-fix" and "command" not in second.kwargs
    assert "_repli-" in second.args[4].name
    assert second.args[4].suffix == ".log"
    assert second.args[4] != first.args[4]


def test_autocorrect_never_uses_build_fix_for_spring_or_without_real_commands(config, tmp_path):
    for repo_type, invoke in (("spring", True), ("node", False)):
        _build_fix_on(config)
        config.ecc_invoke_commands = invoke
        outcomes = iter([CmdResult(1, "", "boom"), CmdResult(0, "ok", "")])
        # Lot 83 (B023) : l'itérateur de CETTE itération est figé dans le défaut
        # d'argument de la lambda (évalué à la définition) — sans liaison, la
        # lambda lirait `outcomes` au moment de l'appel (late-binding).
        with patch("opencode_pipeline.pipeline.run_tests",
                   side_effect=lambda *a, _out=outcomes, **k: next(_out)), \
             patch("opencode_pipeline.pipeline.snapshot_tree", return_value=None), \
             patch("opencode_pipeline.pipeline.run_task", return_value=(0, "corrigé")) as run_task:
            _test_with_autocorrect(config, "todo-backend", tmp_path, repo_type)
        assert "command" not in run_task.call_args.kwargs, repo_type



def test_commit_push_blocked_when_a_secret_is_staged(config):
    from opencode_pipeline.secret_scan import SecretScanOutcome
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    outcome = SecretScanOutcome(blocked="1 secret(s) détecté(s) dans le diff", note="🔑 note", findings=1, scanned=True)
    with patch("opencode_pipeline.pipeline.scan_staged_secrets", return_value=outcome):
        results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)])
    assert results[0]["status"] == "secret_detected"
    commit.assert_not_called()
    assert not gitlab.mrs


def test_commit_push_continues_on_non_blocking_secret_warning(config):
    from opencode_pipeline.secret_scan import SecretScanOutcome
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    with patch("opencode_pipeline.pipeline.scan_staged_secrets", return_value=SecretScanOutcome(note="🔑 avertissement")):
        results, commit = _run_commit_push(config, gitlab, telegram, ["todo-backend"], [_desc(1)])
    assert results[0]["status"] == "mr_created"
    commit.assert_called_once()



# ---------------------------------------------------------------------------
# Lot 17 : provenance des issues (qui a posé status::todo, qui a réécrit la description)
# ---------------------------------------------------------------------------

def _label_add(user, created_at="2026-10-01T10:00:00Z", label="status::todo"):
    return {"action": "add", "label": {"name": label}, "user": {"username": user}, "created_at": created_at}


def test_issue_relabelled_todo_by_unlisted_member_is_not_executed(config, sample_issue):
    config.allowed_authors = ["alice"]
    gitlab = FakeGitLab([_issue_by(sample_issue, 9, "alice")])
    gitlab.label_events[9] = [_label_add("alice", "2026-10-01T10:00:00Z"), _label_add("mallory", "2026-10-02T10:00:00Z")]
    telegram = FakeTelegram()
    _, run_task = _run(config, gitlab, telegram)
    run_task.assert_not_called()
    assert gitlab.statuses_of(9) == []
    assert telegram.sent("mallory") and telegram.sent("status::todo")


def test_issue_description_rewritten_by_unlisted_member_is_not_executed(config, sample_issue):
    config.allowed_authors = ["alice"]
    gitlab = FakeGitLab([_issue_by(sample_issue, 9, "alice")])
    gitlab.system_notes[9] = [{"system": True, "body": "changed the description", "author": {"username": "mallory"},
                               "created_at": "2026-10-02T10:00:00Z", "id": 5}]
    _, run_task = _run(config, gitlab, FakeTelegram())
    run_task.assert_not_called()


def test_issue_relabelled_by_the_pipeline_account_is_still_executed(config, sample_issue):
    config.allowed_authors = ["alice"]
    gitlab = FakeGitLab([_issue_by(sample_issue, 9, "alice")])
    gitlab.label_events[9] = [_label_add("pipeline-bot")]
    _, run_task = _run(config, gitlab, FakeTelegram())
    assert run_task.call_count == 1


def test_provenance_check_can_be_disabled(config, sample_issue):
    config.allowed_authors = ["alice"]
    config.issue_provenance_check = False
    gitlab = FakeGitLab([_issue_by(sample_issue, 9, "alice")])
    gitlab.label_events[9] = [_label_add("mallory")]
    _, run_task = _run(config, gitlab, FakeTelegram())
    assert run_task.call_count == 1

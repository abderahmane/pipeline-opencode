"""Branche de départ d'une issue : validation côté pipeline (refus explicite, jamais de repli sur main)."""
from __future__ import annotations

import pytest
from test_lot32_reprise_issue import FakeGitLab, FakeTelegram, _run

from opencode_pipeline.pipeline import _start_branch_problem


def _task(name=None):
    task = {"row_number": 7, "Repo": "videos-short", "Description": "d", "Prompt": "p"}
    if name is not None:
        task["StartBranch"] = name
    return task


def test_sans_branche_de_depart_rien_a_valider():
    assert _start_branch_problem(_task(), 1) is None
    assert _start_branch_problem(_task(""), 3) is None   # lot de plusieurs tâches mais aucune branche demandée


def test_branche_du_pipeline_acceptee():
    assert _start_branch_problem(_task("feat_resume_issue12"), 1) is None
    assert _start_branch_problem(_task("feat_ajout-export_261028010203_ab12cd34"), 1) is None


def test_refusee_dans_un_lot_de_plusieurs_taches():
    assert "lot de plusieurs tâches" in _start_branch_problem(_task("feat_x"), 2)


@pytest.mark.parametrize("nom", ["main", "develop", "release/1.0", "feature_x"])
def test_refusee_si_ce_n_est_pas_une_branche_du_pipeline(nom):
    assert "pas une branche du pipeline" in _start_branch_problem(_task(nom), 1)


@pytest.mark.parametrize("nom", ["--detach", "feat_a..b", "feat_a b", "feat_x.lock", "feat_x/"])
def test_refusee_si_nom_invalide_pour_git(nom):
    assert "refusée" in _start_branch_problem(_task(nom), 1)


# --- flux complet : run_pipeline avec une issue portant « Branche de départ » -------------------------------

def _issue_depart(corps_avant="Branche de départ : feat_ancien_261028_ab12\n\n", iid=9):
    return {
        "iid": iid,
        "labels": ["status::todo", "repo::todo-backend"],
        "description": corps_avant + "## Description\nCorriger le retour\n\n## Prompt\nCorrige les remarques.",
        "title": "Correction 1/2 : Endpoint ping", "milestone": None, "state": "opened",
    }


def test_le_travail_repart_de_la_branche_du_remote(config):
    gitlab, telegram = FakeGitLab([_issue_depart()]), FakeTelegram()
    checkout, _, gen, _ = _run(config, gitlab, telegram)
    assert checkout.call_args.args[1] == "feat_ancien_261028_ab12"       # pas un nouveau nom de branche
    assert checkout.call_args.kwargs.get("start_from_remote") is True    # récupérée depuis le remote
    gen.assert_not_called()


def test_le_prompt_est_enrichi_du_travail_deja_present(config):
    gitlab, telegram = FakeGitLab([_issue_depart()]), FakeTelegram()
    _, run_task_mock, _, summary = _run(config, gitlab, telegram, work_summary="## Reprise\nCommits déjà présents :")
    summary.assert_called_once()
    assert "Commits déjà présents" in run_task_mock.call_args.args[1]
    assert "feat_ancien" not in run_task_mock.call_args.args[1]          # la ligne de branche n'est pas du prompt


def test_sans_branche_de_depart_le_comportement_est_inchange(config):
    gitlab, telegram = FakeGitLab([_issue_depart("")]), FakeTelegram()
    checkout, _, gen, summary = _run(config, gitlab, telegram)
    assert checkout.call_args.args[1] == "feat_genere_xyz"
    assert "start_from_remote" not in checkout.call_args.kwargs
    summary.assert_not_called()


def test_branche_main_refusee_issue_en_erreur_sans_toucher_git(config):
    gitlab, telegram = FakeGitLab([_issue_depart("Branche de départ : main\n\n")]), FakeTelegram()
    checkout, run_task_mock, _, _ = _run(config, gitlab, telegram)
    checkout.assert_not_called()
    run_task_mock.assert_not_called()
    assert any(st[1] == "status::error" for st in gitlab.statuses)       # l'issue le dit clairement
    assert any("pas une branche du pipeline" in note[1] for note in gitlab.notes)

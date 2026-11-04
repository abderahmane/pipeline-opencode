"""Statuts d'issues paramétrables (STATUS_LABEL_*) : défauts inchangés, validation, adaptation des messages."""
import pytest

from opencode_pipeline import gitlab_client, statuses


def test_defauts_historiques():
    labels = statuses.load({})
    assert (labels.todo, labels.in_progress, labels.to_test, labels.error) == (
        "status::todo", "status::in_progress", "status::to_test", "status::error")
    assert statuses.localize("Remets `status::todo`", labels) == "Remets `status::todo`"


def test_libelles_personnalises_et_espaces_retires():
    labels = statuses.load({"STATUS_LABEL_TODO": " statut::a_faire ", "STATUS_LABEL_ERROR": "statut::erreur"})
    assert labels.todo == "statut::a_faire"
    assert labels.error == "statut::erreur"
    assert labels.in_progress == "status::in_progress"


@pytest.mark.parametrize("env", [
    {"STATUS_LABEL_TODO": "   "},
    {"STATUS_LABEL_TODO": "a,b"},
    {"STATUS_LABEL_TODO": "x" * 256},
    {"STATUS_LABEL_TODO": "a\nb"},
    {"STATUS_LABEL_TODO": "statut::x", "STATUS_LABEL_ERROR": "STATUT::X"},
    {"STATUS_LABEL_TO_TEST": "status::todo"},
])
def test_libelles_invalides_refuses(env):
    with pytest.raises(statuses.StatusLabelError):
        statuses.load(env)


def test_variable_vide_retombe_sur_le_defaut():
    assert statuses.load({"STATUS_LABEL_TODO": ""}).todo == "status::todo"


def test_localize_remplace_en_une_passe():
    labels = statuses.load({"STATUS_LABEL_TODO": "status::todo_now", "STATUS_LABEL_ERROR": "ko"})
    texte = "remets `status::todo` ; passée en `status::error` ; `status::in_progress` ; status::todo_now"
    assert statuses.localize(texte, labels) == (
        "remets `status::todo_now` ; passée en `ko` ; `status::in_progress` ; status::todo_now")


def test_famille_de_statuts():
    labels = statuses.load({"STATUS_LABEL_TODO": "statut::a_faire"})
    assert labels.is_status("statut::a_faire")
    assert labels.is_status("status::backlog")  # même scope que les autres libellés par défaut
    assert labels.is_status("statut::autre")
    assert not labels.is_status("repo::videos-short")


def test_issue_to_task_utilise_le_libelle_todo(monkeypatch):
    monkeypatch.setattr(statuses, "TODO", "statut::a_faire")
    issue = {"iid": 7, "title": "T", "description": "## Description\nd\n## Prompt\np", "labels": ["statut::a_faire"]}
    assert gitlab_client.issue_to_task(issue) is not None
    issue["labels"] = ["status::todo"]
    assert gitlab_client.issue_to_task(issue) is None

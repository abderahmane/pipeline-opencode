"""Aiguillage par repo : issues et statuts restent sur GitLab, le CODE (branche, MR/PR, note de revue) va sur la
forge du repo. Les repos listés dans GITHUB_REPOS passent par GitHub ; tous les autres, et tout le reste de l'API
(issues, labels, notes d'issue, captures), par le client GitLab inchangé."""
from __future__ import annotations

from typing import Any


class ForgeRouter:
    """Se comporte comme le client GitLab ; ne redirige que les cinq appels « code » dont le projet
    (« namespace/repo », clé construite par le pipeline) est déclaré sur GitHub."""

    def __init__(self, gitlab: Any, github: Any, projects: dict[str, str]) -> None:
        self._gitlab = gitlab
        self._github = github
        self._projects = dict(projects)   # « namespace/repo » GitLab -> « propriétaire/repo » GitHub

    def __getattr__(self, name: str) -> Any:
        return getattr(self._gitlab, name)

    def _pick(self, project: str) -> tuple[Any, str]:
        target = self._projects.get(project)
        return (self._github, target) if target else (self._gitlab, project)

    def list_open_merge_requests(self, project: str, target_branch: str, author_username: str | None = None) -> list[dict] | None:
        client, name = self._pick(project)
        author = author_username
        if client is self._github and author_username:
            # Le filtre d'auteur du pipeline est un compte GitLab ; sur GitHub, c'est le compte du token GitHub.
            try:
                author = client.current_username() or None
            except Exception:  # noqa: BLE001 — sans filtre d'auteur : bloque davantage, jamais moins
                author = None
        return client.list_open_merge_requests(name, target_branch, author)

    def branch_head(self, project: str, branch: str) -> tuple[str, str | None]:
        client, name = self._pick(project)
        return client.branch_head(name, branch)

    def branch_exists(self, project: str, branch: str) -> bool | None:
        client, name = self._pick(project)
        return client.branch_exists(name, branch)

    def create_merge_request(self, project: str, source_branch: str, target_branch: str, title: str,
                             description: str, draft: bool) -> dict:
        client, name = self._pick(project)
        return client.create_merge_request(name, source_branch, target_branch, title, description, draft)

    def post_merge_request_note(self, project: str, mr_iid: int, body: str) -> None:
        client, name = self._pick(project)
        client.post_merge_request_note(name, mr_iid, body)

"""Route les opérations CODE vers GitLab, GitHub, Bitbucket, Gitea et Azure.

Le tracker des issues (GitLab, GitHub, Jira, fichier) reste indépendant.
"""
from __future__ import annotations

from typing import Any


class ForgeRouter:
    """Se comporte comme le client GitLab ; ne redirige que les cinq appels « code » dont le projet
    (« namespace/repo », clé construite par le pipeline) est déclaré sur GitHub."""

    def __init__(self, gitlab: Any, github: Any, projects: dict[str, str], issues: Any = None,
                 *, bitbucket: Any = None, bitbucket_projects: dict[str, str] | None = None,
                 gitea: Any = None, gitea_projects: dict[str, str] | None = None,
                 azure: Any = None, azure_projects: dict[str, str] | None = None) -> None:
        self._gitlab = gitlab
        self._github = github
        self._issues = issues             # tracker d'issues (Jira) ; None : les issues restent sur GitLab
        self._projects = dict(projects)   # « namespace/repo » GitLab -> « propriétaire/repo » GitHub
        self._bitbucket = bitbucket
        self._bitbucket_projects = dict(bitbucket_projects or {})
        self._gitea, self._gitea_projects = gitea, dict(gitea_projects or {})
        self._azure, self._azure_projects = azure, dict(azure_projects or {})
        keys: set[str] = set()
        for mapping in (self._projects, self._bitbucket_projects, self._gitea_projects, self._azure_projects):
            if keys & set(mapping):
                raise ValueError("Dépôt déclaré simultanément sur plusieurs forges")
            keys.update(mapping)

    def __getattr__(self, name: str) -> Any:
        # Tout ce qui n'est pas un appel « code » : issues, statuts, notes, captures -> tracker (Jira) ou GitLab.
        return getattr(self._issues if self._issues is not None else self._gitlab, name)

    def _pick(self, project: str) -> tuple[Any, str]:
        if project in self._gitea_projects:
            return self._gitea, self._gitea_projects[project]
        if project in self._azure_projects:
            return self._azure, self._azure_projects[project]
        if project in self._bitbucket_projects:
            return self._bitbucket, self._bitbucket_projects[project]
        target = self._projects.get(project)
        return (self._github, target) if target else (self._gitlab, project)

    def list_open_merge_requests(self, project: str, target_branch: str, author_username: str | None = None) -> list[dict] | None:
        client, name = self._pick(project)
        author = author_username
        if author_username and (client in (self._github, self._bitbucket, self._gitea, self._azure)
                                or self._issues is not None):
            # Le filtre d'auteur vient du compte du tracker (GitLab, ou Jira) : il faut le compte du token de la
            # forge qui héberge le code (GitHub, ou GitLab quand les issues sont sur Jira).
            try:
                author = client.current_username() or None
            except Exception:  # noqa: BLE001 — sans filtre d'auteur : bloque davantage, jamais moins
                author = None
        found: list[dict] | None = client.list_open_merge_requests(name, target_branch, author)
        return found

    def branch_head(self, project: str, branch: str) -> tuple[str, str | None]:
        client, name = self._pick(project)
        head: tuple[str, str | None] = client.branch_head(name, branch)
        return head

    def branch_exists(self, project: str, branch: str) -> bool | None:
        client, name = self._pick(project)
        exists: bool | None = client.branch_exists(name, branch)
        return exists

    def create_merge_request(self, project: str, source_branch: str, target_branch: str, title: str,
                             description: str, draft: bool) -> dict:
        client, name = self._pick(project)
        created: dict = client.create_merge_request(name, source_branch, target_branch, title, description, draft)
        return created

    def post_merge_request_note(self, project: str, mr_iid: int, body: str) -> None:
        client, name = self._pick(project)
        client.post_merge_request_note(name, mr_iid, body)

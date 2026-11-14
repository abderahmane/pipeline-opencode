# Bitbucket Cloud dans OpenCode Pipeline

Bitbucket Cloud est une **forge de code** supplémentaire : clone/fetch/push, contrôle des branches, création et commentaires sur les pull requests **en brouillon**. GitLab et GitHub restent disponibles.

> Bitbucket Cloud a supprimé ses *Issues* natives en août 2026. Les tâches doivent rester dans GitLab Issues (`ISSUE_TRACKER=gitlab`), GitHub Issues (`github`), Jira (`jira`) ou un fichier Markdown (`--task-file`). Bitbucket Data Center n'est pas pris en charge.

## Configuration

```dotenv
REPOS=api:python,web:node
GITHUB_REPOS=web
BITBUCKET_REPOS=api
BITBUCKET_WORKSPACE=mon-workspace
BITBUCKET_TOKEN=              # À placer uniquement dans .env local non versionné
ISSUE_TRACKER=github
GITHUB_ISSUES_REPO=mon-compte/mes-taches
```

Les noms de `BITBUCKET_REPOS` doivent déjà figurer dans `REPOS` (ou son alias `GITLAB_REPOS`). Les deux sélections `GITHUB_REPOS` et `BITBUCKET_REPOS` sont exclusives. Sans sélection, les autres dépôts utilisent GitLab.

Token **Bitbucket Cloud API** ou **repository/workspace access token** : droits *Repositories: Read/Write* et *Pull requests: Read/Write*. Le token est transmis à l'API REST via `Authorization: Bearer`, et à Git via un `credential.helper` temporaire (`username=x-token-auth`) ; il n'apparaît jamais dans l'URL du dépôt. Les anciens app passwords ne sont plus pris en charge par Atlassian.

Pour le pipeline sous Docker avec egress Squid, `docker/egress-proxy/allowlist.txt` autorise `.bitbucket.org` **pour le pipeline seulement**. Redémarre le service proxy après application du patch.

## Limite CI

Les scripts existants de clonage/sonde dans les deux workflows GitHub Actions ciblent encore les issues et les dépôts GitLab. Pour une exécution Bitbucket, utiliser le pipeline local avec les dépôts déjà clonés, ou adapter les workflows de provisionnement séparément. Cette intégration n'affirme pas rendre les workflows CI multi-forges.

## Vérifications

```bash
python -m pytest -q tests/test_bitbucket.py
python main.py --check-config
```

Ne publie jamais `BITBUCKET_TOKEN`, `.env`, ou les fichiers d'authentification dans Git. Le test d'accès en lecture ne prouve pas les droits d'écriture : valider un push et une PR de brouillon sur un dépôt de test avant usage réel.

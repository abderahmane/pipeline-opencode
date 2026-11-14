# Hébergeurs de dépôts — OpenCode Pipeline

Le *tracker* des tâches et la *forge du code* sont indépendants. Les tâches proviennent de GitLab Issues, GitHub Issues, Jira, Linear, Azure Boards, Trello, Asana, ClickUp (voir [TRACKERS.md](TRACKERS.md)) ou `--task-file`. Le pipeline sélectionne la forge pour les **branches, push, PR/MR et commentaires** selon le nom du dépôt dans `REPOS`.

| Hébergeur | Variable de sélection | Support |
|---|---|---|
| GitLab.com ou **GitLab auto-hébergé** | Par défaut (aucun autre sélecteur) | Existant : Git HTTPS + API v4 |
| GitHub.com | `GITHUB_REPOS` | Existant |
| **Bitbucket Cloud** | `BITBUCKET_REPOS` | Existant — voir [BITBUCKET.md](BITBUCKET.md) |
| **Gitea / Forgejo** | `GITEA_REPOS` | Nouveau — API v1 et Git HTTPS |
| **Azure DevOps Services (cloud)** | `AZURE_REPOS` | Nouveau — API REST 7.1 et Git HTTPS |

Les noms apparaissant dans `*_REPOS` doivent exister dans `REPOS` (ou `GITLAB_REPOS`, alias historique). **Un dépôt ne peut être déclaré sur plusieurs forges.** Les dépôts doivent déjà être clonés sous `DATA_DIR` ; les workflows GitHub Actions de provisionnement automatique restent spécifiques à GitLab et ne sont pas transformés en workflows multi-forges par ce patch.

## Exemple avec Gradle

```dotenv
REPOS=api:gradle,frontend:node,service:python,legacy:spring
ISSUE_TRACKER=github
GITHUB_ISSUES_REPO=mon-organisation/taches
GITHUB_TOKEN=...             # droits Issues sur le dépôt qui porte les tâches

GITEA_REPOS=api
GITEA_URL=https://forge.entreprise.example
GITEA_OWNER=mon-equipe
GITEA_USERNAME=robot
GITEA_TOKEN=...

AZURE_REPOS=service
AZURE_ORGANIZATION=mon-organisation
AZURE_PROJECT=plateforme
AZURE_TOKEN=...

BITBUCKET_REPOS=frontend
BITBUCKET_WORKSPACE=mon-workspace
BITBUCKET_TOKEN=...

# legacy reste sur GITLAB_URL, par défaut https://gitlab.com
GITLAB_URL=https://gitlab.entreprise.example
GITLAB_NAMESPACE=mon-equipe
GITLAB_TOKEN=...
DRY_RUN=true
```

> Le routage ne change **pas** les commandes de build. Un projet `gradle` utilise la chaîne Gradle existante, quelle que soit sa forge.

## Gitea et Forgejo

- `GITEA_URL` : **HTTPS uniquement**, hôte explicite, préfixe d'installation facultatif, sans identifiant ni jeton ; certificat TLS vérifiable dans le conteneur. Ne pas utiliser d'instance sans chiffrement.
- `GITEA_OWNER` : compte ou organisation propriétaire des dépôts sélectionnés ; `GITEA_USERNAME` : compte Git HTTPS correspondant au jeton.
- `GITEA_TOKEN` : jeton limité aux droits de lecture/écriture du dépôt et des PR/commentaires ; API : `Authorization: token ...` ; Git : credential helper temporaire, **jamais dans l'URL**.
- Pour une PR en brouillon, le pipeline préfixe le titre `WIP: ` (convention par défaut de Gitea/Forgejo). Si l'instance a personnalisé ses préfixes WIP, l'écriture échoue en sécurité lorsqu'une PR créée ne se révèle pas brouillon. Configurer l'instance pour accepter `WIP:`.
- Un seul serveur Gitea ou Forgejo par configuration de pipeline. Pas de clonage SSH dans ce mode.

Documentation API : <https://docs.gitea.com/api/operations/repo-create-pull-request/> ; convention WIP : <https://docs.gitea.com/usage/issues-prs/pull-request/>.

## Azure DevOps Repos

- **Azure DevOps Services** (`https://dev.azure.com`), pas Azure DevOps Server local.
- `AZURE_ORGANIZATION`, `AZURE_PROJECT` : une organisation et un projet fixes ; `AZURE_REPOS` désigne leurs dépôts.
- `AZURE_TOKEN` : PAT limité à *Code (Read & Write)* et aux opérations de revue/PR. L'API REST passe par HTTPS Basic avec mot de passe PAT ; Git utilise un helper sans identifiants dans le remote.
- Les PR sont créées avec `isDraft: true` et sont relues avant publication. Pas de fusion automatique.

Documentation API : <https://learn.microsoft.com/en-us/rest/api/azure/devops/git/pull-requests/create?view=azure-devops-rest-7.1>.

## GitLab auto-hébergé

Le code supportait **déjà** `GITLAB_URL` : URL HTTPS de l'instance, avec port et préfixe d'installation si nécessaire. L'API, les liens de MR, les contrôles et les remotes Git utilisent cette même valeur. Aucun nouveau client GitLab n'est nécessaire.

L'instance doit être accessible depuis le réseau Docker (certificat TLS de confiance). Si `GITLAB_URL` ne pointe plus vers GitLab.com, remplacer `.gitlab.com` dans l'allowlist Squid par **l'hôte exact**. Pour un port HTTPS non standard, adapter aussi `SSL_ports` et `Safe_ports` de `docker/egress-proxy/squid.conf` après revue de sécurité.

## Réseau et sécurité

Le pipeline sortant passe par Squid. L'allowlist par défaut contient `dev.azure.com`, mais **pas** ton instance Gitea/Forgejo ou GitLab privé : ajouter explicitement les hôtes nécessaires dans `docker/egress-proxy/allowlist.txt` (pas de suffixe générique). Redémarrer **uniquement** `egress-proxy` après édition. Le réseau de l'agent doit conserver sa liste plus stricte.

Ne jamais committer `.env` ni des jetons. Les nouveaux jetons sont retirés des environnements non fiables, redigés dans les logs, et transmis aux sous-processus Git par un credential helper temporaire. Un succès de tests mockés ne remplace pas un test réel en `DRY_RUN=true`, puis un essai avec des droits limités avant de permettre les écritures.

## Vérification sans image Docker

```bash
python3 -m pytest -q tests/test_gitea_forgejo.py tests/test_azure_repos.py tests/test_bitbucket.py tests/test_gitlab_instance.py
```

Les clients API refusent les redirections, contrôlent les dépôts et liens de PR, empêchent les doublons et n'effectuent pas de second POST aveugle après un résultat réseau ambigu.

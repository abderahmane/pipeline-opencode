# Sources de tâches supplémentaires

Ce module ajoute **Linear**, **Azure DevOps Boards**, **Trello**, **Asana** et **ClickUp** comme sources de tâches (`ISSUE_TRACKER`). Le routage des dépôts de **code** (GitLab, GitHub, Bitbucket Cloud, Gitea/Forgejo, Azure Repos) reste indépendant : une carte Trello peut produire une PR GitHub, par exemple.

## État et limites de sécurité

Les clients savent **lire les tâches**, filtrer les labels `STATUS_LABEL_TODO`, poser/enlever les labels de statut et poster des commentaires. Ils contrôlent que les tâches appartiennent au projet/équipe/tableau/liste configuré et vérifient l'empreinte du titre/texte avant et après la transition qui autorise l'IA.

**Attention :** ils ne fournissent **pas encore** un historique d'édition suffisamment complet pour garantir la politique `ISSUE_PROVENANCE_CHECK=true` (qui vérifie également l'auteur du dernier changement de description et celui du label d'autorisation). Pour éviter d'affaiblir silencieusement cette protection :

- Les cinq trackers sont **refusés en production**, même si `ISSUE_PROVENANCE_CHECK=false`.
- Ils sont utilisables pour **essais dev/test**, avec `ISSUE_PROVENANCE_CHECK=false` **explicitement** et `ALLOWED_AUTHORS` non vide ; cette politique vérifie l'auteur actuel et l'empreinte avant exécution, **mais pas les auteurs des éditions antérieures**.
- Le contrôle d'édition ne remplace pas l'audit de provenance : un collaborateur non autorisé pouvant modifier une tâche d'un auteur autorisé représente un risque. Utiliser un projet privé avec un petit nombre de rédacteurs de confiance.
- `DRY_RUN=true` est recommandé pour le premier essai, puis revalider les jetons, permissions, périmètres, listes et tags. Aucun test réel sur des comptes SaaS n'a été réalisé dans ce patch.

Les pièces jointes de preuve PNG ne sont pas encore implémentées pour ces sources : une tentative échoue explicitement. Les workflows GitHub Actions qui cherchent/clonent les dépôts restent configurés pour GitLab, indépendamment de ces adaptateurs ; lancer d'abord le pipeline depuis un environnement où les dépôts sont déjà clonés.

## Contrat des tâches

Chaque tâche doit contenir le label **`status::todo`**, un label **`repo::nom-de-repo`** et une description, idéalement structurée ainsi :

```markdown
## Description
Ajouter la vérification de l'API.

## Prompt
Créer les tests puis corriger la route.

## Critères d'acceptation
- Les tests passent.
```

Les libellés sont personnalisables par `STATUS_LABEL_TODO`, `STATUS_LABEL_IN_PROGRESS`, `STATUS_LABEL_TO_TEST`, `STATUS_LABEL_ERROR`. Les autres labels et tags sont conservés. **Précréer** les statuts côté fournisseur quand ils requièrent un identifiant (Linear, Trello, Asana) ; dans Asana, les identifiants GID des quatre tags de statut sont obligatoires.

## Configuration `.env` (ne pas versionner les jetons)

Choisir **une seule** valeur pour `ISSUE_TRACKER` parmi les cinq nouvelles sources. Configurer aussi la forge de code sélectionnée via `REPOS`, `GITHUB_REPOS`, `BITBUCKET_REPOS`, etc.

```dotenv
# Expérimentation uniquement : projet privé, auteurs de confiance
SECURITY_PROFILE=dev
DRY_RUN=true
ISSUE_PROVENANCE_CHECK=false
ALLOWED_AUTHORS=alice

# Linear (GraphQL : une équipe unique ; ID ENG-42 -> --issue 42)
ISSUE_TRACKER=linear
LINEAR_API_KEY=
LINEAR_TEAM_KEY=ENG
LINEAR_TEAM_ID=00000000-0000-0000-0000-000000000001

# Azure Boards (un seul projet ; IDs numériques Work Item)
# ISSUE_TRACKER=azure_boards
# AZURE_ORGANIZATION=mon-organisation
# AZURE_PROJECT=ma-plateforme
# AZURE_BOARDS_TOKEN=    # à défaut AZURE_TOKEN, avec autorisation Work Items

# Trello (un seul tableau ; ID carte hexadécimal converti en entier pour le pipeline)
# ISSUE_TRACKER=trello
# TRELLO_KEY=
# TRELLO_TOKEN=
# TRELLO_BOARD_ID=0123456789abcdef01234567

# Asana (un projet unique ; GIDs des tags existants)
# ISSUE_TRACKER=asana
# ASANA_TOKEN=
# ASANA_PROJECT_GID=
# ASANA_TODO_TAG_GID=
# ASANA_IN_PROGRESS_TAG_GID=
# ASANA_TO_TEST_TAG_GID=
# ASANA_ERROR_TAG_GID=

# ClickUp (une liste unique ; IDs alphanumériques convertis en base 36)
# ISSUE_TRACKER=clickup
# CLICKUP_TOKEN=
# CLICKUP_LIST_ID=
```

Pour Trello, `--issue` attend l'identifiant entier correspondant au numéro hexadécimal de la carte, et non le `idShort` affiché. Pour ClickUp, il attend la représentation décimale de l'identifiant base 36 ; l'utilisation normale sans `--issue` sélectionne directement les tâches `status::todo`.

## Réseau / authentification

Le pipeline communique via HTTPS avec les hôtes fixes ci-dessous :

| Tracker | Hôte HTTPS | Authentification |
|---|---|---|
| Linear | `api.linear.app` | `Authorization: API_KEY` |
| Azure Boards | `dev.azure.com` | PAT en HTTP Basic, ou `AZURE_TOKEN` existant |
| Trello | `api.trello.com` | `Authorization: OAuth oauth_consumer_key, oauth_token` |
| Asana | `app.asana.com` | Bearer token |
| ClickUp | `api.clickup.com` | Authorization token |

Les quatre nouveaux hôtes ont été ajoutés à `docker/egress-proxy/allowlist.txt` (Azure était déjà autorisé). Retirer les hôtes inutilisés et redémarrer Squid seulement après avoir adapté la configuration ; **ne pas** ajouter les secrets à la liste d'environnement autorisé pour l'agent. Les réponses 3xx sont refusées sans suivre les redirections. L'URL d'API n'est jamais dérivée du contenu d'une tâche.

## Vérification

Effectuer d'abord `python3 main.py --check-config`, puis tester en `DRY_RUN=true` ; exécuter `make test` avant une publication. Les tests du module simulent les API : aucune connexion réelle aux fournisseurs n'est revendiquée.

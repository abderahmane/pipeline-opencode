# OpenCode Pipeline

Pipeline Python qui transforme des tâches GitLab, GitHub ou Jira en modifications de code : **OpenCode** développe, les tests valident, les garde-fous contrôlent les changements, puis le pipeline peut publier une merge request ou une pull request. Il fonctionne principalement avec Docker Compose.

> Documentation complète et historique technique : **[GUIDE_COMPLET.md](GUIDE_COMPLET.md)**. Le contenu de l’ancien README y a été conservé intégralement.

## Fonctionnalités essentielles

- Traitement d’issues GitLab/GitHub/Jira, de fichiers de tâches ou, en mode d'expérimentation sécurisé, de Linear, Azure Boards, Trello, Asana et ClickUp ; prise en charge de plusieurs dépôts.
- Développement IA, tests adaptés au projet (Node, Angular, Spring/Maven, **Gradle**, Flutter, Python/pytest) et auto-correction avec budgets et limites.
- Contrôles de sécurité : validation de configuration, filtrage réseau, scan de secrets, revue et barrière avant publication.
- Exécution isolée avec Docker Compose, historique, notifications Telegram / Slack / e-mail et visualiseur des logs.
- Frameworks PHP, .NET, Go, Rust et Rails : commandes de tests dédiées ([guide](FRAMEWORKS.md)).
- Intégration facultative d’**OmniRoute** pour le routage des modèles IA.
- Code publié sur **GitLab (y compris auto-hébergé), GitHub, Bitbucket Cloud, Gitea/Forgejo ou Azure DevOps Repos** (voir [guide des forges](FORGES.md)).

## Démarrage rapide V2 (R12.1)

Sur Linux amd64 avec Docker local/cgroup v2, Git, Make et Python 3.11+ :

```bash
make build
make agent-up
make run-agent
```

Ces commandes installent et vérifient **OpenCode 2.3.0 + ECC 2.2.3** pour
un exercice hors ligne. Pour une tâche réelle, renseigner un profil V2,
restaurer les images admises et configurer un fournisseur local ; aucune
admission automatique d'une image reconstruite, aucun appel modèle implicite.
Voir **[Installation R12.0](docs/v2/R120-installation.md)** pour les deux
modes (reconstruction et restauration par digest), les prérequis et limites.
Le correctif de compatibilité Ollama R12.1 est intégré au runner local ; voir
**[Génération bornée R12.1](docs/v2/R121-ollama-compat.md)**.

Pour une tâche V2 réelle, le profil doit fournir `seconds` explicitement. Les options historiques V1 ne sont pas acceptées sur les commandes V2 principales : utilisez `RUNTIME=v1` ou les alias `*-v1`. Voir [R12.2](docs/v2/R122-audit-fixes.md).

## Traiter une issue GitLab (OpenCode 2)

Docker suffit sur macOS, Windows et Linux ARM ; cgroup v2 par défaut, v1 avec `PIPELINE_CGROUP_VERSION=1`.

```bash
make run-agent ISSUE=123                               # dry-run, sans IA
make run-agent ISSUE=123 DRY_RUN=false PUBLISH=true    # MR brouillon
```

Hôtes pris en charge et modèle de confiance : [LIVE Docker](docs/v2/LIVE-DOCKER.md).
Configuration, VM facultative, IPC et tests : [guide opérateur V2](docs/v2/OPERATEUR-V2.md).

[Workflow complet V2/V3 — Phases, agents et configuration](docs/v2/PIPELINE-WORKFLOW.md)

## Démarrage rapide V1 (historique)

Prérequis : Git, Docker et Docker Compose ; Python 3 pour le contrôle local de configuration. La première construction Docker peut télécharger des images volumineuses.

```bash
cp .env.example .env
# Renseigner les paramètres nécessaires dans .env ; ne jamais le committer.
python3 scripts/check_env.py
```

Pour construire et contrôler l’image (opérations potentiellement coûteuses en réseau) :

```bash
make build-v1
make smoke RUNTIME=v1
make test RUNTIME=v1
```

Pour préparer le proxy réseau et démarrer l’agent :

```bash
make agent-up-v1
```

Pour utiliser OmniRoute, configurer d’abord l’image locale vérifiée (`OMNIROUTE_IMAGE`) et les paramètres du fichier `.env.omniroute.example`, puis démarrer l’ensemble :

```bash
make agent-up-v1 OMNIROUTE=1
```

**Avant un premier traitement réel**, activer `DRY_RUN=true` et vérifier le profil de sécurité. Le mode de production exige des protections supplémentaires. Les configurations Docker cgroup v2 peuvent nécessiter un hôte Linux ; voir les limites dans les guides.

## Configuration des modèles

Les variables `MODEL_DEV`, `MODEL_FIX`, `ECC_MODEL*`, `ACCEPTANCE_MODEL` et `DESIGN_REVIEW_MODEL*` sont décrites dans [`.env.example`](.env.example). Les modèles `opencode/*` et ceux d’OmniRoute correspondent à des fournisseurs distincts : utiliser des identifiants effectivement accessibles dans le conteneur, avec les autorisations adaptées.

| Paramètre V2 | Valeur par défaut | Usage |
| --- | --- | --- |
| `DESIGN_REVIEW_MODE` | `strict` | `fast` fusionne les revues design/exigences, conserve la revue sécurité et limite les révisions à une. Voir [LIVE Docker](docs/v2/LIVE-DOCKER.md). |

Les paramètres et limites du pilote V2 C16 (commit IA, identité Git, qualification images et modèle central V3) sont détaillés dans [C16 — corrections et limites](V3_29_C16_CONSOLIDATION.md).

## Documentation

| Sujet | Référence |
|---|---|
| Installation détaillée, options CLI, configuration, ECC, sécurité et historique des décisions | [Guide complet](GUIDE_COMPLET.md) |
| Exploitation, incidents, durcissement et déploiement | [Guide d’exploitation](GUIDE_EXPLOITATION.md) |
| OmniRoute, relais Nginx, réseau Docker | [Guide OmniRoute](OMNIROUTE.md) |
| Hébergeurs de dépôts (GitLab, GitHub, Bitbucket, Gitea/Forgejo, Azure) | [Guide des forges](FORGES.md) |
| Sources de tâches (Linear, Azure Boards, Trello, Asana, ClickUp) | [Guide des trackers](TRACKERS.md) |
| Suivi des lots et changements techniques | [LOTS.md](LOTS.md) et [CHANGELOG.md](CHANGELOG.md) |
| Modèle de menace et tests adversariaux | [SECURITE_ADVERSARIALE.md](SECURITE_ADVERSARIALE.md) |
| Instructions pour les agents | [AGENTS.md](AGENTS.md) |
| Modes de revue `strict` (défaut) et `fast` (`DESIGN_REVIEW_MODE`), reprises LIVE | [LIVE Docker](docs/v2/LIVE-DOCKER.md) |
| Candidat V3, notifications, exploitation V2 | [Guide opérateur V2](docs/v2/OPERATEUR-V2.md) |
| PHP, .NET, Go, Rust, Ruby et prérequis de leurs SDK | [Guide frameworks](FRAMEWORKS.md) |

## Vérifications

`make test` exécute les tests Python et JavaScript dans une image Docker de test. Pour une vérification légère sans construction Docker, utiliser `python3 scripts/check_env.py` après configuration du `.env`.

Le dépôt ne doit contenir **aucun jeton, mot de passe, fichier `.env` rempli ni fichier d’authentification OpenCode**.

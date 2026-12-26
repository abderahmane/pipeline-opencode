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

### Issue GitLab réelle : lancement local V2 (V3 intégrée)

Renseigner dans le fichier opérateur `.env` les mêmes variables GitLab et
modèles que dans le workflow `pipeline-v2` (ne jamais committer les secrets).
Les variables de configuration déjà exportées dans le terminal ont priorité. Le fichier est lu
comme dotenv, jamais exécuté comme shell. Utiliser une nouvelle issue autorisée
`status::todo` et `repo::<nom>`, avec des critères d'acceptation.

```bash
make run-agent-v2 ISSUE=123                         # lecture réelle, sans IA
make run-agent-v2 ISSUE=123 DRY_RUN=false            # IA, tests, sans MR
make run-agent-v2 ISSUE=123 DRY_RUN=false PUBLISH=true # MR brouillon autorisée
```

`DRY_RUN=true` et `PUBLISH=false` sont les défauts ; leur combinaison
`DRY_RUN=true PUBLISH=true` est refusée. L’autorisation LIVE/publication
doit figurer explicitement sur la ligne make, jamais être héritée de V1. `V2_ENV_FILE=.env` est configurable
(chaîne vide : variables exportées uniquement). `ISSUE` ne se combine pas
avec `V2_CONFIG`. Sans issue, le comportement historique est conservé.
Le moteur Actions prépare les ressources selon `V2_AUTO_PREPARE` (défaut local
`true`), utilise les dépendances runtime verrouillées et écrit un nouveau
`pipeline-v2-summary.json` dans un répertoire temporaire privé affiché.

Le précontrôle d'une issue est possible sans Docker (accès GitLab nécessaire).
Le traitement LIVE exige toujours un contrôleur Linux amd64, Docker local et
cgroup v2, Compose et toutes les attestations du moteur. Sur Mac Intel/ARM,
Windows ou Linux ARM, utiliser si disponible une VM **Linux amd64** locale
qui satisfait ces prérequis. Le mode installateur hors ligne et
`PIPELINE_CGROUP_REQUIRED=false` n'autorisent pas un LIVE sans confinement.
Aucun repli V1, aucune publication implicite, aucune qualification LIVE
automatique. Les secrets ne sont pas passés en arguments de commande.

### Backend VM locale (Mac Intel et autres postes)

Le backend `V2_BACKEND=vm` utilise un contrôleur Linux amd64 indépendant dans
une VM préparée : SSH exclusivement sur 127.0.0.1, clé hôte vérifiée, même
révision committée et checkout propre, configuration privée dans la VM,
sans transfert automatique de sources ni de tokens. Le défaut `native`
maintient le comportement précédent ; `auto` sélectionne la VM uniquement
en LIVE hors Linux amd64 lorsque son utilisateur et checkout sont configurés.
Consulter le [guide VM locale](docs/v2/VM-LOCAL.md) pour l'installation et les
paramètres `V2_VM_*`.

```bash
make run-agent-v2 ISSUE=159 V2_BACKEND=vm
make run-agent-v2 ISSUE=159 V2_BACKEND=vm DRY_RUN=false PUBLISH=true
```

Un succès de publication exige un rapport de la MR effectivement vérifiée
par le moteur. Une interruption de la connexion ne provoque aucune relance
automatique ; contrôler le rapport dans la VM et GitLab avant toute reprise.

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

## Candidat V3 — extensions facultatives V3.8 à V3.29 C5

Le socle V3.0–V3.7 reste distinct de V1/V2. Les extensions sont disponibles dans les modules Python V3 du répertoire `scripts/` et leurs guides `V3_*.md`. Les exemples `v3-central-config.example.json`, `v3-orchestrator.example.json`, `v3-transaction-journal.example.json` et `v3-audit-handoff.example.json` désactivent les nouvelles interfaces par défaut. Le runner historique n'est pas automatiquement raccordé à ces interfaces ; aucun lancement, basculement, publication ou appel fournisseur n'est autorisé par leur seule configuration.

Les lots V3.8–V3.14 sont une [reconstruction locale sur notes fonctionnelles](V3_08_14_RECONSTRUCTION.md), non les sources historiques originales.

Voir [l'état de consolidation V3](V3_INTEGRATION_STATUS.md), [la configuration centrale C2](V3_29_C2_CENTRAL_CONFIG.md) et [l'orchestrateur C3](V3_29_C3_ORCHESTRATOR.md). Les tests Ed25519 utilisent `cryptography` verrouillé dans les dépendances de développement ; le compilateur TypeScript de qualification est verrouillé séparément dans le sous-répertoire `v3_qualification_tools` de `scripts/`. Ne pas confondre réussite hors ligne et qualification de production. Le [runner opérationnel C9/C10](V3_29_OPERATIONAL_RUNNER.md) propose six inspections locales facultatives et une interface de maintenance distincte (tableau de bord historique, mémoire, sauvegarde de contrôle, audit signé et dépendances publiques), désactivées par défaut, sans autoriser l’inférence ni la publication.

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
| PHP, .NET, Go, Rust, Ruby et prérequis de leurs SDK | [Guide frameworks](FRAMEWORKS.md) |

## Vérifications

`make test` exécute les tests Python et JavaScript dans une image Docker de test. Pour une vérification légère sans construction Docker, utiliser `python3 scripts/check_env.py` après configuration du `.env`.

Le dépôt ne doit contenir **aucun jeton, mot de passe, fichier `.env` rempli ni fichier d’authentification OpenCode**.

## Notifications

Telegram est conservé. Slack (webhook entrant) et l'e-mail (API HTTPS Resend)
s'activent indépendamment avec `SLACK_WEBHOOK_URL`, `RESEND_API_KEY`,
`EMAIL_FROM` et `EMAIL_TO` dans le `.env` local. Sans ces valeurs, rien ne
change. Les messages de tâche, erreurs et récapitulatifs sont dupliqués vers
les canaux activés ; `DRY_RUN=true` simule les envois internes (les alertes de statut GitHub Actions restent réelles, comme Telegram). Le plafond
`TELEGRAM_MAX_MESSAGES_PER_RUN` s'applique également aux canaux supplémentaires,
avec exception pour le récapitulatif final.

Le domaine SMTP n'est pas ouvert : e-mail via `api.resend.com` et Slack via
`hooks.slack.com` sont autorisés **uniquement pour le conteneur pipeline** dans
`docker/egress-proxy/allowlist.txt`. Après modification de la liste, redémarrer
le proxy. Ne jamais fournir ces identifiants au service `agent`.

### IPC local V2 intégré : transport candidat

Le contrôleur hôte de référence accepte `IpcController(..., transport="auto")`
(valeur par défaut), `"seqpacket"` (pas de repli) ou `"stream"` (trames
bornées, canal Unix privé hérité). Le mode auto conserve SEQPACKET lorsque
pris en charge et ne se replie que sur une erreur de capacité du noyau.
Aucune écoute réseau, aucun changement de preuve de nettoyage et aucun
remboursement de réservation sur perte de connexion. Les descripteurs
auxiliaires, trames partielles, tailles invalides et replays restent refusés.
Ce transport ne qualifie pas un backend de confinement : les contrôles LIVE
Linux, et le bootstrap de référence Linux avec SO_PEERCRED/MSG_CMSG_CLOEXEC,
restent stricts. Windows sans recvmsg reste refusé.

### Tests de V2 (V3 intégrée) sur un poste opérateur

Utiliser un environnement virtuel **extérieur au dépôt** : la qualification
inspecte réellement le contenu de l'arbre et refuse les liens symboliques.
Ne pas neutraliser ce contrôle et ne pas supprimer les métadonnées de
sous-modules d'un dépôt actif pour contourner le refus. Utiliser un clone
propre, sans métadonnées de sous-modules non admises, pour la recette Q0/Q8.

    python3 -m venv "$HOME/.venvs/opencode-v2"
    source "$HOME/.venvs/opencode-v2/bin/activate"
    python -m pip install --require-hashes --only-binary=:all: -r requirements-dev.lock
    python -m pip check
    make test-v2 PYTHON=python PYTEST_ARGS="-q -ra --junitxml=$HOME/qualification-v2.xml"

Les fixtures LIVE simulées ne font aucun appel fournisseur : leur simulation
du drapeau hôte Linux est limitée au module sous test. Cela ne valide pas
l'exécution LIVE sur Mac ni Windows. Les tests de refus demeurent actifs.
Les tests de collisions utilisent les archives même si le système de fichiers
ne peut pas matérialiser deux noms équivalents. Un test ignoré reste indiqué
comme tel. Git, Node.js et OpenSSL doivent fonctionner sur l'hôte ; vérifier
leurs versions avec `git --version`, `node --version` et `openssl version`.
Le bootstrap du benchmark Linux avec SO_PEERCRED et MSG_CMSG_CLOEXEC n'est
pas porté par le transport stream.

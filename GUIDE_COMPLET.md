# OpenCode Pipeline (Python)

Automatise le passage d'issues GitLab (`status::todo`) à des merge requests
testées : lit les tâches, fait coder l'IA (OpenCode), lance les tests (avec
auto-correction), pousse le code et ouvre la MR — sans dépendre d'un serveur
n8n. Réécriture Python d'un workflow n8n d'origine, en conservant sa logique
métier mais avec un état local (pas de hack `staticData` global), zéro
interpolation shell, et une suite de tests formalisée.

> **Runtime R12.2 :** ce guide décrit V1. Les commandes historiques `build`, `agent-up`, `run-agent` et `check-agent` exigent désormais `RUNTIME=v1` (ou les alias `*-v1`). V2 reste le défaut ; voir [installation V2](docs/v2/R120-installation.md).

## Fonctionnalités

- Verrou anti-exécution concurrente (fichier), avec détection de verrou périmé
- Sélection de lot par `Groupe` (milestone GitLab), avec un plafond configurable
- Création/réutilisation de branche + merge de `main` avant de commencer
- Exécution des tâches via `opencode run`, avec **retry léger** sur erreur
  serveur transitoire (`OPENCODE_MAX_TRIES`)
- **Effort de raisonnement au maximum** par défaut (`OPENCODE_REASONING_EFFORT=high`) sur chaque appel IA, paramétrable — opencode l'expose via `--variant`
  (ni `--effort` ni `--reasoning-effort` n'existent dans ce CLI)
- **Panne d'environnement ≠ bug de code** : registre npm inaccessible, disque
  plein, sandbox Chromium ou paquet manquant → PAS d'auto-correction (un import relatif
  manquant, lui, reste un bug corrigé par l'IA) ; sortie COMPLÈTE des tests dans un fichier
  consultable du viewer ; E2E « non exécuté » distinct de « test en échec », cause dans
  Telegram ; limite de débit → remise en `status::todo` avec délai anti-boucle
- Nettoyage automatique du prompt (`sanitize_prompt`) : guillemets typographiques,
  commentaires HTML de template, caractères de contrôle
- Tests adaptés au type de projet (node / angular / spring / docs)
- **Boucle d'auto-correction** : si les tests échouent, renvoie l'erreur à
  l'IA (modèle dédié `MODEL_FIX`) et retente, jusqu'à `TEST_FIX_MAX_ATTEMPTS`
  fois ou `TEST_FIX_MAX_TOTAL_SEC` de budget cumulé
- **Barrière de publication** : avant le push, le diff publié est classé
  (code, tests, configuration de test, scripts de validation, CI, dépendances,
  sensible) — toucher un test existant, une config de test, un script de validation
  ou un workflow CI **bloque le push** (exceptions explicites et traçables), et
  l'empreinte du contenu validé interdit de publier autre chose que ce qui a été
  testé ; si l'auto-correction modifie des fichiers de test (ou le script `test`
  de `package.json`) pour faire passer la suite, ils sont listés dans une note sur
  l'issue et dans la MR — et bloquent désormais le push en mode `block`
- **État durable du run** : chaque étape importante (sélection, IA, tests,
  commit/push, MR) est confirmée ATOMIQUEMENT dans un fichier d'état (`run_state.py`) ;
  un run tué ne disparaît plus en silence — le run suivant l'archive dans l'historique
  (`outcome: interrupted`, numéro de tentative) et VÉRIFIE en lecture seule un push
  dont la réponse locale manque (existence de la branche sur GitLab), au lieu de
  supposer un échec ou de relancer aveuglément
- **Opérations GitLab idempotentes** : chaque écriture distante est précédée
  d'une lecture et chaque résultat ambigu est réconcilié AVANT toute réécriture — une
  reprise ne crée jamais une deuxième MR pour une création déjà réussie ; erreurs
  classées (transitoire / auth / conflit / permanent), reprises avec temporisation
  progressive + jitter, `Retry-After` du serveur respecté, push réconcilié par SHA
  (confirmé / absent / divergé / indécis), notifications « au plus une fois »
- **Budgets IA** : plus aucune boucle ne peut être infinie ni coûteuse sans
  contrôle — durée totale par tâche et par run (`TASK_BUDGET_TOTAL_SEC`,
  `RUN_BUDGET_TOTAL_SEC`), corrections limitées à l'échelle de la tâche, budget de
  reprises `--resume` par issue (`TASK_RESUME_MAX_ATTEMPTS`), détection des corrections
  stériles (diff inchangé, retour à un état d'échec déjà vu), dégradation contrôlée quand
  le fournisseur est indisponible (`PROVIDER_FAILURES_STOP` — arrêt propre, tâches
  restantes laissées en `status::todo`, JAMAIS de changement de modèle automatique), et
  registre de consommation par appel (modèle, durée mesurée, code de sortie — aucun coût
  inventé : le fournisseur n'en expose pas)
- **Tests adversariaux de sécurité** : une suite qui attaque les protections
  existantes en local et de façon contrôlée (issues piégées, README contradictoires,
  secrets factices dans les sorties, chemins évadants, symlinks hors périmètre,
  tentatives de désactivation des contrôles, verdicts de sécurité absents ou ambigus,
  viewer interrogé sans autorisation) et vérifie le résultat observable : refus, arrêt
  sûr, masquage ou confinement ; matrice menace / protection / test / résultat attendu
  (`SECURITE_ADVERSARIALE.md`) verrouillée à la suite par un test d'invariance ; aucun
  secret réel, rien de destructif, aucune permission affaiblie pour simplifier un test
- **Observabilité du run et du viewer** : les changements d'étape horodatés
  (horodatages réels) et l'identifiant de tentative sont consignés dans l'historique
  (écriture additive, garde de taille — les phases partent avant l'enregistrement) ;
  le viewer dérive des événements corrélés (début, étapes, timeout, reprise, échec de
  test, blocage de sécurité, push, MR, interruption, fin), calcule des durées par
  étape à partir des horodatages réels, classe les causes (sécurité ≠ technique),
  liste les tentatives d'une issue (interruptions comprises) et n'affiche un coût
  QUE s'il existe réellement dans les données (estimations signalées, jamais
  inventées) ; nouveaux filtres période / étape / modèle ; masquage des formes de
  jetons, en-têtes d'authentification et variables sensibles À L'AFFICHAGE (défense
  en profondeur, le masquage des valeurs connues restant fait à la source)
- **Performance mesurée et maintenabilité** : la classification de la
  publication lit les contenus du diff PAR LOT (`git cat-file --batch`, repli
  `git show` fichier par fichier si la réponse est illisible — mêmes octets,
  mêmes décisions) au lieu d'un sous-processus par côté de fichier ; les coûts
  des contrôles de sécurité (AgentShield, gitleaks, opencode.json) sont mesurés
  séparément dans l'historique (`sec`, durée réelle, additive) ; le cache d'installation npm est invalidé aussi par un changement de
  `.npmrc` ; cohérence statique des dépendances vérifiable sans docker
  (`scripts/check_docker_coherence.py`, job CI `deps-coherence`) ; les
  rapports/notes formatés extraits dans `reports.py` (pipeline.py allégé,
  interface publique inchangée)
- **Clôture** : la boucle de test + auto-correction vit dans
  `opencode_pipeline/autocorrect.py` (pipeline délègue avec coutures injectées —
  interface et patchs de tests inchangés, caractérisation d'abord) ; les registres
  run-scoped (`ai`, `sec`) sont fermés dans un `finally` (plus aucune ContextVar
  ouverte après un Ctrl-C) ; le viewer agrège la durée mesurée des contrôles de
  sécurité (`sec`) dans ses statistiques comme l'IA ; les réductions restantes
  (`git diff --cached` partagé, `stage_changes` ×3) sont mesurées et documentées
  comme points de décision opérateur
- **Profil de sécurité appliqué au démarrage** : `SECURITY_PROFILE=production`
  vérifie, AVANT tout accès GitLab, que les protections obligatoires sont réellement
  en place (auteurs d'issues, provenance, scan de secrets bloquant, réseau filtré avec
  proxy réel, AgentShield bloquant, permissions de l'agent, hooks git, intégrité du
  push, pas de contournement /proc) et REFUSE le démarrage sinon ; `SECURITY_PROFILE=test`
  exige `DRY_RUN=true` (aucune publication) ; diagnostic « Protections actives » à
  chaque démarrage (noms de variables, jamais de valeur) ; dialecte booléen unique et
  strict (`1/true/yes/on`, `0/false/no/off`) — une valeur vide, malformée ou ambiguë
  refuse le démarrage au lieu de désactiver silencieusement une protection
- Commit/push (token jamais loggué en clair) + création de MR (mode Draft
  configurable, avec préfixe de titre)
- Notifications Telegram sur chaque échec **et** un récapitulatif de fin de
  run, même en cas de succès complet
- Notes GitLab postées sur les issues (erreurs de tâche, résultats de tests)
- **Dead man's switch** (`watchdog.py`) : alerte Telegram si le pipeline n'a
  pas tourné depuis trop longtemps (cron désactivé, conteneur à l'arrêt...),
  avec cooldown anti-répétition et notification de rétablissement
- **Historique des runs** (JSONL local, purge automatique) : `--history` liste
  les derniers runs, `--stats` calcule taux de succès/durée moyenne sur une
  fenêtre glissante — de vraies données plutôt qu'une estimation sur un run
- Logs détaillés à chaque étape, niveau configurable (`LOG_LEVEL`), format
  texte ou JSON structuré (`LOG_FORMAT`)
- Mode `--check-config` : valide toute la config (tokens, GitLab, Telegram,
  repos, outils) sans rien exécuter ni modifier
- Mode `--issue N` : force le traitement d'une tâche précise, hors sélection
  automatique par groupe
- Mode `--issue N --resume` : reprise d'une tâche déjà traitée — même
  branche réutilisée, prompt enrichi du travail existant, MR ouverte réutilisée
- Mode `DRY_RUN=true` : simule tout le pipeline sans aucune action distante
  mutante (push, statut, note, MR, message Telegram réels)
- Suite `pytest` (1 800+ tests) + lint `ruff` + vérification de typage `mypy` + CI GitLab

## Démarrage rapide (Docker — usage principal)

```bash
cp .env.example .env   # puis remplir GITLAB_TOKEN, TELEGRAM_BOT_TOKEN, etc.
python3 scripts/check_env.py   # vérifie le .env : existence, paramètres obligatoires,
                               # valeurs numériques invalides (lot 76)
docker build -t opencode-pipeline .
```

Test de fumée (aucun token requis, vérifie que l'image est correctement construite) :
```bash
docker run --rm opencode-pipeline python3 smoke_test.py
```

Validation complète de la config (tokens, accès GitLab/Telegram, repos, outils) :
```bash
docker run --rm --env-file .env \
  -v /chemin/vers/tes/repos:/data \
  opencode-pipeline python3 main.py --check-config
```

Run réel (avec les volumes d'authentification OpenCode) :
```bash
docker run --rm --env-file .env \
  -v /chemin/vers/tes/repos:/data \
  -v ~/.opencode-auth:/home/node/.local/share/opencode \
  -v ~/.opencode-config:/home/node/.config/opencode \
  opencode-pipeline
```

En production, ajoute les options de la section « Conteneur durci » (`--read-only`, `--cap-drop=ALL`, tmpfs...) et pose `SECURITY_PROFILE=production` : les protections obligatoires sont alors **vérifiées au démarrage** (refus si un manquement — voir « Lot 50 »).

À chaque `--check-config` et précontrôle, le pipeline affiche désormais son **profil de
sécurité** : réseau sortant filtré, AgentShield, restriction d'auteurs d'issues,
puis le diagnostic **« Protections actives »** qui détaille l'état de chaque
protection — noms de variables et comptages, jamais de valeur. Le chemin rapide reste
volontairement le moins durci (usage d'essai) ; un déploiement réel doit viser le profil
complet — sections « Lot 29 » et « Lot 50 » en fin de README.

⚠️ Teste toujours d'abord avec `DRY_RUN=true` dans `.env` avant un premier run
réel — voir la section Dry-run ci-dessous.

## Installation locale (sans Docker)

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python main.py
```

Nécessite `git`, `opencode` (CLI) et `npm`/`mvn` selon les types de projets
gérés, installés et accessibles dans le `PATH`.

## Déploiement : en local ou sur un VPS (node, angular, spring boot, flutter)

### Comment les pièces s'assemblent

Un run met en jeu trois conteneurs (`docker-compose.egress.yml` + `docker-compose.agent.yml`, plus `docker-compose.flutter.yml` pour Flutter) :

| Conteneur | Rôle | Secrets |
|---|---|---|
| `pipeline` | lit les issues GitLab, lance l'IA, les tests, commit, push, crée la MR | `GITLAB_TOKEN`, Telegram |
| `agent` | exécute `opencode`, `npm`, `mvn`, `flutter` sur les repos (HTTP interne, une commande à la fois) | clés du fournisseur IA seulement |
| `egress-proxy` | filtre le réseau sortant (allowlist Squid) | aucun |

Ce qu'il faut toujours fournir :

1. **Les repos, clonés à la main** dans `REPOS_DIR` (défaut `./data`, monté sur `/data`). Le pipeline ne clone jamais : `./data/<nom>` doit exister, avec un remote `origin` utilisable.
2. **Un projet GitLab d'issues** (`GITLAB_TASKS_PROJECT`) où chaque issue porte `status::todo` et un label `repo::<nom>` ; `GITLAB_REPOS=<nom>:<type>[:<branche>]` déclare les repos gérés (types : `node`, `angular`, `spring`, `flutter`).
3. **`.env`** (secrets du pipeline) et **`.env.agent`** (clés du fournisseur IA, jamais `GITLAB_TOKEN`), à partir de `.env.example` et `.env.agent.example`. `AGENT_RUNNER_TOKEN` (`openssl rand -hex 32`) est exigé.
4. **L'authentification OpenCode** de l'agent : le dossier `~/.opencode-auth` (ou `OPENCODE_AUTH_DIR`) est monté dans l'agent ; il doit contenir les identifiants du fournisseur de modèles (`opencode auth login`, voir « Automatisation GitHub Actions »). Le modèle se choisit avec `MODEL_DEV` (et `MODEL_FIX` pour les corrections).
5. **Un hôte cgroup v2** et `make cgroup-setup` : sans sous-arbre cgroup possédé par l'UID 1000, l'agent **refuse toute commande** (code 126) et le run finit en « aucun changement ». Voir « Dépannage » plus bas.

Les types se répartissent sur **deux images d'agent** qu'on ne mélange pas dans un même run :

| Type | Image de l'agent | Outils de test | Commande |
|---|---|---|---|
| `node` | Alpine (`Dockerfile`) | `npm` | `make run-agent RUNTIME=v1` |
| `angular` | Alpine | `npm`, Chromium headless (Karma) ; E2E de tâche optionnel (`TASK_E2E_ENABLED`) | `make run-agent RUNTIME=v1` |
| `spring` | Alpine | OpenJDK 21, `mvn test` | `make run-agent RUNTIME=v1` |
| `flutter` | Debian (`Dockerfile.agent-flutter`, SDK Flutter) | `flutter analyze --no-pub`, `flutter test --no-pub --concurrency=1` | `make run-agent RUNTIME=v1 FLUTTER=1` |

Un projet qui mélange Flutter et les autres types utilise **deux fichiers d'environnement** et deux passages ; posez `REPO_SCOPE_SKIP=true` pour qu'un run ignore (sans erreur) les issues des repos de l'autre run.

### Déployer en local (poste de développement)

**Avec Docker (recommandé, même comportement que le serveur)**

```bash
git clone <ce dépôt> pipeline-opencode && cd pipeline-opencode
mkdir -p data && git clone <url du repo cible> data/<nom>        # un clone par repo géré
cp .env.example .env && cp .env.agent.example .env.agent         # puis remplir les deux fichiers
# dans .env : GITLAB_TOKEN, GITLAB_NAMESPACE, GITLAB_TASKS_PROJECT, GITLAB_REPOS=<nom>:<type>,
#             ALLOWED_AUTHORS, AGENT_RUNNER_TOKEN, DRY_RUN=true (premier essai), DEV_MODE=true
make cgroup-setup            # une fois par démarrage de l'hôte (sudo)
make check-agent RUNTIME=v1             # valide la config, l'agent, le cgroup, les outils : attendu tout vert
make run-agent RUNTIME=v1               # un passage (DRY_RUN=true : aucun push, aucune MR)
```

Sur **Docker Desktop (macOS, Windows)** le cgroup v2 délégable n'existe pas : posez `PIPELINE_CGROUP_REQUIRED=false` dans `.env.agent`. Le filet de sécurité est alors réduit (arrêt des processus par groupe) : réservez ce choix aux essais locaux.

**Sans Docker** : `pip install -r requirements.txt`, `cp .env.example .env`, puis `python main.py --check-config` et `python main.py`. Il faut dans le `PATH` : `git`, `opencode`, et selon les types `npm`/`node`, `mvn`/`java`, `flutter`/`dart`. L'IA tourne alors sans le confinement de l'agent : usage de debug seulement.

### Déployer sur un VPS

Prérequis : Linux x86_64 avec cgroup v2 (`stat -fc %T /sys/fs/cgroup` affiche `cgroup2fs`), Docker et le plugin Compose, `git`, `make`, `sudo`, de la marge mémoire (Flutter et les suites de tests en consomment beaucoup : un `exit_code=-9` sans autre explication est souvent la mémoire) et un accès sortant vers GitLab, le fournisseur IA et les registres de paquets.

**1. Préparer l'hôte (une fois)**

```bash
git clone <ce dépôt> /workspace/pipeline-opencode && cd /workspace/pipeline-opencode
mkdir -p data && git clone <url> data/<nom>     # un clone par repo géré
sudo chown -R 1000:1000 data                    # l'IA écrit en UID 1000 (sinon : « index.lock Permission denied »)
make cgroup-setup                               # crée /sys/fs/cgroup/opencode-agent.slice, chown 1000:1000
openssl rand -hex 32                            # valeur de AGENT_RUNNER_TOKEN
```

**2. Un fichier d'environnement par type de projet** : `.env.node`, `.env.angular`, `.env.spring`, `.env.flutter`, chacun copié depuis `.env.example`, avec **ses propres** `GITLAB_REPOS` et ses réglages. Ces fichiers sont ignorés par git (`.env.*`). `passage.sh` copie le bon en `.env` avant chaque passage. Les clés du fournisseur IA vont dans `.env.agent`.

| Réglage | node / angular / spring | flutter |
|---|---|---|
| `GITLAB_REPOS` | `api:node`, `web:angular`, `back:spring` | `videos-short:flutter` |
| `TIMEOUT_DEV_SEC` | 1800 | 900 (une tentative ratée coûte au plus 15 min) |
| `TIMEOUT_TEST_SEC` | 900 | 1200 |
| `TASK_E2E_ENABLED` | `true` seulement pour Angular, avec `TASK_E2E_BASE_URL` | `false` |
| Autres | `REPO_SCOPE_SKIP=true` si un autre run couvre les autres types | `FLUTTER_VERSION`, `FLUTTER_SHA256_AMD64` (voir ci-dessous), `REPO_SCOPE_SKIP=true` |

**3. Flutter : construire l'image de l'agent**

`FLUTTER_VERSION` et `FLUTTER_SHA256_AMD64` sont lus dans `.env` (donc dans `.env.flutter`). `<sha256>` est le champ `sha256` de la version dans `https://storage.googleapis.com/flutter_infra_release/releases/releases_linux.json`.

```bash
echo 'FLUTTER_VERSION=3.x.y'        >> .env.flutter
echo 'FLUTTER_SHA256_AMD64=<sha256>' >> .env.flutter
install -m 600 .env.flutter .env && make build RUNTIME=v1 && make build-agent-flutter
make check-agent RUNTIME=v1 FLUTTER=1          # tout doit passer avant le premier passage
```

Après un changement de `FLUTTER_VERSION`, supprimez le volume du SDK : `docker volume rm opencode-pipeline_opencode-flutter-sdk`, sinon l'ancien SDK reste utilisé.

Particularités Flutter, toutes déjà gérées par le pipeline :
- `flutter test` est lancé avec `--concurrency=1` (`FLUTTER_TEST_CONCURRENCY`, défaut 1), **y compris quand c'est l'IA qui le lance** : l'image de l'agent installe une enveloppe `docker/flutter-wrapper.sh` devant `flutter`. Constat d'exploitation : avec la concurrence par défaut, `flutter test` reste figé dans le conteneur (l'outil Dart attend `frontend_server`, aucun `flutter_tester` ne démarre) ; avec `--concurrency=1`, 450 tests passent en environ une minute. Le mécanisme exact du blocage n'est pas établi.
- Un `flutter test` actif depuis plus de `AGENT_FLUTTER_TEST_MAX_SEC` (600 s) est tué par l'agent.
- Un timeout des tests (code 124) ne déclenche plus de « correction » par l'IA : un outil figé n'est pas un bug de code (`AUTOCORRECT_ON_TIMEOUT=true` rétablit l'ancien comportement).
- Ne mettez pas `.gitlab-ci.yml` dans le périmètre d'une issue : le pipeline refuse de pousser les fichiers de CI (`push bloqué — .gitlab-ci.yml (modifié, ci)`). Ces fichiers se modifient à la main.
- Pour iOS, le pipeline n'a ni Mac ni Xcode : il prépare les fichiers (`Info.plist`, `PrivacyInfo.xcprivacy`) mais le build et les essais sur appareil se font sur un Mac.

**4. Lancer des passages**

Deux scripts à la racine encapsulent tout (verrou, fichier d'environnement, cgroup, agent, passage) :

```bash
bash passage.sh flutter                        # UN passage (node, angular, spring, flutter)
PASSAGE_BUILD=1 bash passage.sh flutter        # reconstruit d'abord les images (après une mise à jour du code)
setsid nohup bash boucle.sh flutter 240 > /workspace/boucle.log 2>&1 &   # un passage toutes les 240 s
pgrep -af boucle.sh                            # la boucle tourne-t-elle ?
pkill -f boucle.sh                             # l'arrêter (le passage en cours se termine)
```

`passage.sh` : prend le verrou `/tmp/pipeline.lock` (un seul passage à la fois), installe `.env.<type>` en `.env`, **rejoue `make cgroup-setup` si le sous-arbre cgroup n'appartient plus à l'UID 1000** (l'agent recréé perd ce droit), renseigne `HOST_DATA_DIR` pour les liens de logs, démarre l'agent puis lance `docker compose run --rm pipeline`. Ne lancez pas plusieurs boucles du même type ; une boucle par type au plus. Pour le rythme automatique, deux options : cette boucle, ou un déclenchement externe (n8n, cron) qui appelle `passage.sh` ; voir « Mode autonome ».

**5. Premier passage réel** : `DRY_RUN=true` d'abord (aucun push), vérifiez les logs (section suivante), puis passez `DRY_RUN=false` et placez **une seule** issue en `status::todo`. Les suivantes restent en `status::backlog` ; un automate (n8n) les promeut après chaque merge.

### Mode développement : tout voir dans les logs

`DEV_MODE=true` dans `.env` (ou `.env.<type>`). Sans changer le comportement, il active :

- le niveau de log `DEBUG` (sauf `LOG_LEVEL` explicite) et l'affichage de **chaque commande** exécutée ;
- l'écriture **en entier** de chaque prompt envoyé à l'IA, après masquage des secrets : directives ECC préfixées, prompt de la tâche, prompt de correction (borné par `DEV_PROMPT_MAX_CHARS`, 20000 par défaut). Lignes `[DEV] Prompt … ----- début du prompt -----` ;
- une ligne `[DEV]` pour chaque étape notable (directives ECC, correction n/N, commande et modèle) ;
- côté agent, à chaque battement de 30 s : durée, octets reçus, processus (`nom:état`) et **les derniers caractères de la sortie de l'IA** (`[agent][DEV] dernière sortie : …`), donc ce que l'IA est en train de faire ;
- l'affichage de la commande complète de chaque requête (`[agent] début : …`).

Les prompts viennent des issues et peuvent contenir des informations internes : n'activez pas ce mode sur une instance partagée ni avec des logs exportés.

**Où sont les logs, avec le chemin complet**

Chaque fichier de log réservé est annoncé au moment de sa création :

```
[logs] Fichier de log (dev) : conteneur=/data/.pipeline-logs/run-…-issue-136-videos-short-….log | hôte=/workspace/pipeline-opencode/data/.pipeline-logs/run-….log | fichier=file:///workspace/pipeline-opencode/data/.pipeline-logs/run-….log | visionneuse=http://localhost:7000/?name=…
```

et le début de chaque run rappelle le dossier (`[logs] Dossier des logs : …`). Le chemin « hôte » et le lien `file://` apparaissent quand `HOST_DATA_DIR` est connu ; `passage.sh` le pose tout seul. Si vous lancez `docker compose` à la main, posez `HOST_DATA_DIR=/chemin/absolu/de/REPOS_DIR` dans `.env`. Le lien « visionneuse » suppose le visualiseur de logs (`make logs-up`) et `LOG_BASE_URL`.

Commandes utiles :

```bash
tail -f data/.pipeline-logs/run-*issue-136*.log                            # le log d'une tâche, en direct
F="-f docker-compose.egress.yml -f docker-compose.agent.yml -f docker-compose.flutter.yml"
docker compose $F logs -f agent                                            # battements, garde d'inactivité, arrêts
docker compose $F logs --since 30m agent 2>&1 | grep -iE "inactif|arrêt pour|NON lancée|flutter test figé"
```

### Surveillance de l'agent

| Variable (`.env`) | Défaut | Effet |
|---|---|---|
| `AGENT_AI_STALL_SEC` | 300 | `opencode run` est arrêté (le pipeline réessaie, `OPENCODE_MAX_TRIES`) quand **aucun fichier du repo n'a changé** depuis N s **et** qu'aucune sortie n'est apparue depuis `AGENT_AI_QUIET_SEC` s. Les fichiers créés (tests compris) comptent ; les fichiers ignorés par git (`build/`, `.dart_tool/`) ne comptent pas. 0 = désactivé. |
| `AGENT_AI_QUIET_SEC` | 120 | silence de sortie exigé en plus ; 0 = ne regarder que les fichiers |
| `AGENT_FLUTTER_TEST_MAX_SEC` | 600 | un `flutter test` actif plus longtemps est tué ; 0 = désactivé |
| `FLUTTER_TEST_CONCURRENCY` | 1 | suites de tests en parallèle |

Si la garde coupe une IA qui travaillait vraiment (écriture de test, puis longue réflexion), augmentez `AGENT_AI_STALL_SEC` ; le message `opencode inactif : aucun fichier modifié depuis N s et aucune sortie depuis M s` donne les durées mesurées. Après toute modification de ces variables, recréez l'agent (`docker compose $F up -d agent`) puis rejouez `make cgroup-setup`.

### Dépannage

| Symptôme | Cause probable | Geste |
|---|---|---|
| `aucun changement à pousser` sans que l'IA ait rien fait | l'agent a refusé toute commande : `confinement cgroup indisponible … Permission denied` (code 126, `commande NON lancée`) | `make cgroup-setup`, puis relancer ; `passage.sh` le fait seul |
| `push bloqué — .gitlab-ci.yml (modifié, ci)` | l'IA a modifié un fichier de CI (par exemple des `--dart-define`) | faire ce changement à la main ; interdire les fichiers de CI dans le prompt de l'issue |
| `[tests] lancement : flutter test …` sans ligne `terminé` | `flutter test` figé | `AGENT_FLUTTER_TEST_MAX_SEC` le tue ; vérifier `FLUTTER_TEST_CONCURRENCY=1` et que l'image de l'agent est à jour (`make build-agent-flutter`) |
| `opencode inactif … arrêt pour nouvelle tentative` | garde d'inactivité | augmenter `AGENT_AI_STALL_SEC` si l'IA travaillait |
| `Tâche en échec (… exit_code=-9)` | processus tué (garde d'inactivité, ou mémoire) | chercher la ligne `inactif` dans les logs de l'agent, sinon `dmesg -T \| grep -i "killed process"` |
| `Tâche en échec` répété, sortie plate, 15 min perdues | requête du modèle restée sans réponse | changer de modèle (`MODEL_DEV`) ; la garde d'inactivité réessaie plus vite |
| `index.lock … Permission denied` | clones appartenant à root | `sudo chown -R 1000:1000 data` |
| `Un passage est déjà en cours` | verrou `/tmp/pipeline.lock` tenu par un autre passage | `pgrep -af "passage.sh\|boucle.sh"` |
| issue restée `status::in_progress` après un arrêt brutal | run interrompu | remettre `status::todo` à la main |

## Usage

```bash
python main.py                # traitement normal (sélection automatique du lot)
python main.py --issue 12     # force le traitement de la tâche #12 uniquement,
                               # même si elle appartient à un Groupe
python main.py --issue 12 --resume
                               # REPRISE de la tâche #12 : même branche
                               # que le run précédent, prompt enrichi du travail
                               # déjà fait, tests, commit, MR réutilisée si ouverte
python main.py --check-config # valide la config et quitte, sans rien exécuter
python main.py --history      # affiche les 10 derniers runs et quitte
python main.py --history 30   # affiche les 30 derniers runs
python main.py --stats        # statistiques agrégées sur les 7 derniers jours
python main.py --stats 30     # statistiques agrégées sur les 30 derniers jours
python main.py --task-file taches/demo.md
                               # exécute UNE tâche depuis un fichier (en-tête
                               # repos/groupe entre deux ---, puis ## Description
                               # et ## Prompt) : livraison locale, aucun push,
                               # aucune MR, aucun appel GitLab ; repos configurés
                               # ET déjà clonés requis. Règles de validation :
                               # voir « Lot 49 »
python main.py --task-file taches/demo.md --repo todo-backend
                               # repos visés quand l'en-tête du fichier n'en
                               # indique pas (option répétable : --repo a --repo b)
python3 scripts/check_env.py  # vérifie le .env : existence, paramètres obligatoires,
                               # valeurs numériques, profil de sécurité, variables inconnues
python watchdog.py            # vérifie le heartbeat, alerte si trop vieux
python watchdog.py --quiet    # idem, silencieux si tout va bien (pour cron)
python debug_task.py 9        # exécute la tâche #9 isolément, hors pipeline,
                               # avec le prompt avant/après nettoyage
python debug_task.py 9 --no-run  # affiche juste le prompt nettoyé, sans appeler l'IA
python debug_task.py 9 --force   # lance même si le repo a des modifications non commitées
                               # (sinon refusé : ce script ne fait ni checkout ni merge de main)
                               # Lot 29 : comme le pipeline, le script respecte ALLOWED_AUTHORS,
                               # le confinement des dépôts, le verrou anti-exécution et la
                               # protection /proc (refus en mono-conteneur si indisponible)
```

## Guide des commandes (make et Docker Compose)

Toutes les cibles du `Makefile`, dans l'ordre du fichier, de `make build RUNTIME=v1` à `make
logs-up` (plus `logs-down` et `viewer-test`, qui complètent le cycle logs et les tests
Node). La plupart reconstruisent l'image au besoin : après un changement de code ou de
`Dockerfile`, relancer la cible suffit. L'image s'appelle `opencode-pipeline` par défaut
(`IMAGE=...` pour la renommer).

| Commande | Ce qu'elle fait |
|---|---|
| `make build RUNTIME=v1` | Construit l'image de prod (BuildKit). Options : `make build RUNTIME=v1 ECC_SHIELD_BUILD=warn` (AgentShield consigne sans bloquer), `make build RUNTIME=v1 PERMISSIONS_PROBE=warn` |
| `make test-image` | Construit l'image de prod **puis** l'image de test (`Dockerfile.test`), sans lancer les tests |
| `make test` | `test-image` + suite complète dans l'image de test : `pytest --tb=short -q`, `mypy`, `node --check log-viewer.js` et `node --test tests/test_*.cjs` |
| `make smoke` | `smoke_test.py` dans l'image de prod, conteneur durci — aucun token requis |
| `make check-config` | `main.py --check-config` avec `--env-file .env` dans l'image de prod durcie |
| `make check-env` | `scripts/check_env.py` sur l'hôte, sans Docker ni réseau : existence du `.env`, paramètres obligatoires, valeurs numériques invalides (lot 76), profil de sécurité, variables inconnues |
| `make lint` | `ruff check .` dans l'image de test |
| `make egress-up` | Construit et démarre seulement le proxy Squid (`egress-proxy`) ; lot 96 : en cas d'échec (endpoint réseau fantôme), purge l'état compose (`egress-reset`) puis réessaie une fois |
| `make egress-reset` | Purge l'état compose du projet par labels (conteneurs puis réseaux, `disconnect -f` des résidus — jamais les volumes nommés) ; tolérante, à lancer aussi à la main |
| `make run-egress` | Un run du pipeline dans le réseau filtré (reconstruit l'image, démarre le proxy) |
| `make check-egress` | `--check-config` dans le réseau filtré — sonde le proxy |
| `make agent-up RUNTIME=v1` | Construit l'image, démarre le proxy **et** le service `agent` (conteneur IA séparé) |
| `make run-agent RUNTIME=v1` | Un run du pipeline qui délègue opencode, npm et mvn au service `agent`. `ARGS="…"` passe des arguments à `main.py` (ex. `make run-agent RUNTIME=v1 ARGS="--task-file /data/tasks/api-node.md --publish"`) |
| `make check-agent RUNTIME=v1` | `--check-config` avec le service `agent` : joignable et sans secret ; lot 97 : refuse aussi un service qui refusera TOUTE commande (filet cgroup absent, contrat `/health` v3) |
| `make cgroup-setup` | Lot 97 : le geste hôte du filet cgroup en une commande — crée le sous-arbre délégué (`CGROUP_DELEGUE` lu dans l'environnement puis `.env`, défaut `/sys/fs/cgroup/opencode-agent`) et le rend à l'UID du conteneur (`chown 1000:1000`, sudo requis, idempotent) ; à lancer une fois avant le premier `run-agent`, puis vérifier avec `make check-agent RUNTIME=v1`. Lot 98 : honore `PIPELINE_CGROUP_ROOT` (environnement puis `.env`, défaut `/sys/fs/cgroup`) et nomme un hôte sans cgroup v2 — cas cgroup v1 détecté (hiérarchies memory/pids/systemd) — avec la sortie de secours (`PIPELINE_CGROUP_REQUIRED=false` dans `.env.agent`) dans le message |
| `make npm-lock-check` | Recalcule le lockfile npm avec le vrai npm (comme le job CI) et vérifie les `ARG *_VERSION` du `Dockerfile` |
| `make logs-up` | Démarre le visualiseur de logs sécurisé (`docker-compose.logs.yml`, service séparé) |
| `make logs-down` | Arrête le visualiseur (compose down) |
| `make viewer-test` | Tests Node du viewer sur l'hôte (Node 22+ sur Linux) : `node --check` + `node --test tests/test_*.cjs` |

Notes :
- `make test` et `make lint` passent par l'image de test, volontairement **pas** en
  lecture seule : pytest et mypy y écrivent leurs caches. `make smoke` et
  `make check-config` appliquent le conteneur durci (`HARDEN`) ; pour s'en passer :
  `make smoke HARDEN=`.
- `make check-env` et `make viewer-test` ne construisent rien : ils tournent sur
  l'hôte, sans Docker.
- **`make check-config` et `make check-agent RUNTIME=v1` en local (projet Flutter).** Ces deux commandes valident la config
  *telle que le job GitHub la rencontre* ; sur un poste, des échecs sont attendus tant que l'environnement n'est pas
  monté, et ne signalent pas un défaut du code :
  - `❌ DATA_DIR accessible en écriture — Read-only file system: '/data'` et `❌ Repos présents dans DATA_DIR —
    manquant(s)` : `make check-config` tourne dans le conteneur durci (système de fichiers en lecture seule) sans
    volume pour `/data`, donc sans vos repos. Le pipeline ne clone jamais les repos lui-même : sur GitHub, le job les
    clone avant le précontrôle (section « Le job pipeline clone les repos avant le précontrôle »). En local, montez un
    dossier contenant les repos clonés sur `/data`, ou ignorez ces deux lignes.
  - `❌ Outil 'flutter' installé` / `❌ Outil 'dart' installé` : Flutter n'est que dans l'image Debian de l'agent
    (voir « Projets Flutter »), jamais dans l'image Alpine de `check-config`. Pour `check-agent` :
    `FLUTTER_VERSION=… FLUTTER_SHA256_AMD64=… make build-agent-flutter` puis `make check-agent RUNTIME=v1 FLUTTER=1`
    (sur Mac, `PIPELINE_CGROUP_REQUIRED=false` dans `.env.agent` pour ce test local).
  - La validation qui fait foi pour un projet Flutter est le workflow `pipeline-flutter` (`workflow_dispatch` en
    `dry_run`) : il clone les repos, construit l'image Debian et lance ce même `--check-config` dans l'agent.
- Renvois détaillés : « Tests dans l'image réelle » (`make test`/`smoke`),
  « Réseau sortant filtré » (egress), « Conteneur IA séparé » (agent),
  « Lockfile npm et Renovate » (npm-lock-check), « Visualiser les logs en direct »
  (logs), « Tests et qualité » (pytest/mypy/ruff hors image).

### Lancer une tâche précise via Docker Compose

L'image démarre `python3 main.py` : tout ce qui suit le nom du service remplace les
arguments. Les runs réels passent toujours par compose (réseau interne + proxy), pas
par un `docker run` isolé :

```bash
# Une issue précise, en ignorant son Groupe éventuel
docker compose -f docker-compose.egress.yml run --rm pipeline python3 main.py --issue 12

# REPRISE : branche du run précédent et MR ouverte réutilisées — voir « Lot 32 »
docker compose -f docker-compose.egress.yml run --rm pipeline python3 main.py --issue 12 --resume

# Premier essai sans effet de bord (aucun push, aucune MR)
docker compose -f docker-compose.egress.yml run --rm -e DRY_RUN=true \
  pipeline python3 main.py --issue 12

# Mode agent — voir « Lot 16 » : l'IA tourne dans le service `agent`
docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml \
  run --rm pipeline python3 main.py --issue 12
```

Tâche depuis un fichier, voir « Lot 49 » — le fichier doit être visible du conteneur :
`TASKS_DIR` vaut `/data/tasks` par défaut et `REPOS_DIR` (défaut `./data`) est monté
sur `/data`, donc déposez le fichier côté hôte dans `./data/tasks/` :

```bash
mkdir -p ./data/tasks
cp ma_tache.md ./data/tasks/demo.md
docker compose -f docker-compose.egress.yml run --rm pipeline \
  python3 main.py --task-file /data/tasks/demo.md
# Repos visés par CLI quand l'en-tête du fichier n'en indique pas (répétable) :
docker compose -f docker-compose.egress.yml run --rm pipeline \
  python3 main.py --task-file /data/tasks/demo.md --repo todo-backend --repo todo-frontend
```

Debug et observation, même canal :

```bash
docker compose -f docker-compose.egress.yml run --rm pipeline python3 debug_task.py 9 --no-run
docker compose -f docker-compose.egress.yml run --rm pipeline python3 main.py --history 10
docker compose -f docker-compose.egress.yml run --rm pipeline python3 main.py --stats 7
```

Vérifications préalables : `make check-env` (hôte), puis `make check-egress` ou
`make check-agent RUNTIME=v1` (dans le réseau). Le verrou anti-chevauchement, le cron et le
watchdog sont décrits dans « Automatiser (cron) ».

## Que devient une issue ? (labels `status::`)

Le pipeline ne laisse jamais une issue dans un état trompeur :

| Situation | Statut final | Note GitLab |
|---|---|---|
| Tâche réussie, tests OK, push + MR OK | `status::to_test` | résultat des tests |
| L'IA échoue (ou plante) sur la tâche | `status::error` | erreur + lien vers le log |
| Tests toujours en échec après auto-correction | `status::error` | résultat des tests |
| Tests tués faute de mémoire (code 137, `JavaScript heap out of memory`, `OutOfMemoryError`...) | `status::error` | 🧠 cause + conseils — **pas** d'auto-correction |
| Tests passés après une auto-correction qui a modifié des fichiers de test | `status::to_test` (push accepté) | ⚠️ liste des fichiers de test modifiés (aussi dans la MR) |
| Push échoué | `status::error` | erreur git (token masqué) |
| MR non créée (la branche, elle, est poussée) | `status::error` | à créer à la main |
| Une autre tâche du lot a échoué sur le même repo (ou branche non créée) | `status::error` | « Tâche écartée » + raison |
| Run interrompu proprement (`docker stop`, Ctrl-C) | `status::todo` | — (relancée au prochain run) |
| Run tué brutalement (`kill -9`, panne) | `status::error` au run suivant | « Run précédent interrompu » |

Une issue en `status::error` n'est **jamais relancée automatiquement** (pas de
boucle de 30 min d'IA toutes les 10 minutes) : remets-la en `status::todo`
quand tu veux la rejouer. Le cas « tué brutalement » est détecté au run
suivant pour les issues restées en `status::in_progress` depuis plus de
`LOCK_STALE_MINUTES`.

### Changer les libellés de statut

Les quatre statuts lus et posés par le pipeline se règlent dans le `.env` (défauts : les labels ci-dessus) :

```
STATUS_LABEL_TODO=statut::a_faire
STATUS_LABEL_IN_PROGRESS=statut::en_cours
STATUS_LABEL_TO_TEST=statut::a_tester
STATUS_LABEL_ERROR=statut::erreur
```

Règles : quatre libellés distincts (la casse ne compte pas), non vides, sans virgule. Une valeur invalide
arrête le démarrage avec un message qui nomme la variable. Les labels `backlog`, `done`… ne sont jamais lus
ni posés : ils restent libres (utilise le même nom partout, par exemple dans ton workflow n8n de relecture).
Les notes GitLab et les alertes Telegram affichent les libellés choisis. Tout le tableau ci-dessus se lit avec
tes libellés à la place de `status::…`. Avec plusieurs `.env.<type>`, chaque type peut avoir ses propres libellés.

Quand une tâche échoue, **tout son repo est écarté** pour ce run (on ne teste
ni ne pousse du code issu d'une tâche en erreur) : les autres tâches du lot sur
ce même repo sont donc écartées aussi, sans lancer l'IA pour rien.

## Intégration ECC

[ECC](https://github.com/affaan-m/ECC) (skills, hooks, commandes, sécurité) est branché en
couche **additive**, désactivée par défaut (`ECC_ENABLED=false`). Chaque capacité s'active
séparément :

| Réglage | Ce que ça fait |
|---|---|
| `ECC_ENABLED` | Interrupteur général |
| `ECC_HOOK_PROFILE` (`strict`) | Profil de hooks ECC (`minimal`, `standard`, `strict`) transmis à `opencode`, pour les tâches **et** l'auto-correction |
| `ECC_USE_PLAN_SKILL` / `ECC_USE_TDD_WORKFLOW` (`true`) | Directives de cadrage « plan d'abord » et « TDD » préfixées au prompt ; `ECC_USE_TDD_WORKFLOW` invoque en plus la vraie commande `/tdd` pour l'implémentation (le TDD ne modifie jamais un test existant : il en ajoute). La commande `/plan` de la revue de conception dépend de `DESIGN_REVIEW_USE_ECC_PLAN` |
| `ECC_CODE_REVIEW_ENABLED` | Relecture `/code-review` après les tests, postée en note GitLab |
| `ECC_SECURITY_REVIEW_ENABLED` | Revue de sécurité `/security` du diff, postée en note GitLab |
| `ECC_REVIEWS_FAIL_CLOSED` (`false`) | Exige `VERDICT: PASS` pour chaque revue ECC activée ; erreur, timeout, absence de verdict ou `FAIL` bloque le commit |
| `ECC_REVIEW_FIX_MAX_ATTEMPTS` (`1`) | Corrections IA après un `VERDICT: FAIL` **explicite** d'une revue qui bloque : le pipeline relance ensuite, pour le repo, toute la chaîne (tests, critères, Semgrep/Trivy, secrets, revues) sur le nouveau contenu. `0` : refus direct. Une revue en erreur, expirée ou sans verdict n'est jamais « corrigée » |
| `ECC_INVOKE_COMMANDS` (`true`) | Relecture et revue lancées comme **vraies** commandes ECC (`opencode run --command code-review` / `security`). `false` si ECC n'est pas installé pour OpenCode (vérifié par `--check-config`) |
| `ECC_SECURITY_REVIEW_BLOCKING` | Un `VERDICT: FAIL` **explicite** bloque le push (issue en `status::error`) ; avec `ECC_REVIEWS_FAIL_CLOSED=true`, les échecs et verdicts absents bloquent aussi |
| `ECC_COMMIT_MESSAGE_ENABLED` | Message de commit Conventional Commits généré par l'IA, utilisé tel quel (sans préfixe `Auto: `, avec un trailer `Generated-by: opencode-pipeline`) ; repli : description de la tâche, préfixée `Auto: ` |
| `ECC_SECONDARY_TIMEOUT_SEC` (`180`) | Timeout de chacun de ces appels (`.env.example` strict : `300`, car un timeout bloque alors la tâche) |
| `ECC_MODEL` | Modèle IA pour **toutes** les actions ECC (revue de sécurité, relecture, message de commit, `/build-fix`), sauf action redéfinie par une variable dédiée ci-dessous. Vide : modèle historique de chaque action (`MODEL_DEV`, `MODEL_FIX` pour build-fix) |
| `ECC_MODEL_SECURITY` / `ECC_MODEL_REVIEW` / `ECC_MODEL_COMMIT_MESSAGE` / `ECC_MODEL_BUILD_FIX` | Modèle IA **dédié** à une action : revue de sécurité `/security`, relecture `/code-review`, message de commit, `/build-fix`. Priorité : dédié > `ECC_MODEL` > modèle historique. `--check-config` affiche le mapping effectif |
| `ECC_BUILD_FIX_ENABLED` | Auto-correction des repos `node`/`angular` par la commande ECC `/build-fix` (agent build-error-resolver) au lieu du prompt maison ; si elle échoue, la tentative est rejouée avec le prompt `MODEL_FIX`. Mêmes garde-fous (tests modifiés signalés, OOM) |
| `ECC_AGENTSHIELD_ENABLED` | Scan AgentShield de tous les repos d'une tâche **avant** l'IA (refait pour chaque tâche) |
| `ECC_AGENTSHIELD_BLOCKING` (`true`) | Un constat **critique** bloque la tâche (`status::error`, IA non lancée) ; sinon note informative |
| `ECC_AGENTSHIELD_TIMEOUT_SEC` (`120`) | Timeout du scan |

### Installation d'ECC

**Dans l'image Docker, ECC est déjà installé** : paquet `ecc-universal`, version figée par `ARG ECC_VERSION` (`2.2.3` par défaut), avec ses hooks (`--profile full --enable-hooks`).

- Il est installé dans `/opt/ecc/opencode`, que l'image désigne par `OPENCODE_CONFIG_DIR` : opencode le charge **en plus** de sa config habituelle. Le volume monté sur `~/.config/opencode` (identifiants du fournisseur IA) ne le masque donc pas.
- Ce dossier appartient à root : l'agent ne peut pas désactiver les hooks d'ECC en réécrivant sa propre config.
- La construction de l'image échoue si `code-review`, `security`, `build-fix` ou le plugin compilé manquent.
- AgentShield (`ecc-agentshield`, version figée par `ARG AGENTSHIELD_VERSION`, `1.6.0` par défaut) est installé aussi ; image sans lui : `--build-arg AGENTSHIELD_VERSION=`.
- Image sans ECC : `docker build --build-arg ECC_VERSION= .`
- **Paquets npm figés par lockfile** : `opencode-ai`, `ecc-universal`, `ecc-agentshield` et toutes leurs dépendances (84 paquets) sont figés par `docker/npm-tools/package-lock.json` (version et empreinte de chaque archive) et installés par `npm ci` dans `/opt/npm-tools` (propriété de root). Les scripts d'installation sont désactivés, sauf celui d'`opencode-ai` (binaire de la plateforme). `docker/npm-tools/check-lock.js` fait échouer le build si le lockfile ne correspond pas aux `ARG *_VERSION` / `*_SHA512`. Changer de version : modifier `docker/npm-tools/package.json` et les ARG, puis `cd docker/npm-tools && npm install --package-lock-only --ignore-scripts`.
- **AgentShield au build** : la config ECC de l'image (`/opt/ecc/opencode`) est scannée. Depuis le lot 26, seules les fausses « clés Azure » qui sont des empreintes SHA-512 npm **prouvées** sont neutralisées : ligne `integrity`, empreinte complète canonique de 64 octets, lockfile non modifié et identique au fichier du paquet ECC installé par `npm ci` avec intégrité vérifiée. Un lockfile modifié, une preuve tronquée ou une autre règle ne bénéficie pas de cette exception. Les autres critiques et toute erreur/incohérence de scan restent bloquantes en strict. Rapport brut : `/opt/ecc/agentshield-report.raw.json` ; rapport dérivé et trace des exceptions : `/opt/ecc/agentshield-report.json`. Le score/grade reste celui du rapport brut, non recalculé. `make build RUNTIME=v1` utilise strict par défaut ; `make build RUNTIME=v1 ECC_SHIELD_BUILD=warn` reste un mode diagnostic, `off` désactive le scan. Cette politique d'exceptions est **limitée au build ECC**. Le correctif avant-tests bloque aussi les scans runtime indisponibles quand `ECC_AGENTSHIELD_BLOCKING=true`.
- **Permissions vérifiées au build** : `smoke_test.py --permissions` lance `opencode debug config` sur un faux repo, sans config puis avec un `opencode.json` hostile, et vérifie que `git push --force`, `git push` et `git commit` sont refusés, et que `agent_rules.md` est chargé. `--build-arg PERMISSIONS_PROBE=warn` ou `off`. Si `opencode debug config` ne répond pas, le cas est signalé « non vérifiable » sans échouer.
- Il reste à activer ECC dans `.env` (`ECC_ENABLED=true`, puis chaque capacité).

**Hors Docker** (installation locale) :


Sans ECC, les commandes `/plan`, `/tdd`, `/code-review`, `/security` et le skill
`tdd-workflow` n'existent pas : les directives restent de simples consignes et les relectures
sont des relectures « maison » de l'IA. En mode fail-closed ou EGM obligatoire, `--check-config`
refuse de démarrer si une commande requise est absente. L'intégration
OpenCode d'ECC est en **bêta** (elle ne livre qu'un sous-ensemble du catalogue). Deux modes
d'installation, selon la documentation d'ECC :

- **plugin npm** : ajouter `{"plugin": ["ecc-universal"]}` à l'`opencode.json` du volume
  `~/.opencode-config`, puis `npx ecc-universal install <langage>` ;
- **depuis le dépôt** : `npm install && npm run build:opencode && ./install.sh --profile full --target opencode --enable-hooks`.

Les hooks d'ECC ne
s'activent que si ECC est installé avec ses hooks (`--enable-hooks`) ; le profil
`ECC_HOOK_PROFILE` règle ensuite leur niveau. Les autres variables ECC présentes dans `.env`
(par exemple `ECC_DISABLED_HOOKS`) sont transmises telles quelles à `opencode` : seuls les
secrets du pipeline sont retirés de son environnement.

**GateGuard n'est pas actif sous OpenCode.** Ce hook d'ECC (filtre des commandes shell
destructives) n'existe que pour Claude Code : le plugin OpenCode d'ECC 2.2.3 ne l'embarque
pas. `--check-config` le vérifie (avertissement non bloquant) et `smoke_test.py` l'affiche.
Les commandes dangereuses de l'agent sont refusées par les permissions opencode du
pipeline (voir « Permissions de l'agent »). Ne monte quand même que les repos.

### Garde-fou des appels « en lecture seule »

La relecture, la revue de sécurité et le message de commit lancent l'IA **après** les tests,
sur du code déjà testé. Pour qu'ils ne puissent jamais faire commiter du code non testé,
l'état du dépôt (contenu des fichiers, `HEAD`, branche) est figé avant chaque appel, comparé
après, et **toute modification est annulée** : fichier édité, créé ou supprimé, commit
parasite, changement de branche. Si l'annulation échoue, le repo n'est pas commité
(`review_dirty`). Si l'état ne peut pas être figé, l'IA n'est pas lancée.

### Permissions de l'agent (remplacent GateGuard)

À chaque `opencode run`, le pipeline transmet des permissions opencode par
`OPENCODE_CONFIG_CONTENT`. Elles sont chargées après la config du repo, donc un
`opencode.json` de repo ne peut pas les lever. Les commandes refusées (`deny`) sont :

- écriture d'historique : `git commit`, `git push`, `merge`, `rebase`, `tag`, `switch`, `checkout -b` ;
- push destructifs : `--force`, `-f`, `+refspec`, `--delete`, `--mirror` ;
- `git config --global`, `git credential`, `git remote add` et `git remote set-url` ;
- `rm -rf /…`, `rm -rf ~…`, `rm -rf .git` ;
- `sudo` et `su` ;
- `… | sh` et `… | bash`.

Depuis le lot 20, `git commit` et `git push` sont aussi **refusés** à l'IA (voir « AGENTS.md des repos cibles et règles du pipeline »). Le commit et le push du pipeline passent par `git_ops`, hors d'opencode.

`AGENT_BASH_DENY` ajoute des motifs, par exemple `docker *, kubectl *`. `AGENT_PERMISSIONS_ENABLED=false` désactive tout. `--check-config` affiche les règles et signale celles qui bloqueraient `git status`, `npm test` ou `mvn test`.

### Processus sortis du groupe (setsid)

Sous Linux, le pipeline se déclare « subreaper ». Un descendant qui quitte le groupe de processus (`setsid`, démon) lui est donc rattaché. Il est tué avec toute sa session à la fin de la commande, et un avertissement apparaît dans les logs avec l'identité des processus tués (pid + ligne de commande tronquée, capturée avant le kill — un simple compteur rendait l'avertissement indiagnosable, ex. un `git-remote-https` résiduel pendant un fetch). `PIPELINE_KILL_ESCAPED=false` désactive ce comportement.

**Confinement cgroup (lot 73, exigé par l'agent depuis le lot 84)** : le subreaper ne voit que les enfants DIRECTS — l'audit opérateur a mesuré 3 survivants sur 7 après une chaîne fork/setsid. Quand un sous-arbre cgroup v2 délégable existe (création de sous-groupes autorisée), chaque commande est EN PLUS placée dans son propre cgroup (`cgroups.py`) : tout descendant — `setsid`, double fork, démon, à toute profondeur — y reste, et le `finally` de chaque commande tue ce qui reste (écriture `cgroup.kill`, ou balayage `cgroup.procs` sur noyau plus ancien) puis supprime le groupe. Le filet reste SUPPLÉMENTAIRE et best-effort pour les commandes du pipeline (git, gitleaks...) : indisponible (racine non délégable, hors Linux), le comportement ci-dessus s'applique à l'identique, un message INFO est tracé une seule fois. `PIPELINE_CGROUP_KILL=false` désactive ; `PIPELINE_CGROUP_ROOT` déplace la racine (défaut `/sys/fs/cgroup` — pointez un sous-arbre délégué par systemd pour éviter de déléguer la racine). **Lot 84 (bloquant sécurité n°4)** : pour les commandes de L'AGENT (opencode, npm, mvn — celles qui exécutent du code non fiable), le cgroup n'est plus facultatif : `PIPELINE_CGROUP_REQUIRED=true` (défaut) refuse de les lancer sans filet (`CgroupRequiredError`, échec fermé avant tout lancement, message portant les deux issues) — un survivant peut avancer la branche pendant la publication, la chaîne survie → publication est fermée aux deux bouts. Les deux compose livrent la délégation attendue (`cgroup: host` + montage rw d'un sous-arbre délégué, variable `CGROUP_DELEGUE`, cf. commentaires de docker-compose.agent.yml) ; `PIPELINE_CGROUP_REQUIRED=false` reste l'opt-out explicite de l'opérateur, tracé en warning. Le balayage des échappées (subreaper) est lui-même itéré jusqu'à stabilisation (plafond 32) : l'ancien plafond de 4 tours laissait des survivants dès la 5e génération d'une chaîne fork/setsid (8 générations reproduites → 4 survivants).

### Sorties partielles au timeout

Quand une commande dépasse son timeout, tout le groupe est arrêté (ci-dessus) et la sortie déjà produite est restituée dans l'exception `TimeoutExpired` (`stdout`, `stderr`). Depuis le lot 39, cette conservation est étanche : un processus tué en pleine séquence multi-octets (ou écrivant des octets invalides) ne perd plus rien et ne lève plus jamais `UnicodeDecodeError` — la sortie partielle est décodée avec `errors="replace"` (comme la capture du service agent) ; en mode `text`, elle revient toujours en `str`, même si un descendant sorti du groupe garde le tube ouvert ; et le drain ne peut plus perdre les données déjà lues quand la fin de fichier arrive à la limite de sa fenêtre.

### Tests désactivés par l'auto-correction

En plus des fichiers de test, le garde-fou signale :

- l'ajout de `skipTests`, `maven.test.skip` ou `testFailureIgnore` dans `pom.xml` et `.mvn/*.config` ;
- les changements de la cible `test` d'`angular.json` ;
- les nouveaux `xit`, `.skip`, `fit` et `.only` (ces deux derniers excluent tous les autres tests) ;
- les nouveaux `@Disabled`, `@Ignore` et `pytest.mark.skip`.

Depuis le lot 13, le garde-fou signale aussi :
- les filtres Surefire/Failsafe ajoutés dans `pom.xml` (`<exclude>`, `<include>`, `<test>`, `<groups>`,
  `<excludedGroups>`, `surefire.excludesFile`...), et `-Dtest=` ou `-Dgroups=` dans `.mvn/maven.config` ;
- la clé `jest` de `package.json` ;
- dans les configs de test (`jest.config.*`, `karma.conf.js`, `vitest.config.*`, `playwright.config.*`,
  `cypress.config.*`, `pytest.ini`, `.mocharc*`, `tsconfig.spec.json`), les réglages qui choisissent
  les tests lancés ou leurs seuils : `testPathIgnorePatterns`, `testMatch`, `coverageThreshold`,
  `exclude`, `files`, `addopts`... Un changement sans rapport (reporter, environnement) ne l'est pas.

Comme le reste, c'est signalé sur l'issue et dans la MR, sans bloquer le push.

### AgentShield avant l'IA

Un repo peut contenir sa propre config d'agent (`AGENTS.md`, `.opencode/`, `opencode.json`,
MCP, hooks) que l'IA lit et applique. Avec `ECC_AGENTSHIELD_ENABLED=true`, le pipeline lance
`agentshield scan --path <repo> --format json` avant la première tâche sur ce repo :

- scan **déterministe**, sans LLM, dans un environnement sans secrets ;
- constat critique (code 2) + `ECC_AGENTSHIELD_BLOCKING=true` : tâche en `status::error`, IA non lancée ;
- constats critiques non bloquants ou « high » : note sur l'issue (10 constats au plus) ;
- scan impossible (binaire absent, timeout, JSON illisible, erreur inattendue) : **bloquant** si `ECC_AGENTSHIELD_BLOCKING=true` ; avertissement seulement si `false`.
- tous les repos d'une tâche sont scannés avant son premier appel IA ; les scans sont refaits avant chaque tâche, car la précédente peut avoir modifié la config d'agent. Le récapitulatif/historique conserve le dernier résultat par repo, pas le total des scans.
- le nom de branche du pipeline est désormais généré localement, sans charger OpenCode ni la config d'agent. `MODEL_BRANCHE` ne pilote plus le flux principal (ancien helper IA conservé pour compatibilité).

Les résultats AgentShield apparaissent aussi :
- dans le récap Telegram : repos scannés, constats critiques et élevés, repos bloqués ;
- dans `--history` (`shield=1C/2H`) ;
- dans `--stats` (totaux).

### `/build-fix` dans l'auto-correction

Avec `ECC_BUILD_FIX_ENABLED=true` (et `ECC_INVOKE_COMMANDS=true`), chaque tentative de
correction d'un repo `node`/`angular` lance `opencode run --command build-fix` avec l'erreur
des tests en argument. La commande d'ECC est orientée TypeScript : elle n'est jamais utilisée
pour `spring`. Si elle échoue (commande absente, erreur), la même tentative est rejouée avec
le prompt de correction habituel, et la suite de l'auto-correction s'en passe.

### Ce qui n'est pas dans le pipeline, et pourquoi

- **`/prp-commit`** : cette commande ECC réalise le commit elle-même, alors que le commit est
  piloté par le pipeline (tests, push, MR). On reprend sa convention (Conventional Commits)
  dans un prompt en lecture seule.
- **Memory Vault d'ECC** : non branché, volontairement. En 2.2.3, c'est un CLI `ecc memory`
  avec un serveur MCP optionnel, qui stocke les mémoires du projet dans `.ecc/memory/` du repo.
  Chaque entrée y est marquée « unreviewed ». Le pipeline démarre une session neuve par tâche
  et pousse ce que l'agent écrit : brancher le vault ferait atterrir des mémoires non relues dans
  les MR. Le contexte durable du projet a sa place dans les règles et la doc versionnées du repo.
- **Limite du contexte de démarrage d'ECC** : rien à brancher. Les « context profiles »
  (`lean@1` : 8000 tokens) ne sont en 2.2.3 qu'une fondation en lecture seule. Leur doc indique
  qu'ils n'activent ni ne modifient le harness. Pour réduire le contexte aujourd'hui, utilisez un
  profil d'installation plus petit (`ecc-install --profile opencode` au lieu de `full`).

### Limites

- Une revue de sécurité par LLM **n'est pas une frontière de sécurité** : le diff qu'elle lit
  peut contenir du texte qui cherche à l'influencer. Elle ne remplace ni Semgrep/Snyk, ni la
  relecture humaine de la MR. C'est pourquoi `ECC_SECURITY_REVIEW_BLOCKING` est désactivé par
  défaut, et qu'une réponse sans verdict explicite ne bloque jamais.
- Chaque capacité activée ajoute un appel IA (jusqu'à `ECC_SECONDARY_TIMEOUT_SEC`) **par repo**.

## Dry-run : tester sans risque

`DRY_RUN=true` dans `.env` fait tourner tout le pipeline (lecture des issues,
génération de nom de branche, exécution réelle d'OpenCode, tests, commit
local) mais **sans aucune action distante mutante** : pas de push réel, pas de
changement de statut/note GitLab, pas de création de MR, pas de message
Telegram réel (tout est loggué avec le préfixe `[DRY RUN]`).

À utiliser systématiquement : après chaque modification de config, pour
diagnostiquer un problème sans polluer GitLab, ou pour rejouer une tâche de
test en boucle.

## AGENTS.md des repos cibles et règles du pipeline

Chaque repo garde son propre `AGENTS.md` (architecture, conventions, pièges). Le pipeline n'y touche pas.

Les règles du pipeline sont dans `opencode_pipeline/agent_rules.md`. Le pipeline les ajoute à chaque `opencode run`
via le champ `instructions` de `OPENCODE_CONFIG_CONTENT` : opencode les charge en plus de l'`AGENTS.md` du repo.
Le fichier est dans l'image, hors du repo : l'IA ne peut pas le modifier. `PIPELINE_AGENT_RULES=false` désactive cet ajout.

`templates/repo-cible/AGENTS.md` est un guide pour compléter l'`AGENTS.md` d'un repo. Il ne répète pas ces règles.

**L'IA ne commite pas et ne pousse pas :**
- `git commit`, `git push`, `merge`, `rebase`, `cherry-pick`, `revert`, `tag`, `switch` et `checkout -b` sont refusés par les permissions opencode ;
- filet de sécurité : après chaque appel à l'IA, si HEAD ou la branche ont changé, le pipeline revient au point de départ
  avec `git reset --soft`. Les fichiers restent et passent par le commit du pipeline, donc par gitleaks ;
- `AGENT_ALLOW_GIT_WRITE=true` lève le refus (déconseillé). Le filet de sécurité reste actif.

## Configuration (`.env`)

Toutes les valeurs ont un défaut raisonnable ; seuls les tokens sont obligatoires.

Avant un premier run ou après une mise à jour, `python3 scripts/check_env.py`
vérifie le fichier : existence et droits (600 attendu), paramètres
obligatoires présents et non vides, profil de sécurité, variables
inconnues (faute de frappe — sauf celles que lisent les
`docker-compose*.yml` du projet, comme `REPOS_DIR`, reconnues et jamais
signalées) ou obsolètes, doublons et lignes non analysables.
`--show` liste les paramètres obligatoires avec un exemple de valeur,
`--all` ajoute les recommandations puis les optionnelles documentées,
`--json` produit un rapport machine et `--strict` fait échouer sur le moindre
avertissement (CI). Le script n'affiche jamais les valeurs réelles ; la
vérification complète (tokens réels, accès réseau, outils) reste
`python3 main.py --check-config`.

| Variable | Défaut | Rôle |
|---|---|---|
| `GITLAB_URL` | `https://gitlab.com` | URL HTTPS de l'installation, sans `/api/v4`, identifiants, query ni fragment ; port/préfixe facultatifs |
| `GITLAB_TOKEN` | *(requis)* | Scope `api` — lecture/écriture issues, notes, MR |
| `TELEGRAM_BOT_TOKEN` | *(vide = notifs désactivées)* | Token du bot (@BotFather) |
| `TELEGRAM_CHAT_ID` | — | Chat où envoyer les notifications (vide = envoi désactivé) |
| `GITLAB_NAMESPACE` | `abdasidi` | Groupe/utilisateur GitLab propriétaire des repos |
| `GITLAB_TASKS_PROJECT` | `abdasidi/taches-demo` | Projet GitLab dont les issues sont les tâches |
| `REPOS` (ancien nom `GITLAB_REPOS`, toujours accepté ; `REPOS` l'emporte) | `todo-backend:node,todo-frontend:angular` | Repos gérés, quel que soit leur hébergeur : `nom:type[:branche_cible]` séparés par des virgules (types : `node`, `angular`, `spring`, `flutter`, `docs` ; `react`, `vue`, `svelte`, `next`, `nextjs`, `nuxt`, `vite`, `nest`, `nestjs`, `express` sont des alias de `node`) |
| `ISSUE_TRACKER` | `gitlab` | `gitlab`, `jira` ou `github` : où sont les issues. Voir « Issues sur Jira » et « Issues sur GitHub » |
| `GITHUB_ISSUES_REPO` | _(vide)_ | Avec `ISSUE_TRACKER=github` : dépôt `propriétaire/repo` qui porte les issues. Le jeton est `GITHUB_TOKEN` |
| `JIRA_URL`, `JIRA_PROJECT`, `JIRA_EMAIL`, `JIRA_TOKEN` | _(vides)_ | Site Jira (HTTPS), clé du projet, e-mail du compte (Cloud ; vide = Data Center) et token. `JIRA_TOKEN` est un secret retiré de l'environnement de l'IA et des tests |
| `GITHUB_REPOS` | _(vide)_ | Repos de `GITLAB_REPOS` dont le code est sur GitHub.com (clone/push et Pull Requests) ; les issues et statuts restent sur GitLab. Voir « Repos de code sur GitHub » |
| `GITHUB_OWNER` | `GITLAB_NAMESPACE` | Propriétaire GitHub des dépôts de `GITHUB_REPOS` |
| `GITHUB_TOKEN` | _(vide)_ | Token GitHub (fine-grained : Contents + Pull requests en lecture/écriture, limité aux dépôts). Secret : retiré de l'environnement de l'IA et des tests |
| `NODE_EXTRA_CHECKS` | _(vide)_ | Scripts npm lancés après `npm test` pour les repos `node`/`angular` (ex. `lint,build`, 5 au plus). Script absent du `package.json` : ignoré ; échec : la MR n'est pas créée |
| `GIT_DEFAULT_BRANCH` | `main` | Branche de base (pull/merge) et cible des MR, quand `GITLAB_REPOS` n'en précise pas |
| `ALLOWED_AUTHORS` | *(vide = aucun filtre)* | Comptes GitLab (séparés par des virgules) dont les issues peuvent déclencher l'IA — voir « Sécurité » |
| `SECURITY_PROFILE` | `dev` | Profil de sécurité : `dev` (protections affichées, non imposées), `test` (exige `DRY_RUN=true`), `production` (protections obligatoires vérifiées au démarrage, refus sinon) |
| `ISSUE_PROVENANCE_CHECK` | `true` | Avec `ALLOWED_AUTHORS` : vérifie aussi qui a posé `status::todo` et qui a modifié en dernier la description et le titre |
| `GIT_AUTHOR_NAME` / `GIT_AUTHOR_EMAIL` / `GIT_COMMITTER_NAME` / `GIT_COMMITTER_EMAIL` | `OpenCode Pipeline` / `opencode-pipeline@localhost` (image Docker) | Identité des commits poussés |
| `DATA_DIR` | `/data` | Dossier contenant les repos clonés |
| `STATE_DIR` | *(vide = `DATA_DIR`)* | Verrou, heartbeat, historique et issues rejetées. `/state` avec le conteneur agent |
| `MODEL_DEV` | `glm-flash/glm-5.3-flash` | Modèle pour l'exécution des tâches |
| `MODEL_BRANCHE` | `glm-flash/glm-5.3-flash` | Compatibilité ancien helper ; ignoré par le nommage local du pipeline |
| `MODEL_FIX` | `glm-flash/glm-5.3-flash` | Modèle pour l'auto-correction (par défaut : la valeur EFFECTIVE de `MODEL_DEV` — héritage implémenté au lot 82 ; en poser un différent aide en cas d'enlisement) |
| `TIMEOUT_DEV_SEC` | `1800` | Timeout d'une tâche OpenCode. Au-delà, **tout son groupe de processus** est tué (SIGTERM, puis SIGKILL 5 s plus tard) |
| `GIT_TIMEOUT_SEC` | `300` | Limite par commande Git (pull, merge, push, etc.) ; push jusqu’à 3 essais |
| `TIMEOUT_TEST_SEC` | `900` | Timeout d'une exécution de tests. Au-delà, karma/Chrome, la JVM surefire, etc. sont tués avec la commande |
| `OPENCODE_MAX_TRIES` | `2` | Tentatives sur erreur transitoire (1 = désactivé) |
| `OPENCODE_RETRY_WAIT_SEC` | `5` | Délai entre tentatives. Lecture stricte (lot 76) : doit être un décimal fini ≥ 0 — `-1`, `nan`, `inf` ou une valeur non numérique refusent le démarrage (message citant la variable, valeur jamais échoée) |
| `OPENCODE_FAIL_FAST` | `true` | `false` rétablit le retry sur **tout** échec de tâche ; défaut : seules les erreurs serveur transitoires sont réessayées (`OPENCODE_MAX_TRIES`) |
| `MODEL_FALLBACK_ENABLED` | `false` | **Fallback automatique de modèles (lot 69)** : sur un échec récupérable (crédits 402, limite de débit 429, erreur serveur 5xx, timeout, modèle indisponible), la requête est rejetée sur le modèle de secours suivant. Mécanisme du pipeline, indépendant de tout plugin externe ; `false` = comportement historique strict (même modèle rejoué) |
| `MODEL_FALLBACK_CHAIN` | (vide) | Chaîne ordonnée des modèles de secours, séparés par des virgules (le modèle principal reste celui de l'appel : `MODEL_DEV`, `MODEL_FIX`...). Obligatoire si le fallback est activé (démarrage refusé sinon) ; doublons interdits. Vérifie que les identifiants existent réellement chez ton provider — aucun modèle n'est garanti disponible ou gratuit |
| `MODEL_FALLBACK_MAX_ATTEMPTS_PER_MODEL` | `2` | Budget de tentatives par modèle pour les catégories rejouables (429, timeout, erreur inconnue) ; les catégories à bascule immédiate (402/crédits, auth, modèle indisponible) n'en font qu'une |
| `MODEL_FALLBACK_MAX_RETRIES_TRANSIENT` | `1` | Essais supplémentaires pour les erreurs serveur temporaires (5xx) avant de changer de modèle : budget effectif = min(attempts, 1 + retries) |
| `MODEL_FALLBACK_BACKOFF_BASE_SEC` | `5` | Backoff exponentiel entre essais même-modèle (base doublée, plafonnée par `BACKOFF_MAX_SEC`) pour les 5xx et les erreurs inconnues |
| `MODEL_FALLBACK_BACKOFF_MAX_SEC` | `60` | Plafond d'une attente entre deux essais (toutes catégories) |
| `MODEL_FALLBACK_RATE_LIMIT_WAIT_SEC` | `30` | Attente de base (progressive : doublée à chaque essai) avant de rejouer un 429 sur le même modèle |
| `MODEL_FALLBACK_CATEGORIES` | (vide = toutes sauf `unknown`) | Catégories autorisant le passage au modèle suivant : `auth`, `credits`, `model_unavailable`, `rate_limit`, `timeout`, `transient_server`, `upstream_auth`. Une erreur « unknown » n'est JAMAIS supposée récupérable : budget même-modèle épuisé puis échec, sans bascule |
| `MODEL_FALLBACK_TIMEOUT_SEC` | (vide = timeout de l'appelant) | Timeout (s) de chaque tentative de fallback ; **remplace le délai de l'appelant (`TIMEOUT_DEV_SEC`...) pour TOUTES les tentatives de la chaîne** — un avertissement explicite est tracé dans les logs à chaque appel (lot 70) ; vide : `TIMEOUT_DEV_SEC` / timeout des appels secondaires s'applique |
| `OPENCODE_REASONING_EFFORT` | `high` | Effort de raisonnement transmis à chaque appel IA via `--variant <valeur>` ; valeur provider-specific (minimal/low/medium/high/max/xhigh) ; vide = drapeau non transmis |
| `OPENCODE_EFFORT_FLAG` | `--variant` | Drapeau CLI portant l'effort ; à surcharger si votre build d'opencode l'expose sous un autre nom (`--effort`, `--reasoning-effort`) |
| `SECRET_SCAN_TIMEOUT_SEC` | `120` | Timeout (s) du scan gitleaks avant push ; au-delà, scan « impossible », traité selon `SECRET_SCAN_BLOCKING` |
| `TASK_RATE_LIMIT_REQUEUE_MAX` | `3` | Remises en file (`status::todo`) maximales par issue et par fenêtre de 6 h sur une limite de débit ; au-delà → `status::error` |
| `TASK_RATE_LIMIT_BACKOFF_SEC` | `600` | Délai anti-boucle : une issue remise en file pour limite de débit n'est reprise au plus tôt qu'après ce délai |
| `MODEL_PROBE_ENABLED` | `false` | Sonde de modèle au précontrôle : un appel minimal vérifie que le provider répond (opt-in, non bloquant) |
| `MODEL_PROBE_TIMEOUT_SEC` | `90` | Délai (s) de la sonde de modèle |
| `CHROMIUM_PROBE_ENABLED` | `false` | Lancement RÉEL de Chromium via Playwright au précontrôle pour chaque repo Angular (opt-in, non bloquant) |
| `CHROMIUM_PROBE_TIMEOUT_SEC` | `120` | Délai (s) de la sonde Chromium |
| `ECC_INTEGRITY_CHECK` | `false` | Intégrité du dossier ECC (`OPENCODE_CONFIG_DIR`) : empreinte SHA-256 comparée à la baseline `STATE_DIR/.pipeline-ecc-baseline.json` à chaque `--check-config` |
| `PUBLISH_TEST_CHANGE_MODE` | `additions` | Politique de publication : `additions` (défaut) = dans un fichier de test EXISTANT, les ajouts purs (aucune ligne existante retirée, réordonnée ou modifiée) sont signalés sans blocage — modifier ou supprimer une ligne existante bloque ; `block` = mode strict (toucher un test existant, une config de test, un script de validation ou un workflow CI bloque le push, ajouts compris) ; `allow` = comportement historique (signal sans blocage, choix explicite) ; toute autre valeur vaut `block` |
| `PUBLISH_TEST_CHANGE_ALLOWED_PATHS` | (vide) | Exceptions explicites et traçables : globs fnmatch séparés par des virgules (l'étoile traverse les dossiers) autorisés malgré le blocage — jamais appliqué aux fichiers sensibles ni aux chemins inhabituels |
| `PUBLISH_INTEGRITY_CHECK` | `true` | Empreinte du contenu : l'arbre indexé après les tests est revérifié juste avant le commit/push ; toute mutation du dépôt entre les deux invalide la validation (rien n'est poussé) ; `false` = contournement explicite, signalé par `--check-config` |
| `TEST_FIX_MAX_ATTEMPTS` | `3` | Tentatives d'auto-correction des tests (0 = désactivé) |
| `TEST_FIX_MAX_TOTAL_SEC` | `3600` | Budget de temps cumulé pour l'auto-correction |
| `DRY_RUN` | `false` | Simule sans action distante mutante (le watchdog, lui, alerte toujours) |
| `LOG_LEVEL` | `INFO` | `DEBUG` pour le détail complet (prompts, sorties brutes) |
| `LOG_FORMAT` | `text` | `json` pour des logs structurés (ingestion externe) |
| `LOG_BASE_URL` | `http://localhost:7000/` | Adresse navigateur des liens GitLab/Telegram ; HTTP(S), port/préfixe possibles, sans identifiants/query/fragment |
| `MR_DRAFT` | `true` | Champ API GitLab `draft: true/false` |
| `MR_DRAFT_PREFIX` | `Draft: ` | Préfixe du titre de MR quand `MR_DRAFT=true` |
| `HEARTBEAT_MAX_AGE_SEC` | `7200` | Seuil d'alerte du dead man's switch |
| `TELEGRAM_MAX_MESSAGES_PER_RUN` | `5` | Rate-limit par run (0 = illimité) |
| `WATCHDOG_ALERT_COOLDOWN_SEC` | `3600` | Délai minimum entre deux alertes watchdog identiques |
| `HISTORY_MAX_RECORDS` | `1000` | Runs conservés (≤0 désactive la limite en nombre, pas en octets) |
| `LOCK_STALE_MINUTES` | `120` | Âge des issues `in_progress` considérées orphelines ; ne sert plus pour le verrou (sauf fichier de l'ancien format) |

### Fallback automatique de modèles (lot 69)

Quand une requête OpenCode échoue pour une raison **récupérable**, le pipeline peut
rejouer la requête sur le modèle de secours suivant (`MODEL_FALLBACK_ENABLED=true`,
chaîne `MODEL_FALLBACK_CHAIN`). Le mécanisme vit dans le pipeline lui-même
(`opencode_pipeline/model_fallback.py`) : **aucune dépendance à un plugin externe**
(le plugin `@smart-coders-hq/opencode-model-fallback` n'est ni requis ni utilisé).
Sans activation, le comportement est strictement inchangé. Le modèle principal reste
celui de chaque appel (`MODEL_DEV` pour la tâche, `MODEL_FIX` pour la correction, les
modèles ECC dédiés pour les relectures) : la chaîne ne décrit que les secours, dans
l'ordre d'essai — les identifiants ne sont pas garantis disponibles ni gratuits :
vérifie-les chez ton provider avant d'activer.

Classification de l'échec (ordre de priorité ; le code de sortie d'abord — 124 =
notre timeout local, 75 = « Upstream authentication failed » de la passerelle de
test — puis les motifs de la fin de la sortie, casse ignorée, contexte exigé pour
les codes HTTP) :

| Catégorie | Motifs | Politique |
|---|---|---|
| `timeout` | exit 124 (groupe de processus tué par le pipeline) | essais même-modèle jusqu'au budget, puis modèle suivant |
| `upstream_auth` | exit 75, « Upstream authentication failed » | une tentative, puis modèle suivant (problème de la route fournisseur, pas de la config locale) |
| `credits` | 402, « insufficient funds/credits », « payment required », « quota exceeded/exhausted » | **une tentative, puis modèle suivant immédiatement** (réessayer ne peut pas réussir) |
| `rate_limit` | 429, « too many requests », « resource exhausted » | attente progressive (`RATE_LIMIT_WAIT_SEC` doublée, plafonnée) puis essai même-modèle, jusqu'au budget, puis modèle suivant |
| `model_unavailable` | 404, « model not found », « unknown model » | une tentative, puis modèle suivant |
| `auth` | 401/403, « invalid api key », « unauthorized » | une tentative, puis modèle suivant (une clé morte ne se répare pas en rejouant ; si la clé est globalement mauvaise, la chaîne s'épuise — bornée, sans boucle) |
| `transient_server` | 5xx, « Unexpected server error », « bad gateway », connexion réinitialisée | essais avec backoff exponentiel jusqu'à min(attempts, 1 + retries), puis modèle suivant |
| `unknown` | tout autre échec | **jamais de bascule** : essais même-modèle selon la sémantique historique, puis échec final |

Limites de détection, documentées : opencode ne fournit pas le statut HTTP sous
forme structurée (ni code de sortie HTTP, ni JSON d'erreur stable). Un 402 rendu
sans aucun motif connu (message non standard, sortie vide) est donc classé
« unknown » : pas de fallback automatique dans ce cas — c'est le prix de
l'absence de statut structuré, assumé. De même « quota exhausted » est classé
`credits` (un quota de compte ne se lève pas en quelques secondes) alors que
« resource exhausted » reste `rate_limit` (formulation 429 de Google) : la
priorité `credits` > `rate_limit` tranche l'ambiguïté.

Garanties : le nombre total de tentatives est borné par
`nombre de modèles × MAX_ATTEMPTS_PER_MODEL` (aucune boucle infinie) ; les
erreurs de lancement (`opencode` introuvable, capture tronquée) ne sont ni
rejouées ni basculées (le problème n'est pas le modèle) ; chaque bascule est
tracée dans le log de la tâche (marqueur `=== [FALLBACK]`) et journalisée, avec
un résultat structuré (modèle final, tentatives, trace par tentative, dernière
erreur redigée) transmis au pipeline sans changer le contrat des appels. Le
périmètre du lot est l'appel de génération principal (la tâche) ; les
relectures ECC et la boucle d'auto-correction gardent leur comportement actuel
(le mécanisme `run_task` est disponible pour eux, non activé par défaut). Le
précontrôle affiche la politique résolue : `python3 main.py --check-config`.

Budgets et état du dépôt entre tentatives (lot 70, revue opérateur) : les
plafonds de durée encadrent AUSSI les tentatives internes de la chaîne —
`TASK_BUDGET_TOTAL_SEC` (tâche) et `RUN_BUDGET_TOTAL_SEC` (run) sont vérifiés
avant CHAQUE nouvelle tentative (reprise même-modèle comme bascule ; la
première tentative reste sous la garde existante, budget contrôlé avant
l'appel), et le délai d'une tentative née avec peu de temps restant est
PLAFONNÉ à ce restant : une chaîne de 3 modèles × 2 essais ne peut plus
tenir ~3 h contre un budget de tâche d'1 h. Quand l'échéance arrête la
chaîne, l'échec final est signalé normalement et le rapport structuré porte
`budget_stop` (raison). `MODEL_FALLBACK_TIMEOUT_SEC` remplace le délai de
l'appelant pour TOUTES les tentatives et le dit dans les logs (`[IA][FALLBACK]
... remplace le délai de l'appelant`). D'autre part, une tentative tuée au
milieu (timeout, 5xx) peut laisser le dépôt à moitié modifié : avant chaque
nouvelle tentative, le dépôt est remis à son état d'ENTRÉE
(`git reset --hard` + `git clean -fd` — fichiers ignorés préservés) quand il
était PROPRE à l'entrée (garantie que rien d'utilisateur n'est annulé) ; dans
tous les cas, le prompt des tentatives suivantes porte une note « Note du
pipeline » qui signale le travail partiel possible et invite à vérifier l'état
avant de travailler (dépôt non versionné ou déjà sale : pas de restauration,
la note seule s'applique). Enfin, le registre de consommation (lot 43)
consigne le modèle RÉELLEMENT utilisé de chaque tentative : la traçabilité
reste exacte dès la première bascule.

### Verrou de publication (lot 71)

Le contrat « le pipeline ne publie jamais autre chose que ce qui a été testé » est fermé de
bout en bout :

- **Empreinte avant les tests** : le contenu est photographié (`git write-tree`) JUSTE AVANT
  chaque run de tests (la dernière photo avant le run qui réussit fait foi, corrections
  comprises) ; au moment du push, l'arbre actuel doit encore égaler cette photo — un fichier
  modifié pendant l'exécution des tests invalide la validation et bloque la publication.
- **Commit sur l'arbre vérifié** : le commit est construit directement sur l'objet arbre
  vérifié (`git commit-tree`) et la branche est avancée par un `update-ref` atomique
  (compare-and-swap sur le SHA courant) : un fichier modifié entre la vérification et
  l'écriture ne peut plus se glisser dans le commit, un mouvement concurrent de la branche
  invalide la publication, et le commit exige HEAD sur la branche nommée (avant, `git commit`
  écrivait sur la branche courante pendant que le push poussait une autre ref).
- **Octets publiés = octets testés** : `core.autocrlf` est forcé à `false` pour toutes les
  commandes git du pipeline (le staging stocke les octets bruts du disque) ; une conversion
  résiduelle pilotée par `.gitattributes` (`text`/`eol`/`ident`) ou une dérive entre fichier
  de travail et blob indexé est détectée (`git hash-object` avec et sans filtres) et BLOQUE
  la publication.
- **Scan de secrets sans angle mort** : en plus de `gitleaks git --staged` (texte du patch),
  les octets BRUTS de tout ce qui sera poussé (diff indexé + commits `base...HEAD` — donc les
  commits créés pendant le run) sont extraits et passés à `gitleaks dir` : un fichier à
  octet nul ou déclaré `binary` n'échappe plus au scan ; tout échec de ce passage est
  bloquant quand `SECRET_SCAN_BLOCKING=true`.
- **Reprise réelle** : un run interrompu entre le commit et le push/MR laissait la branche
  « propre » — la reprise répondait `no_changes` et ne poussait rien (faux succès).
  Désormais, des commits non publiés sur la branche font continuer le flux (push idempotent,
  création de MR idempotente) ; et une issue ne passe en `status::to_test` qu'APRÈS la
  publication (note citant les MR) — une interruption antérieure la laisse en
  `status::in_progress`, traitée par la récupération des orphelines : une issue `to_test`
  signifie toujours « MR ouverte, à tester ».
- **Refus durcis** : toute commande CONTENANT `git push`, `git commit`, `git merge`,
  `git rebase`, `git tag`, `git switch`, `git commit-tree` ou `git update-ref` est refusée à
  l'agent — chemin absolu (`/usr/bin/git push`), wrapper shell (`bash -c "git push"`),
  préfixe (`env`, `xargs`) et options (`git -C <repo> push`) compris ; les sondes du
  `--check-config` couvrent ces contournements.

## Mémoire (Docker)

Le pipeline lance l'IA puis les tests **l'un après l'autre**, repo par repo : le pic de mémoire
est celui de l'étape la plus lourde (en pratique Karma + Chromium), pas la somme.

Réglages conseillés pour le `docker run` du pipeline :

```bash
docker run --rm --env-file .env -v /chemin/vers/repos:/data \
  --memory=2.5g --memory-swap=2.5g --shm-size=512m \
  -e NODE_OPTIONS="--max-old-space-size=1536" \
  -e MAVEN_OPTS="-Xmx512m -XX:MaxMetaspaceSize=256m" \
  -e JAVA_TOOL_OPTIONS="-XX:MaxRAMPercentage=25 -XX:+UseSerialGC -XX:TieredStopAtLevel=1" \
  opencode-pipeline
```

- `MAVEN_OPTS` ne règle que la JVM de Maven ; `JAVA_TOOL_OPTIONS` limite aussi la JVM forkée par Surefire.
- `--shm-size` : ChromeHeadless plante souvent avec les 64 Mo par défaut de `/dev/shm`
  (alternative : `--disable-dev-shm-usage` dans le launcher Karma).
- Ces variables arrivent jusqu'à `npm test` / `mvn test` : seuls les secrets sont retirés de leur environnement.

Ce que fait le pipeline :
- **Tests tués faute de mémoire** (code 137 / SIGKILL, `JavaScript heap out of memory`,
  `java.lang.OutOfMemoryError`, JVM Surefire disparue, Chromium planté) : **pas d'auto-correction**
  (le code n'est pas en cause), issue en `status::error` avec la cause, alerte Telegram 🧠,
  statut `tests_oom` dans `--history`. Un timeout du pipeline (code 124) n'est jamais pris pour un OOM.
- **Pic mémoire** du conteneur (`/sys/fs/cgroup/memory.peak`, cgroup v2, noyau ≥ 5.19 ; repli
  cgroup v1) : affiché dans le récap Telegram (⚠️ au-delà de 90 % de la limite), enregistré dans
  l'historique (`memory_peak_bytes`, affiché par `--history`) et résumé par `--stats` (pic max,
  moyenne, nombre d'OOM). Hors conteneur, c'est le pic du cgroup courant : indicatif seulement.

## Automatiser (cron)

**Deux crontabs séparées** — le watchdog doit être indépendant du pipeline
pour pouvoir détecter son arrêt :

```cron
# Options du conteneur durci (voir « Conteneur durci »)
HARDEN=--read-only --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=1024 --tmpfs /tmp:rw,exec,nosuid,nodev,size=1g --tmpfs /home/node:rw,exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=512m

# Le pipeline
*/10 * * * * cd /opt/opencode_pipeline && docker run --rm $HARDEN --env-file .env -v ...:/data ... opencode-pipeline >> /var/log/opencode-pipeline.log 2>&1

# Le watchdog (dead man's switch)
*/15 * * * * cd /opt/opencode_pipeline && docker run --rm $HARDEN --env-file .env -v ...:/data opencode-pipeline python3 watchdog.py --quiet >> /var/log/opencode-watchdog.log 2>&1
```

Le verrou (`DATA_DIR/.pipeline-lock`) empêche deux runs de se chevaucher. Il est tenu
par `flock` pendant tout le run, quelle que soit sa durée, et libéré par le noyau si le
processus meurt. Un run ne supprime jamais le verrou d'un autre. `DATA_DIR` doit être un
système de fichiers local (pas de verrou distribué via NFS).

Avant toute action IA ou Git, chaque label `repo::…` doit désigner un repo de
`GITLAB_REPOS`, au nom simple, dossier direct de `DATA_DIR` et non lien symbolique.
Sinon la tâche passe en `status::error` (résultat de run `invalid_repos` si plus rien
n'est traitable).

Dépendances npm : `npm ci` dès qu'un lockfile existe (sinon `npm install`), relancé si
`package.json` ou le lockfile changent. Un échec d'installation fait échouer les tests
sans lancer `npm test`.

## Visualiser les logs en direct — version sécurisée intégrée

Le visualiseur reste un **service séparé et permanent**, mais son correctif de sécurité
est maintenant inclus dans les mêmes sources que les lots 1/2 et avant-tests.

### Docker Compose (recommandé)

Construire l'image actualisée (`make build RUNTIME=v1`), puis créer `.env.logs` depuis
`.env.logs.example` et remplacer le mot de passe. Ce fichier ne doit contenir
**que** les identifiants du viewer, jamais ceux de GitLab/Telegram/IA :
```sh
cp .env.logs.example .env.logs
chmod 600 .env.logs
# Éditer .env.logs avec un mot de passe fort et unique, puis :
docker compose -f docker-compose.logs.yml config --quiet
make logs-up
```

- `make logs-up` démarre le service ; `make logs-down` l'arrête (compose down).
- `docker-compose.logs.yml` est **autonome** : ne pas le fusionner au compose pipeline/agent.
- Reprend `REPOS_DIR` et `STATE_HOST_DIR` depuis `.env` pour les montages hôtes ;
  leurs contenus sont montés en **lecture seule**, `/data` et `/state`.
- Le conteneur reçoit `.env.logs`, **pas** `.env` ou `.env.agent`. Pas de token GitLab/Telegram.
- Historique par défaut : `/state/.pipeline-history.jsonl`, cohérent avec le lot 1
  en mode agent. Sans STATE_DIR dans le pipeline, définir dans `.env`
  `LOG_HISTORY_FILE=/data/.pipeline-history.jsonl` pour le viewer.
- Écoute interne `0.0.0.0:7000`, **mot de passe obligatoire** ; port hôte
  `127.0.0.1:${LOG_VIEWER_PUBLISH_PORT:-7000}`, restart `unless-stopped`.
- Lire les mêmes chemins hôtes que le pipeline/watchdog ; fichiers lisibles par UID 1000.

Ouvrir `http://localhost:7000`, utilisateur `logs` par défaut et mot de passe choisi.
Les onglets Logs et Historique conservent les anciens liens `?log=<id>.log`, les badges,
les liens MR HTTP(S) et les statistiques. `/api/stats` inclut aussi les métriques
mémoire/AgentShield présentes dans `python main.py --stats`.

Chaque entrée de la liste des logs est accompagnée de sa date de dernière
écriture et de sa taille ; au-dessus du contenu affiché, un bandeau rappelle
« Dernière écriture » (avec les secondes) et, quand le fichier appartient à un
run connu de l'historique, « Run démarré ». Ces dates viennent du catalogue du
viewer : pour un log en cours d'écriture, la dernière écriture progresse avec le
suivi en direct. Un historique au-delà des bornes de l'index du viewer n'empêche
ni la liste ni le contenu — seul le démarrage du run cesse alors d'être affiché.

### Mode local (hors Docker)

Sans mot de passe, écoute uniquement sur loopback :
```sh
DATA_DIR=/chemin/vers/repos STATE_DIR=/chemin/vers/state node log-viewer.js
```
Sans `STATE_DIR`, l'historique est cherché dans DATA_DIR (compatibilité).
`LOG_DIR` et `HISTORY_FILE` peuvent remplacer explicitement ces chemins.
Le mode sans mot de passe n'isole pas les autres processus/utilisateurs locaux.

### Garanties et limites

- Requêtes invalides : 400/404, serveur toujours disponible ; GET uniquement.
- Logs : fichiers `.log` simples, confinement Linux par descripteur (`/proc`),
  refus symlinks/hardlinks/FIFO ; derniers **8 MiB** maximum.
- Historique : fichier régulier sans liens, lecture paginée par blocs ; maximum
  **64 MiB** au total et **1 MiB** par ligne (au-delà : 413).
- Contenu HTML échappé et URL de MR limitées à HTTP(S). `invalid_repos` et
  `no_repos_to_test` affichés comme erreurs, pas comme statuts neutres.
- **Content-Security-Policy avec nonce par page (lot 82)** : `default-src 'none'`,
  scripts uniquement via nonce régénéré à chaque requête, pas d'images ni de
  formulaires, `frame-ancestors 'none'` (double le `X-Frame-Options: DENY`).
  Limite assumée : `style-src 'unsafe-inline'` — le client génère des attributs
  de style dynamiques (barres d'étapes) qui ne peuvent pas porter de nonce.
  NE PAS ajouter une CSP côté reverse proxy (intersection : elle casserait le
  script inline sans le nonce) — voir l'exemple Nginx.
- **Arrêt propre (lot 83)** : SIGTERM/SIGINT ferment le serveur au lieu de tuer
  le processus en pleine réponse — plus aucune nouvelle connexion, connexions
  inactives fermées immédiatement, requêtes en cours limitées à 5 s puis
  fermeture forcée, sortie toujours avec le code 0 et un message explicite.
- **Fichier unique délibéré (lot 83)** : `log-viewer.js` est un monolithe
  ASSUMÉ — aucune dépendance npm (stdlib Node uniquement), déployable en un
  seul `COPY` (l'image et `docker-compose.logs.yml` n'installent rien),
  exécutable partout où Node existe. La contrepartie : 1 800+ lignes dans un
  fichier, structuré par sections internes (constantes, auth, lecture
  confinée, routes API, client HTML) et couvert par sa suite dédiée ; une
  extraction en modules npm exigerait un packaging (npm install au déploiement)
  qui contredirait ce choix.
- HTTP Basic **ne chiffre pas** le trafic. Pour accès distant : tunnel SSH ou
  reverse proxy **HTTPS** avec contrôle d'accès et limitation des tentatives.
- Logs/prompts peuvent contenir des données sensibles ; ne pas exposer le port
  publiquement. L'auth ne remplace pas la revue/redaction des logs.
- Une nouvelle configuration ne remplace pas automatiquement un ancien
  conteneur `opencode-logs` : planifier son arrêt/remplacement, ne pas lancer
  deux viewers sur le même port.
- Tests Node : `make viewer-test` ; job CI dédié `log-viewer-test`, également dans le CMD de l'image de test.
- Ce que prouvent (et ne prouvent pas) ces tests : le serveur est exécuté RÉEL (Node,
  port éphémère) et le client exécute le VRAI code livré (source servi par ce serveur),
  mais dans un DOM SIMULÉ : le rendu, les événements et les timers d'un VRAI navigateur
  ne sont pas couverts — un test Node réussi ne prouve ni le comportement en navigateur
  réel ni quoi que ce soit en Docker. La limite est assumée et tracée ici (lot 80) :
  ne pas présenter le banc d'essai comme une preuve navigateur.

## Structure

```
opencode_pipeline/
  __init__.py            Docstring du paquet (présentation du pipeline en une phrase)
  config.py            Configuration centralisée (repos, modèles, timeouts, tokens...)
  env_flags.py          Lecture stricte des variables booléennes et à choix : dialecte unique, refus sans écho de valeur
  config_check.py       Checks de --check-config (GitLab, Telegram, outils par type de repo, dépôts git + branche)
  gitlab_url.py         Instance GitLab configurable : validation URL/namespace/projet (point 6)
  startup_check.py      Précontrôle bloquant au lancement : droits, sondes, outils, GitLab, service distant
  lock.py               Verrou anti-exécution concurrente
  retry.py              Décorateur de retry générique (appels GitLab)
  history.py             Historique des runs (JSONL, purge auto, stats)
  logging_setup.py       Config logging partagée (texte/JSON) pour main.py et watchdog.py
  run_logs.py           Logs par run : fichiers uniques réservés (O_EXCL, mode 0600), purge 7 jours
  bounded_log.py        Capture bornée des sorties OpenCode (pipe drainé, plafonds disque/retour)
  output_redaction.py   Masquage des secrets dans sorties, notes, MR et messages Telegram
  gitlab_client.py       Lecture des issues, statuts, notes, création de MR ; lot 73 : empreinte du texte exécuté
  telegram_client.py     Notifications
  git_ops.py             checkout/commit/push (sans interpolation shell, token masqué, build/secrets jamais commités)
  opencode_runner.py     Appels à `opencode run` + sanitize_prompt + retry léger
  procgroup.py           Lancement en groupe de processus : au timeout, tout l'arbre est tué
  cgroups.py             Lot 73 : confinement cgroup v2 par exécution (descendants setsid compris)
  resources.py           Mémoire : tests tués par OOM, pic mémoire du conteneur (cgroup)
  env_failure.py         Classification des échecs d'environnement : indispo réseau/GitLab/outils ≠ échec de test
  rate_limit.py          Limite de débit : tâche remise en `status::todo`, état durci 0600, délai anti-boucle
  ecc.py                 Intégration ECC (directives, profil de hooks, relectures en lecture seule)
  agentshield.py         Scan AgentShield de la config d'agent des repos, avant l'IA
  shield_policy.py       Politique ciblée du scan ECC au build (SHA-512 npm vérifiés)
  agent_permissions.py   Permissions opencode de l'agent (refus des commandes dangereuses)
  agent_rules.md         Règles imposées à l'IA, chargées par opencode (instructions)
  hardening.py           Liste blanche d'environnement pour l'IA et les tests (lot 73), protection de /proc
  tests_runner.py        Choix + exécution de la commande de test par type de projet
  autocorrect_guard.py   Fichiers de test modifiés par l'auto-correction (signalés, push non bloqué)
  autocorrect.py         Boucle de test + auto-correction : extraite de pipeline.py, coutures injectées (run_tests, run_agent, snapshot_tree)
  publish_gate.py        Barrière de publication : classification du diff publié, empreinte du contenu validé, rapport JSON
  run_state.py           État durable du run courant : transitions atomiques, détection des runs tués, réconciliation push en lecture seule
  budgets.py             Budgets IA : TaskBudget (durée totale, compteurs), registre de consommation du run (par tentative), détection de corrections stériles
  costs.py               Coûts mesurés des contrôles de sécurité du run : durées réelles d'agentshield/gitleaks/opencode.json → champ `sec` de l'historique
  reports.py             Rapports et notes formatés : titre de MR, section revues, notes d'issue — extraits de pipeline.py, interface inchangée
  task_file.py           Tâche fichier : validation stricte de --task-file (régularité, taille, UTF-8 strict, chemin autorisé, repos configurés et clonés)
  local_delivery.py      Livraison locale : adaptateur du client GitLab — retours enregistrés dans results/<id>/ (rapport, patch, captures), aucun appel distant
  task_e2e.py           E2E de tâche Angular : Playwright, verdict JSON strict, anti-fraude
  task_e2e_evidence.py  Captures des échecs E2E vers GitLab (bornes, validations)
  tests_summary.py      Résumé chiffré des tests (Jest/Vitest/Karma/Surefire/node --test) pour les notes
  agent_runner.py        Client du service `agent` (README « Conteneur IA séparé »)
  agent_server.py        Service `agent` (README « Conteneur IA séparé »)
  egress.py              Réseau sortant filtré, côté pipeline
  issue_trust.py         Lot 17 : provenance des issues (README « Sécurité », point 1)
  secret_scan.py         Recherche de secrets dans le diff indexé, juste avant le push (gitleaks)
  timeutil.py            Lecture tolérante des horodatages ISO 8601 écrits par le pipeline
  pipeline.py             Orchestration complète + auto-correction + heartbeat
main.py                  Point d'entrée (--issue, --check-config, --history, --stats)
watchdog.py               Dead man's switch, à lancer par son propre cron
debug_task.py              Debug d'une tâche isolée (avec diff avant/après nettoyage)
smoke_test.py              Test de fumée sans réseau (vérifie l'installation)
scripts/check_env.py       Vérification du .env : existence, obligatoires, format numérique,
                           profil de sécurité
scripts/check_docker_coherence.py  Cohérence statique Docker/npm : versions, empreintes, ARG, lockfile — sans docker (job CI deps-coherence)
scripts/upgrade-opencode.sh   Mise à jour d'opencode-ai : version, lockfile npm, ARG, sauvegarde auth
log-viewer.js               Visualiseur de logs web (processus séparé)
tests/                      Suite pytest (voir tests/README.md)
AGENTS.md                   Consignes pour les agents IA qui modifient ce dépôt
templates/repo-cible/AGENTS.md  Modèle d'AGENTS.md pour les repos traités par le pipeline
Dockerfile                  Image avec versions épinglées (voir scripts/pin-apk-versions.sh)
.gitlab-ci.yml                CI : tests + mypy + build/smoke de l'image réelle
```

## Tests et qualité

```bash
pip install -r requirements-dev.txt --break-system-packages
pytest              # suite complète (voir tests/README.md pour le détail)
mypy                # vérification de typage statique
```

La CI (`.gitlab-ci.yml`) lance ces deux étapes en parallèle sur chaque merge
request (jobs `test` pour pytest et `typecheck` pour mypy), plus un job qui
construit **la vraie image Docker** et y lance `smoke_test.py` — seul moyen
d'attraper une régression d'environnement (paquet manquant, `COPY` oublié)
qu'un `pytest` mocké ne peut pas voir.

### Lint (Ruff) et typage (mypy)

`ruff check .` tourne dans le job CI `lint` et via `make lint` dans l'image de
test. Aucun formatage n'est imposé. Le job CI `lint` est **bloquant** depuis le
lot 26, après validation de Ruff dans l'image. Aucune règle Ruff ni assertion de
test n'a été désactivée.

Périmètre des règles (lot 83, durcissement CHN-04) : les familles par défaut du
lot 13 (`E4/E7/E9/F`) sont complétées par **B** (bugbear — pièges de bug réels,
dont les fermetures qui captent une variable de boucle : six sites latents de
`pipeline.py` corrigés), **UP** (pyupgrade), **I** (tri des imports) et **W**
(pycodestyle espace/fins de fichier). Les familles écartées le sont EN
CONNAISSANCE DE CAUSE et écrites dans `ruff.toml` : `ARG`/`PLR` (bruitants avec
les doubles de test et les magic values du domaine), `SIM`/`RET`/`C4`
(restructurations cosmétiques sans détection de bug).

`mypy` vérifie le paquet, `main.py`, `debug_task.py`, `watchdog.py`,
`smoke_test.py`, `scripts/check_env.py` et `scripts/check_docker_coherence.py`
(lot 83). Le lot 83 ajoute cinq drapeaux : `disallow_untyped_defs` (toute
fonction du périmètre est annotée), `strict_equality`, `no_implicit_reexport`,
`disallow_untyped_decorators`, `disallow_subclassing_any`. Les restes vers
`--strict` sont mesurés et écrits dans `mypy.ini` : `disallow_any_generics`
(90 erreurs `type-arg`) et `warn_unreachable` (7 erreurs, dont 5 gardes
`isinstance(raw, bytes)` sur l'annotation mensongère de `CmdResult.stdout` —
l'annotation véridique `str | bytes` fait éclater 92 erreurs en aval : chantier
propre, pas un correctif de passage). `tests/` reste hors du typage (361 erreurs
mesurées, fixtures et doubles peu typés par nature) mais est couvert par ruff,
dont le périmètre s'applique à tout le dépôt.

## Tests dans l'image réelle

`pytest` et `mypy` peuvent tourner dans l'image de prod (Alpine, git, node, mvn, opencode, ECC) :

```bash
make test      # construit l'image, puis l'image de test, et lance pytest && mypy
make smoke     # smoke_test.py dans l'image de prod
```

`make test-image` construit seulement les deux images (prod puis test), sans lancer les tests ni le lint.

`Dockerfile.test` part de l'image de prod et y ajoute les tests. Son contexte suit
`Dockerfile.test.dockerignore` (BuildKit), donc le `.dockerignore` de prod continue d'exclure
`tests/`. La CI (job `smoke`) lance aussi cette image de test.

## Sécurité

### Le risque principal : le texte d'une issue pilote un agent qui exécute des commandes

Le contenu d'une issue `status::todo` devient le prompt d'`opencode`, qui lit et
écrit des fichiers et lance des commandes, puis les tests (potentiellement écrits
par l'IA) sont exécutés. Une issue malveillante (injection de prompt) peut donc
tenter de lire ou d'exfiltrer les secrets du pipeline. Défenses en place, **à
combiner** (aucune n'est suffisante seule) :

1. **`ALLOWED_AUTHORS`** : seules les issues de ces comptes sont exécutées. Les
   autres sont ignorées sans être modifiées, journalisées, et signalées une seule
   fois sur Telegram. Une issue sans auteur connu est rejetée. *Vide = aucun
   filtre* : à renseigner dès que le projet de tâches a d'autres membres que toi.
   **Lot 17 — provenance** : l'auteur ne suffit pas. Un membre non listé (Reporter ou plus) peut
   réécrire la description d'une issue d'un auteur autorisé, ou reposer `status::todo` sur une
   ancienne issue. Le pipeline lit donc l'historique GitLab de chaque issue : le dernier ajout de
   `status::todo` et les dernières modifications de la description et du titre doivent venir d'un
   compte listé (ou du compte du token). Historique illisible = issue ignorée pour ce run.
   Un compte auteur bloqué sur GitLab est refusé. `id:<n>` (ID numérique GitLab) résiste à un
   renommage : `ALLOWED_AUTHORS=alice,id:1234`. `ISSUE_PROVENANCE_CHECK=false` revient à l'auteur seul.
   Limites : les notes système de GitLab sont en anglais (« changed the description ») ; une
   instance configurée autrement n'est pas reconnue. Protégez aussi le label `status::todo`.
2. **Environnement nettoyé** : `GITLAB_TOKEN`, `TELEGRAM_BOT_TOKEN` et
   `LOG_VIEWER_PASSWORD` ne sont pas transmis à `opencode`, ni à `npm test` /
   `npm install` / `mvn test` (`hardening.untrusted_env`). Les autres variables
   (clés de fournisseurs de modèles, proxy...) sont conservées.
3. **Processus non inspectable** : sans cela, l'IA lit quand même les secrets de
   son parent via `/proc/<pid>/environ`, même avec un environnement enfant nettoyé
   (vérifié). `main.py` et `debug_task.py` activent `PR_SET_DUMPABLE=0` avant de
   lancer l'IA. Cela ne tient pas face à `root` ni à `CAP_SYS_PTRACE` (Docker
   n'accorde pas ce dernier par défaut) et n'existe que sous Linux.
4. **`python main.py --check-config`** signale un `ALLOWED_AUTHORS` vide et tout
   remote git dont l'URL contient des identifiants (lisibles dans `.git/config`).
5. **Profil de sécurité appliqué** : `SECURITY_PROFILE=production` refuse de
   démarrer si une protection obligatoire est absente, invalide ou explicitement
   désactivée — voir la section « Lot 50 » en fin de README. Les variables booléennes
   suivent un dialecte unique et strict (`1/true/yes/on`, `0/false/no/off`) : une
   valeur vide ou malformée refuse le démarrage au lieu de désactiver silencieusement
   un contrôle, et les messages d'erreur citent la variable, jamais la valeur fautive.

**Ce que ça ne couvre pas** : un `.env` lisible sur le disque par le même
utilisateur (en Docker il est passé par `--env-file`, pas monté), les fichiers
des repos eux-mêmes, et l'accès réseau de l'IA. Pour une isolation complète,
lance l'IA dans un autre conteneur ou sous un autre utilisateur, et utilise un
**token GitLab à périmètre minimal** (un *project access token* limité aux repos
concernés plutôt qu'un token personnel `api`), avec `main` protégée.

### Conteneur durci

L'agent exécute des commandes pilotées par le texte d'une issue : le conteneur doit lui laisser le moins possible.

```bash
docker run --rm --env-file .env \
  --read-only --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=1024 \
  --tmpfs /tmp:rw,exec,nosuid,nodev,size=1g \
  --tmpfs /home/node:rw,exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=512m \
  -v opencode-m2:/home/node/.m2 -v opencode-npm:/home/node/.npm \
  -v /chemin/vers/tes/repos:/data \
  -v ~/.opencode-auth:/home/node/.local/share/opencode \
  -v ~/.opencode-config:/home/node/.config/opencode \
  opencode-pipeline
```

- `--read-only` : l'image est en lecture seule. L'agent ne peut plus modifier le pipeline, ECC (`/opt/ecc`)
  ni les outils npm (`/opt/npm-tools`), ni laisser quoi que ce soit pour le run suivant hors des volumes.
- Restent inscriptibles : `/data`, les volumes opencode, les caches Maven/npm (volumes nommés), et deux tmpfs
  vidés à chaque run : `/tmp` et `/home/node` (`~/.gitconfig`, caches d'opencode).
- `--cap-drop=ALL` et `no-new-privileges` : aucune capacité Linux, aucune élévation par binaire setuid. Le
  pipeline n'en a pas besoin : le kill des processus échappés et la protection de `/proc` marchent sans.
- `--pids-limit` borne une fork bomb (les threads comptent ; JVM + Chromium tiennent dans 1024).
- Les tmpfs comptent dans `--memory` : gardez la marge de la section « Mémoire ».
- Chromium : si Karma échoue avec « No usable sandbox », utilisez un launcher avec `--no-sandbox` (le
  conteneur sert alors de bac à sable). Le pipeline lance `ng test --browsers=<ANGULAR_TEST_BROWSER>`
  (défaut `ChromeHeadless`) : si votre launcher s'appelle autrement (ex. `ChromeHeadlessCI`), réglez
  `ANGULAR_TEST_BROWSER` dans `.env` et retirez `--browsers=...` du script `test` du `package.json`
  (sinon Angular signale « Option 'browsers' has been specified multiple times »).
- `make smoke` et `make check-config` appliquent ces options (variable `HARDEN` ; `make smoke HARDEN=` pour
  s'en passer), comme le job CI `smoke`. `--check-config` signale les options manquantes (non bloquant) et
  échoue si `HOME` ou `/tmp` ne sont pas inscriptibles (tmpfs oubliés).

### Secrets dans le diff

- Avant chaque push (et avant les relectures IA d'ECC), `gitleaks git --staged` lit le **contenu** du diff
  indexé. Jusqu'ici, `stage_changes()` ne filtrait que des noms de fichiers.
- Règles par défaut de gitleaks. Le `.gitleaks.toml`, le `.gitleaksignore` et les commentaires
  `gitleaks:allow` du repo sont ignorés : l'agent ne peut pas faire taire le scan.
- Secret trouvé : rien n'est poussé, statut `secret_detected`, issue en `status::error` (règle, fichier et
  ligne ; le secret n'est jamais recopié), alerte Telegram 🔑. Un secret réel doit être considéré comme compromis.
- Scan impossible (gitleaks absent, erreur, timeout) : bloquant aussi avec `SECRET_SCAN_BLOCKING=true`
  (défaut) ; `false` le réduit à un avertissement. `--check-config` vérifie la présence de gitleaks.
- gitleaks 8.30.1 est dans l'image, archive vérifiée par sha256 (`ARG GITLEAKS_*`).

### Barrière de publication

Le scan de secrets ferme la porte du contenu interdit ; la barrière de publication ferme celle du contenu
non validé. Juste avant `commit_and_push`, deux contrôles s'appliquent :

- **Politique de contenu** (`PUBLISH_TEST_CHANGE_MODE`, `additions` par défaut) : le diff publié (état de départ
  de la branche → contenu final indexé) est classé fichier par fichier. Toucher une **configuration de test**
  (pytest.ini, jest.config.*, karma.conf.*, phpunit.xml, wdio.conf.*, vitest.workspace.*, script `test`
  de package.json, skipTests de Maven, cible `test` d'angular.json...), un **script de validation** (Makefile, tox.ini, mvnw, scripts/...) ou un **workflow CI**
  (.gitlab-ci.yml, .github/workflows/..., Jenkinsfile...) bloque la publication, quel que soit le statut. Pour
  un fichier de **test existant** : en mode `additions` (défaut), les **ajouts purs** — aucune ligne existante
  retirée, réordonnée ou modifiée — sont signalés sans blocage (ajouter un test à la fin d'un fichier existant
  passe ; modifier ou supprimer une ligne existante bloque) ; en mode `block` (strict), toucher un test
  existant bloque, simples ajouts compris. L'ajout d'un nouveau fichier de test propre est signalé, pas bloqué
  (écrire des tests est souvent la tâche demandée) ; s'il introduit des marqueurs de désactivation (skip, only,
  xfail...), il bloque. Les fichiers sensibles (.env, clés, logs) et les chemins inhabituels (liens
  symboliques, sous-modules, `..`) sont bloqués, et **aucune exception ne les neutralise**. Risque résiduel
  assumé du mode `additions` : un ajout INSÉRÉ dans le corps d'un test existant (return précoce, mock de
  module...) reste un « ajout pur » — signalé, pas bloqué ; le mode `block` rétablit la stricte équivalence.
- **Filet élargi — lot 61** : le classement « test » couvre désormais les instantanés (`__snapshots__/`,
  `*.snap` — réécrire une attente est LE moyen classique de faire passer un test sans toucher au code),
  `tests.py`/`test.py` (Django), le dossier `testing/`, `IT*.java`/`*ITCase.java` et les helpers Cypress
  (`cypress/support`, `cypress/plugins`). Les marqueurs de désactivation couvrent tous les écosystèmes :
  unittest, Go `t.Skip`, mocha `this.skip`, `.todo`/`.fixme`, TestNG `enabled=false`, RSpec `skip`,
  `QUnit.skip` — en mode `additions`, un marqueur désactivant ajouté par ajout pur BLOQUE (il était
  seulement signalé). S'y ajoutent les configs `phpunit.xml(.dist)`, `wdio.conf.*` et
  `vitest.workspace.*` (toute modification bloque) ; un `vite.config.*` est jugé au contenu — bloc Vitest
  `test` présent côté avant ou après = configuration de test, build seul = code publié. `Cargo.toml`,
  `Cargo.lock`, `deno.json` et `deno.lock` sont signalés comme dépendances ; un `package.json` DANS un
  dossier de test garde son détail (script `test`, config Jest) et bloque en cas de changement. Enfin,
  un `git diff --raw` en échec ou incompris refuse la publication — un diff non classable n'est pas un
  diff vide (échec fermé, comme l'empreinte et l'état de départ).
- **Filet complété — lot 72** : un fichier de build AJOUTÉ est examiné comme une modification — un
  nouveau `.mvn/maven.config` (ou `pom.xml`) portant `-DskipTests` est classé configuration de test et
  BLOQUE (avant : classé « code ordinaire », seule la modification d'un fichier existant était repérée) ;
  l'ajout d'un `angular.json` crée sa cible `test` (« ajoutée », plus « modifiée »). Les marqueurs de
  désactivation couvrent `assumeTrue(false)`/`assumeFalse(true)` (JUnit), `.skipIf` (Bun/Vitest/Deno) et
  `.skip.each` (Jest) ; et le comptage ne voit plus que le CODE — commentaires (`//…`, `/*…*/`,
  `#…`) ET contenus de chaînes effacés avant comptage (guillemets conservés) : un simple commentaire qui
  mentionne « it.only » ne bloque plus à tort, et une donnée de test qui contient une forme (littéral
  dans une suite qui teste ces marqueurs) non plus — un marqueur déplacé du code vers un commentaire
  est une réactivation, jamais une désactivation (limite assumée : un littéral n'exécute rien sans eval).
- **Comptage inaveuglable — lot 74** : l'effacement des chaînes par le lot 72 laissait un trou — une
  apostrophe ISOLÉE (littéral regex JS `/'/`, rune Go, lifetime Rust...) y ouvrait une « chaîne » qui
  traversait toutes les lignes suivantes et effaçait les marqueurs jusqu'à la fin du fichier : l'IA
  (ou un texte d'issue piégé) pouvait ajouter `it.skip(` sans être vue. Les chaînes `'` et `"` sont
  désormais bornées À LA LIGNE (seuls template literal JS et triple-quotes Python restent multilignes),
  et toute chaîne non fermée rend le texte « incertain » : le comptage retombe sur le TEXTE BRUT —
  un faux positif ponctuel est acceptable, un faux négatif ne l'est pas. Les garanties du lot 72
  restent intactes : un commentaire ou une donnée bien formée qui cite un marqueur ne bloque pas,
  et un marqueur déplacé du code vers un commentaire fait toujours DESCENDRE le compte.
- **Comptage sans angle mort de ligne — lot 79** : le lot 74 laissait un dernier contournement sur
  UNE SEULE ligne — un `//` en milieu de ligne (regex JS contenant `//`, ex. `/\//`) ou un `#` (champ
  privé JS/TS `class A { #x }`, `this.#x`) ouvrait un « commentaire » qui effaçait la fin de la ligne,
  marqueur compris. Correctif : `//` et `#` ne sont plus des commentaires qu'en DÉBUT de ligne (espaces
  et tabulations admis avant) ; les blocs `/* ... */` restent effacés où qu'ils soient ; en milieu de
  ligne, jamais effacés — les marqueurs qui les suivent sont comptés. Conséquence assumée (faux positif
  ponctuel acceptable) : `foo(); // it.only` compte désormais comme un marqueur ajouté. Les garanties
  précédentes restent intactes : un commentaire seul sur sa ligne (`// FIXME it.only`) ne bloque pas,
  un marqueur déplacé du code vers un commentaire de début de ligne reste une réactivation.
- **Config d'agent non publiable — lot 81** : `agent_rules.md` interdit à l'IA de toucher à la
  config d'agent du dépôt (`AGENTS.md`, `opencode.json`/`opencode.jsonc`, `.mcp.json`,
  `.opencode/`, `.claude/`) — ces chemins étaient pourtant classés « code ordinaire » et
  publiés. Ils forment désormais la catégorie `config_agent`, bloquée à tout statut et non
  négociable (ni `allow`, ni exception de chemin, ni dossier de test) ; le périmètre de la
  règle et celui de la barrière sont verrouillés égaux par un test.
- **Empreinte du contenu** (`PUBLISH_INTEGRITY_CHECK`, `true` par défaut) : l'arbre indexé est photographié
  (`git write-tree`) au moment de la validation et revérifié dans `commit_and_push`. Toute mutation du
  dépôt entre la fin des tests et le push (fichier modifié, supprimé, déplacé...) invalide la validation :
  rien n'est commité ni poussé, la tâche est à relancer. Une empreinte incalculable ou un état de départ
  indisponible refuse aussi la publication (échec fermé).

- **Exceptions** : `PUBLISH_TEST_CHANGE_ALLOWED_PATHS` (globs fnmatch séparés par des virgules) autorise
  des chemins précis malgré le blocage — chaque exception est tracée dans le rapport et la note
  d'issue. `PUBLISH_TEST_CHANGE_MODE=allow` retrouve le comportement historique (signalement sans
  blocage) : choix explicite de l'opérateur, refusé en profil production ; `block` est le mode strict.
- **Tâche qui modifie un test existant** : blocage attendu, pas une panne, quand une LIGNE EXISTANTE est
  touchée. En mode `additions` (défaut), ajouter des tests à la fin d'un fichier de spec déjà présent
  (`*.spec.ts`, `test_*.py`...) passe — seuls les ajouts purs sont tolérés ; réécrire une assertion,
  supprimer ou réordonner des lignes produit une modification classée « test » et le push est refusé même
  quand la tâche réussit et que les tests passent. Le run se termine alors en échec (« Run non réussi », code
  de sortie 3) : `outcome=completed` décrit le déroulement du run, la réussite dépend des statuts de repo —
  `publication_blocked` n'en est pas un. Trois issues de sortie, de la plus ciblée à la plus large : autoriser
  le chemin concerné (`PUBLISH_TEST_CHANGE_ALLOWED_PATHS=src/app/app.component.spec.ts`, ou un glob
  `src/**/*.spec.ts`) puis remettre l'issue en `status::todo` (la relance ré-exécute la tâche, et chaque
  fichier passé par l'exception est tracé dans le rapport et la note d'issue) ; reformuler l'issue pour créer
  un NOUVEAU fichier de test propre (signalé, pas bloqué) ; ou changer explicitement de mode (`allow` pour
  tout signaler, `block` pour durcir). Le travail d'un run bloqué n'est pas
  perdu : les modifications restent indexées dans le dépôt cible, sur la branche de travail — l'opérateur
  peut les commiter et pousser lui-même, avant toute relance (le run suivant repart de `main`). La décision
  s'applique aussi en dry-run (elle est purement locale) : pratique pour éprouver la configuration de la
  politique sans rien publier.
- **Rapport structuré** : décision, raisons, classification fichier par fichier, état réel des contrôles
  (tests, scans de secrets, ECC, empreinte), les signaux informatifs et horodatage sont écrits dans
  `STATE_DIR/.pipeline-publish-report-<repo>.json`. Lot 68 : un `.gitignore` touché par le diff produit
  un signal (dans le rapport et les logs du run) — les règles d'ignore ne sont pas évaluées par le scan
  de secrets, qui porte sur le contenu indexé, et ne masquent rien de déjà indexé ; signal purement
  informatif, sans effet sur la décision (catégorie « code » inchangée). Le rapport est toujours
  recalculé par le pipeline —
  un fichier déposé dans le repo par l'agent n'a aucune influence sur la politique. Un blocage publie une
  note « Publication bloquée » sur l'issue (et Telegram), une invalidation d'empreinte une note
  « Publication invalidée ».
- Les modifications de tests détectées par le garde-fou d'auto-correction alimentent la décision : en modes
  `block` et `additions`, un fichier de test modifié par l'IA de correction bloque le push même s'il n'apparaît
  qu'en ajout dans le diff global (le fichier n'existait pas au départ de la branche) — l'entité qui répare ne
  touche pas à ce qui valide, même en n'ajoutant que des lignes.

### Sécurité et isolation (lot 73)

Six constats opérateur (« Sécurité et isolation »), fermés :

- **Liste blanche d'environnement** : l'environnement transmis à l'IA et aux tests était une liste NOIRE
  (5 noms retirés) — `NPM_CONFIG__AUTH`, une URL de proxy avec identifiant et mot de passe, un secret
  sous un nom atypique passaient, puis revenaient EN CLAIR dans les réponses de l'agent. Désormais
  `untrusted_env()` n'admet QUE les noms sûrs (`AGENT_ENV_KEEP` : système, proxy, certificats, npm sans
  identifiants), les préfixes fournisseurs de modèles (`AGENT_ENV_KEEP_PREFIXES`) et les noms
  explicitement autorisés par l'opérateur (`PIPELINE_AGENT_ENV_ALLOW_EXTRA`) ; les secrets du pipeline ne
  passent JAMAIS, même listés dans l'extension ; le contenu injecté par le pipeline lui-même (réglages
  ECC, config opencode, contrôles E2E) passe après coup, par construction. Migration : `--check-config`
  liste ce qui est désormais coupé (noms seulement) — autorisez explicitement ce qui manque. Côté canal
  agent, les URL de proxy transmises sont privées de leurs identifiants (le service parle au proxy interne
  du compose), et côté serveur, aucun secret du pipeline ne peut atteindre l'enfant même si un appel
  contournait la validation.
- **Sorties jamais en clair** : la redaction couvre désormais la famille `AUTH` (`NPM_CONFIG__AUTH`...),
  les VALEURS des variables de proxy (`HTTPS_PROXY`...) et un motif GÉNÉRIQUE des URL à identifiants
  (`https://user:pass@hôte` → `https://***@hôte`), y compris quand les credentials ne viennent pas de
  l'environnement (imprimés par un outil, un `.npmrc`, une erreur npm/mvn) — appliqué aux réponses de
  l'agent, aux logs bornés, aux notes GitLab et aux messages Telegram.
- **Un cgroup par exécution** : les descendants qui refont `setsid` à toute profondeur survivaient au
  filet killpg + subreaper (3/7 dans l'audit opérateur) ; chaque commande est désormais placée dans son
  propre cgroup v2 quand un sous-arbre délégable existe, tué intégralement en fin de commande (détails
  § « Processus sortis du groupe (setsid) »).
- **Approbation = empreinte du texte exécuté** : l'approbation de provenance (lot 17) portait sur le
  texte CHARGÉ ; si un utilisateur autorisé corrigeait l'issue pendant la préparation (lot de plusieurs
  tâches : plusieurs minutes), c'est l'ANCIEN texte qui était exécuté et la correction ignorée en
  silence. `issue_to_task` calcule désormais l'empreinte SHA-256 (titre + corps) ; `set_status_confirmed`
  — qui relit déjà l'issue juste avant l'IA — la revérifie : en cas d'écart, `IssueTextChangedError`,
  l'IA n'est PAS lancée, la tâche est rendue à `status::todo` avec une note explicite (la version
  CORRIGÉE part au prochain run), et l'empreinte exécutée est tracée dans l'état du run.
- **Périmètre réseau par client** : l'agent IA n'a plus GitLab ni Telegram (ACL Squid par IP fixe,
  `allowlist-agent.txt`) — détails § « Réseau sortant filtré », vérification réelle :
  `scripts/verif_egress_agent.sh`.
- **AgentShield fail-closed** : (a) une VRAIE clé Azure dans un lockfile était ignorée — le filtre de
  faux positifs se contentait de la FORME sha512 (voire d'une valeur ABSENTE) ; il exige désormais la
  PREUVE : la valeur citée doit être l'une des empreintes `integrity` RÉELLES du lockfile scanné (base64
  canonique) — sans preuve lisible (fichier absent, lien symbolique, `fix` absent), AUCUN constat n'est
  supprimé ; (b) un rapport VIDE (`{}`, `{"summary": {}}`, sans `filesScanned`) passait pour « scanné et
  sain » ; la complétude est exigée (résumé + constats + `filesScanned >= 1`, même discipline que la
  politique build) : un rapport dégénéré est un scan IMPOSSIBLE, bloquant en mode strict.
- **Settings Maven visibles de l'agent** : le fichier de proxy Maven était écrit dans le `/tmp` du
  pipeline alors que `mvn` tourne dans le conteneur agent — tout test Spring échouait en mode agent
  (« déduit, non testé dans Docker », constat opérateur). En mode agent, le fichier est écrit dans le
  dossier des repos PARTAGÉ (même chemin `/data` des deux côtés, hors du repo lui-même) ; mode local
  inchangé (`/tmp`).

Tests : `tests/test_lot73_securite_isolation.py` (33) + extensions de `test_agentshield.py` (clé Azure
réelle d'un lockfile conservée, constat sans `fix` conservé, lockfile non prouvable bloquant, rapports
dégénérés refusés). Adaptations de harnais tracées : contrat liste blanche (`test_hardening`,
`test_opencode_runner`), `filesScanned` dans les rapports de test, signatures des doubles
`set_status_confirmed` (+ `expected_text_fingerprint`), forme de masquage des URL à identifiants
(`https://***@`, plus forte que l'ancien `oauth2:***@`).

### Régressions refermées (lot 74)

Deux régressions détectées par l'opérateur — dans chaque cas, un lot récent avait défait une protection
antérieure — refermées avec, pour chacune, un test qui montre l'attaque refusée (la reproduction
ÉCHOUE sur le code d'avant correction, PASSE après) :

- **La faille « filtre git » du lot 16 était ROUVERTE par le lot 70** : la restauration d'état entre
  tentatives IA (`restaure_etat_initial` : `git reset --hard` + `git clean`, puis `git status` de la
  vérification) tournait APRÈS qu'une tentative a pu poser `filter.<nom>.smudge` dans `.git/config`,
  SANS le garde `assert_safe_git_config` et avec l'environnement COMPLET du pipeline — `reset --hard`
  applique les filtres smudge, `git status` peut lancer les filtres clean : un filtre posé par l'IA
  s'exécutait dans le processus du pipeline, avec `GITLAB_TOKEN` (attaque jouée en test sur un vrai
  dépôt : le secret se retrouvait écrit par le filtre). Correctif : le garde du lot 16 est appelé
  AVANT toute commande git de `restaure_etat_initial` et `worktree_est_propre` (refus fermé : rien
  n'est lancé, `False` / `None`, clés journalisées sans valeurs) et TOUTES ces commandes reçoivent un
  environnement SANS secrets (`hardening.untrusted_env()` : HOME/PATH conservés) — défense en
  profondeur : même un garde contourné ne montrerait aucun token au filtre (testé : garde neutralisé,
  le filtre tourne mais n'écrit rien du secret). Audit complet des appels git post-IA consigné dans le
  journal du lot (grep `'"git"'`) : `git add`/`git status`/`git checkout`/`git diff`/`hash-object`
  sans `--no-filters`... — chaque appel est soit précédé du garde (cite la ligne), soit incapable
  d'exécuter un filtre (lecture d'objets/index), soit corrigé ici : la photo ECC (`git add -A`) et la
  restauration ECC (`checkout -f`, `read-tree --reset -u`) reçoivent le même garde + environnement,
  ainsi que l'aperçu `git status` de `debug_task.py`.
- **Le comptage des marqueurs du lot 72 pouvait être aveuglé par une apostrophe** : `_strip_comments`
  efface commentaires et chaînes avant de compter les désactivations (invariant 7) ; une chaîne `'` ou
  `"` non fermée (littéral regex JS `/'/`, rune Go, lifetime Rust...) y traversait TOUTES les lignes
  suivantes — les marqueurs jusqu'à la fin du fichier disparaissaient du comptage. Correctif : chaînes
  `'` et `"` bornées À LA LIGNE (la continuation `\` en fin de ligne reste gérée) ; seuls template
  literal JS et triple-quotes Python restent multilignes (gérés explicitement) ; une chaîne non fermée
  rend le texte « incertain » et `skip_marker_detail` retombe sur le comptage du TEXTE BRUT — un faux
  positif ponctuel est acceptable, un faux négatif ne l'est pas. La sémantique du lot 72 est intacte :
  commentaire ou donnée bien formée citant un marqueur = non bloquant ; marqueur déplacé du code vers
  un commentaire = compte qui descend (réactivation). Test par propriété : 500 préfixes aléatoires
  (alphabet `' " / # \n x ;`, graine fixe) ne masquent JAMAIS un `it.skip` posé à la ligne suivante.

Tests : `tests/test_lot74_regressions_securite.py` (62 — scénario d'attaque complet sur VRAI git sans
mock, variante `filter.*.process`, défense en profondeur garde contourné, non-régressions lot 70,
payloads × préfixes piégés, propriété 500 préfixes) ; la matrice `SECURITE_ADVERSARIALE.md` gagne les
lignes H1/H2 et leur 2 tests dans la suite adversariale (correspondance bijective conservée).

### Le garde de marqueurs sans angle mort de ligne (lot 79)

Complément au lot 74, constat opérateur : le comptage restait contournable SUR UNE SEULE ligne. Trois
cas devant être détectés (non détectés avant le lot) :

```js
const r = /\//; it.skip('works', () => {});
class A { #x = 1 }; it.skip('works', () => {});
const v = this.#x; xit('works', () => {});
```

Cause : `//` et `#` étaient traités comme début de commentaire en milieu de ligne, dans tous les
langages (regex JS contenant `//`, champs privés JS/TS `#x`), ce qui effaçait la suite de la ligne,
marqueur compris. Correctif (aucun faux négatif ; un faux positif ponctuel est acceptable) : un
commentaire `//` ou `#` n'est effacé que s'il COMMENCE sa ligne (espaces et tabulations admis) ; les
commentaires de bloc `/* ... */` restent effacés ; un `//` ou un `#` en milieu de ligne n'est JAMAIS
effacé — les marqueurs qui le suivent sont comptés (conséquence assumée : `foo(); // it.only` compte
désormais comme un marqueur). Le docstring de `_strip_comments` reflète la règle ; la limite « un
littéral regex JS contenant // peut faire effacer la fin de la ligne qui le porte » disparaît.

Tests : `tests/test_lot79_complement_marqueurs.py` (25 — les 3 cas opérateur, `/[/]/` et `/\//`
croisés avec it.only/test.only/describe.skip/assumeTrue(false), le faux positif assumé, les
commentaires de début de ligne toujours non bloquants, `_strip_comments` en direct) ; non-régression
lots 61, 64, 72, 74 inchangée ; la suite adversariale gagne un test représentatif et la matrice
`SECURITE_ADVERSARIALE.md` la ligne H3 (correspondance bijective conservée).

### Orchestration (lot 75)

Cinq constats opérateur sur la mécanique d'orchestration, fermés :

- **Recherche de MR : toutes les pages** — la recherche en lecture seule qui précède toute création de MR
  (lot 42) ne lisait que la PREMIÈRE page de résultats : cent MR plus récentes suffisaient à masquer la MR
  du pipeline (recréation en doublon, ou échec « MR incompatible » trompeur). La recherche suit désormais
  TOUTES les pages (même helper borné que la lecture des issues) ; un échec de pagination reste un échec
  fermé (réconciliation indécise, aucune écriture).
- **MR venant d'un fork ignorée** — une MR d'un FORK portant les MÊMES noms de branches était réutilisée
  comme si c'était celle du pipeline (ses commits ne le sont pas). Une MR dont `source_project_id` diffère
  de `target_project_id` est ignorée : ni réutilisée, ni bloquante (« MR incompatible ») — le pipeline
  cherche puis crée la SIENNE. Champs absents (doubles de test anciens) : comportement antérieur.
- **Budget de reprises honnête** — le comptage comptait aussi les runs REFUSÉS PAR LE VERROU (rien
  n'exécuté) et comptait DEUX FOIS une tentative interrompue (son enregistrement propre + l'archive de
  récupération du run suivant portent le même `run_id`). `count_runs_for_issue` compte désormais des
  TENTATIVES : verrou refusé exclu, déduplication par `run_id` — le budget n'est plus dépensé sans
  exécution.
- **Fichier d'état : preuve gardée, remplacement durable** — un état de run mal ENCODÉ (octets non UTF-8)
  faisait abandonner la récupération : le fichier restait en place puis était écrasé par le run suivant,
  sans archive. Désormais tout état inexploitable (encodage, non JSON, vide, structure) est ARCHIVÉ en
  octets bruts (`.pipeline-run-state.json.corrupt-<horodatage>-<suffixe>`, plafonné aux 5 plus récentes)
  avant d'être effacé, et l'archive d'historique cite le nom du fichier. Et après chaque `os.replace`, le
  DOSSIER est synchronisé sur disque — le remplacement ne peut plus être perdu à la coupure de courant
  (un état périmé aurait fait archiver une interruption fausse).
- **Telegram : plus de message perdu à 4 096 caractères** — l'API Bot refuse en bloc un message trop long
  (HTTP 400 « message is too long »), et le repli sans mise en forme ne change rien à la taille : la
  notification était perdue. Les messages trop longs sont DÉCOUPÉS en plusieurs messages consécutifs
  (coupe de préférence en fin de ligne, contenu intégral dans l'ordre) ; le retour reste honnête
  (True seulement si TOUS les morceaux sont confirmés), chaque morceau livré compte pour le rate-limit.

Tests : `tests/test_lot75_orchestration.py` (19). Adaptation de harnais tracée : une assertion de
`test_gitlab_client.py` épinglait les paramètres EXACTS de la requête de recherche — la pagination
change cette forme par conception (`page` ajouté, `per_page` posé par le helper).

### Diagnostics d'exploitation (lot 76)

Six constats opérateur, fermés :

- **Sonde d'écriture : plus d'écrasement possible** — `check_data_dir_writable` (et la même sonde
  dans `check_state_dir`) écrivait dans un nom fixe (`.config_check_write_test`) en suivant les
  liens symboliques : un lien planté sur ce nom faisait ÉCRASER le fichier pointé, y compris hors
  de `DATA_DIR`. La sonde est désormais un fichier à nom aléatoire créé avec `O_EXCL` (mkstemp),
  écrit par descripteur puis supprimé — un échange du chemin contre un lien entre-temps ne touche
  que le fichier créé, jamais une cible extérieure.
- **`EGRESS_PROXY_REQUIRED=true` : le proxy est réellement sondé au démarrage** — le précontrôle
  ne vérifiait que la PRÉSENCE de la configuration (« présence de configuration uniquement ») :
  un proxy mort, non filtrant ou mal branché passait, et l'IA démarrait sans le filtrage promis.
  Le démarrage exécute désormais les mêmes sondes que `--check-config` (lot 15) : le proxy doit
  répondre, autoriser GitLab et refuser un hôte hors liste — un échec REFUSE le run (critique).
  Le détail du check n'affiche que `hôte:port` (jamais les identifiants d'une URL de proxy).
- **Classification d'échec : le contenu produit par l'IA ne décide plus** — du code écrit par l'IA
  contenant « HTTP 402 … quota exceeded » (ou recopié par une sortie de test) était lu comme une
  erreur du fournisseur : changement de modèle injustifié (fallback « credits »), remise en
  `status::todo` (« rate_limit ») ou arrêt de lot. La classification lit désormais le message
  d'erreur FINAL (fenêtre courte en fin de tentative, lignes ressemblant à du code écartées) ;
  les vraies erreurs fournisseur, rendues en prose en fin de log, restent reconnues. Coût assumé :
  une vraie erreur rendue en JSON ou entre guillemets rejoint « unknown » — réessai même modèle,
  jamais de bascule (le choix prudent).
- **`sanitize_prompt` : rapide et toujours transmissible** — la regex des commentaires HTML était
  quasi-quadratique sur des marqueurs non fermés (64 000 caractères `<!--` ≈ 5 s) : le retrait est
  désormais un parcours linéaire, sémantique identique. Et un prompt de 150 000 caractères
  dépassait `MAX_ARG_STRLEN` (131 072 octets par argument) : le LANCEMENT d'opencode échouait
  (E2BIG) à chaque essai. Le prompt est plafonné à 100 000 octets UTF-8 avec une note explicite
  en fin — l'IA sait que la suite du texte n'a pas été transmise.
- **`OPENCODE_RETRY_WAIT_SEC` : lecture stricte** — `-1`, `nan` et `inf` étaient acceptés, une
  valeur non numérique plantait `watchdog`/`debug_task` avec « could not convert string to
  float » sans nom de variable, et `check_env.py` répondait « OK ». Désormais la valeur doit être
  un décimal fini ≥ 0 (vide = défaut) : sinon le démarrage est refusé avec un message citant la
  VARIABLE (jamais la valeur) ; `check_env.py` signale ces valeurs comme bloquantes. Même
  lecture stricte pour les backoffs du fallback (`MODEL_FALLBACK_*_SEC`).
- **`seal_specs` : la borne s'applique avant de lire** — le scellement des specs E2E lisait TOUT
  le fichier avant de vérifier la limite de 512 Kio : un spec de plusieurs Gio aurait saturé la
  mémoire. La taille est vérifiée par `fstat` sur le descripteur ouvert AVANT lecture (et
  revérifiée après) — un fichier creux de 1 Gio est refusé sans en lire les octets.

Tests : `tests/test_lot76_constats_exploitation.py` (31) + 2 lignes I1/I2 de la matrice
adversariale (`test_lot44_securite_adversariale.py`). Adaptations de harnais tracées :
`test_lot50_profil_securite.py` simule un proxy sain pour 2 tests de profil qui n'en installent
pas (la sonde est devenue réelle — comportement réel testé dans `test_lot76`/`test_lot15`) ;
`test_env_drift.py` reconnaît le lecteur strict `_env_float` (motif de consommation, comme
`env_flags` au lot 50).

### Cinq tests prioritaires (lot 77)

Cinq chaînes exercées POUR DE VRAI, de bout en bout (`tests/test_lot77_tests_prioritaires.py`,
9 tests) : vrais dépôts git, commit-tree/update-ref et push réel sur un remote nu, VRAI client
`GitLabClient` (le serveur GitLab n'est simulé qu'au niveau de la session HTTP — pagination,
confirmation de labels et recherche de MR passent par le vrai code), vrai gitleaks quand le
binaire est présent. Aucun code de production changé : ces tests verrouillent des comportements
existants que l'opérateur a jugés prioritaires à prouver.

- **Publication réelle, fichier modifié entre les tests et le commit** — un témoin publie
  intégralement (push compris), puis les deux fenêtres sont attaquées : un fichier écrit PENDANT
  les tests (la barrière de publication compare à la photo d'avant tests, lot 71 → refus) et un
  fichier touché ENTRE la barrière et le commit (le re-stage + `write-tree` de `commit_and_push`
  détecte l'écart → `PublicationMismatch`). Dans les deux cas : aucun commit, branche absente du
  remote, pas de `status::to_test`, pas de création de MR.
- **gitleaks lancé pour de vrai** — un jeton dans un fichier déclaré « binary » par
  `.gitattributes` (le patch git n'en montre que « Binary files … differ ») et un jeton dans un
  commit créé pendant le run (invisible de `--staged`) : le passage historique, avec la commande
  exacte du pipeline, est prouvé aveugle sur ce dépôt, et le second passage lot 71 (octets bruts
  extraits + `gitleaks dir`) détecte les deux puis bloque. Borne honnête : gitleaks lui-même
  ignore les fichiers contenant un octet nul, même en mode `dir` — le scan lot 71 ne prétend pas
  les couvrir.
- **Filtre clean hostile planté avant `snapshot_tree`** — l'IA de « correction » pose
  `filter.<nom>.clean` dans `.git/config` entre deux photos : le garde refuse le staging AVANT
  tout `git add` — le script du filtre n'est jamais exécuté, la photo reste `None`, la boucle de
  correction retente quand même, et le commit échoue fermé : rien n'est publié.
- **Interruption puis reprise** — le push est coupé en plein vol : le commit existe en local, le
  remote est vierge, l'issue reste `in_progress`, le fichier d'état porte la trace. La reprise
  archive le run interrompu (réconciliation « branche absente »), reçoit le résumé du travail
  déjà présent, pousse POUR DE VRAI le commit DÉJÀ PRÉSENT (SHA identique, aucun re-commit) et
  ouvre la MR. Reprise après `status::to_test` : la MR existante est réutilisée (un seul POST au
  total), aucun doublon ni nouveau commit.
- **Recherche de MR : page 2, fork, fermée** — page 1 saturée de MR vers une autre cible, plus
  une MR de fork et une MR fermée portant les mêmes noms de branches, la bonne MR en page 2 : le
  client lit toutes les pages, ignore le fork et la fermée, réutilise la bonne sans recréer ; sans
  MR ouverte, la fermée et le fork n'empêchent pas la création.

### Après status::error : le cycle complet (lot 78)

Cinq chaînes réelles (`tests/test_lot78_apres_status_error.py`, 5 tests — même méthode que le
lot 77 : vrais dépôts git, push réel sur un remote nu, VRAI client `GitLabClient` sur un serveur
simulé au niveau de la session HTTP) verrouillent ce que le pipeline fait — et ne fait pas —
quand une tâche finit en `status::error`. Aucun code de production changé.

- **Jamais de relance automatique** — une issue `status::error` n'est ni sélectionnée, ni notée,
  ni passée à l'IA par un run normal (témoin : l'issue `status::todo` du même run est traitée et
  publiée intégralement) ; son label ne bouge pas, aucune note, aucune notification d'échec.
- **Orpheline périmée → `status::error`** — un run tué pendant la publication laisse l'issue
  `in_progress` et un commit non poussé : le run suivant passe l'orpheline (au-delà de
  `LOCK_STALE_MINUTES`) en `status::error` avec la note « Run précédent interrompu … remets
  `status::todo` », n'efface PAS le commit perdu, archive l'état interrompu (push en suspens,
  réconciliation « branche absente ») et ne relance rien ; le run d'après ne touche plus à
  l'issue (ni note ni notification en double). Nuance testée : une coupure PENDANT l'appel IA ne
  produit PAS d'orpheline — le pipeline remet lui-même la tâche en `status::todo` (reprise au
  prochain run).
- **Orpheline récente protégée** — une issue `in_progress` modifiée depuis moins de
  `LOCK_STALE_MINUTES` n'est pas classée orpheline : elle reste `in_progress`, sans note ni
  erreur (un humain vient peut-être de la labelliser, ou un run vivant la porte). L'archivage de
  l'état du run tué, lui, a bien lieu — deux mécanismes distincts.
- **Relance humaine et budget de reprises** — l'opérateur remet la tâche en `status::todo` ;
  une reprise `--issue N --resume` dont le budget `TASK_RESUME_MAX_ATTEMPTS` est épuisé (toutes
  les tentatives antérieures comptées, l'échec compris) est REFUSÉE avant tout effet :
  `status::error` + note d'arbitrage, IA jamais lancée, commit intact. Budget relevé, la reprise
  repart pour de vrai : le commit DÉJÀ PRÉSENT est poussé tel quel (aucun re-commit), MR ouverte,
  `status::to_test`.
- **`--issue N` sur une issue en erreur** — refus immédiat (`target_not_found`) et précis : le
  diagnostic cite le statut réel (« n'est pas status::todo (statut actuel : status::error) ») ;
  aucun appel IA, aucune note, aucun label changé, aucun dépôt touché.

### Les sept constats du visualiseur (lot 80)

Sept constats opérateur sur le viewer web, fermés :

- **Coût : plus de disparition des statistiques** — le résumé interne qui accélère les
  statistiques (index des métadonnées) ne transportait PAS le champ `cost` : SANS filtre de
  recherche, `/api/stats` répondait « non mesuré » alors qu'une recherche (`q`) — qui passe par
  le fichier entier — faisait apparaître le coût. Le résumé transporte désormais `cost` et
  `cost_estimated` (même convention que `ai`/`sec` : absent si non mesuré) — les deux chemins
  donnent la MÊME réponse, testé par égalité.
- **MR échouée : plus comptée comme créée** — le filtre `stage=mr_created` retournait aussi les
  lignes `mr_failed` (l'étape était ajoutée pour les deux statuts). Une création de MR échouée
  n'est plus comptée comme ayant atteint `mr_created` ; elle reste vue par `result=mr_failed`
  et par `stage=push_attempted` (le push, lui, a réussi). Les statistiques n'ont jamais compté
  l'échec comme une MR — le filtre, lui, mentait.
- **Tentatives : plus de liste « vide pour de bon »** — ouvrir une deuxième issue ANNULAIT le
  chargement des tentatives de la première, et l'annulation était gravée dans le cache comme un
  résultat VIDE : la liste ne se rechargeait plus jamais. Désormais, une annulation ou une
  erreur ne grave rien : le prochain rendu relance le chargement ; un échec réel est dit
  (« momentanément indisponibles … ») et retente après une fenêtre d'attente (pas de
  martèlement).
- **Tentatives complètes, mémoire bornée** — seule la première page de 50 était chargée (sans
  le dire). Toutes les pages se suivent désormais (offset + snapshot, comme la vue Historique),
  avec une borne explicite de 2 000 tentatives ANNONCÉE à l'écran ; la mémoire du navigateur
  est bornée deux fois : 50 issues maximum en cache (LRU) et vidange complète dès que
  l'historique change.
- **Dates réellement contrôlées** — le moteur JS ROULE les jours hors bornes au lieu
  d'échouer : `from=2026-02-30` était accepté et sa borne glissait au 2 MARS (résultats
  trompeurs d'un mois). Chaque champ de période est désormais vérifié dans ses bornes réelles
  (mois, jour du mois réel, heures, minutes, secondes, décalage horaire) AVANT tout
  `Date.parse` : une date impossible est refusée 400 (années bissextiles respectées :
  2024-02-29 passe, 2026-02-29 non). Et côté affichage, une date illisible s'affiche « — »
  (comme le bandeau complet), jamais « Invalid Date ».
- **Test de cache : le flocon expliqué et refermé** — deux tests à la suite écrivaient un
  fichier de MÊME taille ; quand la résolution de mtime ne montrait pas la réécriture, la
  signature du fichier semblait inchangée et l'ancien résumé restait servi. Le test
  (`test_viewer_cache.cjs`) utilise désormais des données SÉPARÉES et remplace le fichier
  ATOMIQUEMENT (temporaire dans le même dossier puis renommage), comme le fait déjà le vrai
  producteur Python (`history.py` : append, ou compactage `temp` + `os.replace`) — un nouvel
  inode est détecté même si taille et mtime ne disent rien.
- **Ce que le banc d'essai prouve (défaut documenté, pas corrigé par magie)** — les tests du
  viewer exécutent le VRAI code client (source servi par le VRAI serveur Node) mais dans un
  DOM SIMULÉ : ils ne prouvent PAS le comportement dans un vrai navigateur (rendu, événements,
  timers réels). La limite est documentée honnêtement dans « Garanties et limites » du viewer :
  ne pas présenter le banc d'essai comme une preuve navigateur.

Tests : `tests/test_viewer_lot80.cjs` (9) ; le test floconneux du lot 45 est réécrit dans
`test_viewer_cache.cjs` (données séparées + remplacement atomique) ; la suite Node entière
(185 tests depuis le lot 81) reste verte.

### Fumée fermée, config d'agent protégée, outils npm honnêtes (lot 81)

Sept constats opérateur sur le test de fumée, la barrière de publication, les outils npm
et la documentation, fermés :

- **Le smoke test ne dit plus « tout passe » sans vérifier** — un résultat « non
  vérifiable » de la sonde de permissions (`opencode debug config` en échec) était affiché
  « ℹ️ non vérifiable » sans échec : avec un faux opencode qui répond à `--version` et échoue
  partout ailleurs, le test de fumée concluaisait « tous les tests passent ». « Non
  vérifiable » est désormais un ÉCHEC affiché (❌) qui fait sortir en 1 — échec fermé : une
  permission non vérifiée ne vaut pas permission vérifiée. L'échappement opérateur explicite
  reste (`--mode warn` signale sans bloquer ; `PERMISSIONS_PROBE=warn/off` au build).
- **La config d'agent du dépôt n'est plus publiable** — `agent_rules.md` interdit à l'IA de
  toucher à `AGENTS.md`, `opencode.json`, `.opencode/`, `.claude/` et `.mcp.json`, mais la
  barrière de publication les classait « code ordinaire » : la modification était PUBLIÉE et
  des instructions malveillantes pouvaient entrer dans le dépôt cible. Nouvelle catégorie
  `config_agent`, bloquée à tout statut (ajout, modification, suppression, type) et **non
  négociable** — ni mode `allow`, ni glob `PUBLISH_TEST_CHANGE_ALLOWED_PATHS`, ni dossier de
  test ne la neutralisent ; un `test_lot81` verrouille l'ÉGALITÉ du périmètre entre la règle
  et la barrière (`AGENTS.md` est protégé à toute profondeur : opencode lit les instructions
  hiérarchiques).
- **compare-lock.js compare le lockfile EN ENTIER** — il n'examinait que version/resolved/
  integrity de chaque paquet : `lockfileVersion`, les dépendances indirectes (déclenchées par
  chaque paquet), les contraintes `os`/`cpu`, le statut `optional`/`dev`/`peer` et `engines`
  passaient avec la sortie 0 ; à l'inverse, un simple RÉORDONNANCEMENT des dépendances
  (sérialisation en ordre d'écriture) déclenchait une fausse alerte. La comparaison est
  désormais profonde et canonique : clés triées (l'ordre ne porte aucun sens), tableaux
  gardés dans l'ordre, tout le niveau racine (lockfileVersion compris) et chaque entrée de
  `packages` en entier.
- **sync-args.js refuse un ARG dupliqué** — l'outil ne lisait que la PREMIÈRE déclaration de
  chaque ARG géré : un `ARG ECC_VERSION=0.0.0` inséré juste après la vraie déclaration
  passait la vérification CI (le build, lui, retient la DERNIÈRE). Un ARG géré déclaré plus
  d'une fois est refusé dans les deux modes (sortie 1, rien n'est écrit) — c'est une
  falsification, pas un état à réparer. `check_docker_coherence.py` signale de son côté tout
  ARG du Dockerfile déclaré plusieurs fois avec une valeur (les re-déclarations sans valeur,
  licites en multi-stage, restent acceptées).
- **La matrice adversariale ne promet plus plus qu'elle ne vérifie** — les lignes A3, A4,
  A8, B2, F5 décrivent désormais ce que le test VERROUILLE réellement (échantillon de
  commandes/champs/primitives, niveau config et non comportement du modèle) ; B8 dit la
  vérité du code : le rapport formaté recopie la DESCRIPTION de la règle gitleaks (texte
  fixe du ruleset), jamais `Secret`/`Match`. Une section « Limites connues de la matrice »
  énonce les limites (échantillons, DOM simulé, sonde échec fermé).
- **Les secrets nommés sont exclus de Git et des contextes Docker** — `.gitignore` laissait
  passer `.env.production` (seuls `.env`, `.env.logs`, `.env.agent` étaient couverts —
  désormais `.env.*` avec les trois exemples factices ré-inclus), `id_ed25519`, `server.key`
  (et les clés SSH nommées voisines) ; les DEUX `.dockerignore` (prod et test) laissaient
  passer `.npmrc` (jetons de registre), `id_ed25519`, `*.p12` et `*.jks` — ajoutés, sans
  toucher au Dockerfile (qui ne copie jamais ces fichiers).
- **Docs remises à jour** — AGENTS.md cite opencode 1.18.34 (la version réellement épinglée
  dans le Dockerfile) ; `tests/README.md` dit la vérité sur le périmètre mypy (smoke_test.py
  est couvert depuis le lot 13) et sur la matrice (le compte « 39 menaces » gelé depuis le
  lot 44 est remplacé par la description de la bijectivité).

Tests : `tests/test_lot81_fumee_barriere_outils.py` (19 : sonde échec fermé avec un faux
opencode, mode warn, périmètre règle↔barrière, tout statut bloqué en `allow`, primauté sur
les dossiers de test, publication refusée sur dépôt git réel avec code + AGENTS.md réécrit +
plugin ajouté + `.mcp.json` supprimé, gitignore/dockerignore) ; `tests/test_lock_lot81.cjs`
(10 : compare-lock identique/réordonnancement/lockfileVersion/dépendance indirecte/os+cpu+
optional/paquet retiré, sync-args sans doublon/doublon refusé en check et en écriture sans
réécriture/dérive réelle) ; suite adversariale : test_la_config_dagent_du_depot_ne_peut_pas
_etre_publiee + matrice ligne J1 (bijectivité conservée).

### Réseau sortant filtré

Après une injection de prompt, le réseau est le principal chemin d'exfiltration. `docker-compose.egress.yml`
place le pipeline sur un réseau Docker **interne** (aucune route vers Internet) : il ne sort que par le proxy
Squid `egress-proxy`, qui n'autorise que les domaines de `docker/egress-proxy/allowlist.txt`.

**Périmètre par client (lot 73)** : avant, l'allowlist unique donnait à l'agent IA (code non fiable) le
même périmètre que le pipeline — GitLab et Telegram lui restaient joignables : un canal de fuite possible
(publication de contenu sur un compte tiers, envoi par un bot). Désormais le proxy identifie le client par
son IP FIXE (sous-réseau compose `10.213.0.0/24` : proxy `.10`, pipeline `.20`, agent `.30`) : le pipeline
 GARDE l'allowlist complète (`allowlist.txt`), l'agent n'a que `allowlist-agent.txt` — registres npm/Maven
et fournisseurs IA, SANS GitLab NI Telegram. Vérification réelle dans Docker (sondes exécutées depuis le
conteneur agent) : `scripts/verif_egress_agent.sh` — attendu : GitLab et Telegram refusés, registres
acceptés, aucune route directe. En cas de collision du sous-réseau, ajustez l'ipam ET les ACL `src` de
`squid.conf` ensemble.

```bash
make build RUNTIME=v1
make egress-up        # construit et démarre seulement le proxy Squid
make check-egress     # --check-config dans le réseau filtré (sondes du proxy)
make run-egress       # un run du pipeline dans le réseau filtré
```

- Variables lues par compose : `REPOS_DIR` (défaut `./data`), `OPENCODE_AUTH_DIR`, `OPENCODE_CONFIG_HOME`.
  Le conteneur est aussi durci : `read_only`, `cap_drop: ALL`, tmpfs, limites mémoire.
- **Liste blanche** : GitLab, Telegram, npm, Maven, `models.dev` et les fournisseurs IA courants. Gardez
  seulement votre fournisseur, ajoutez votre GitLab s'il est auto-hébergé, puis
  `docker compose -f docker-compose.egress.yml restart egress-proxy`.
- git, npm, opencode et Python suivent `HTTPS_PROXY`. Maven l'ignore : le pipeline lui passe un
  `-gs` généré avec le proxy. Si l'agent retire `HTTPS_PROXY`, il n'a plus de réseau du tout.
- `--check-config` vérifie l'hôte **et le port** de `GITLAB_URL` (sonde par défaut lorsque
  `EGRESS_PROBE_ALLOWED` est vide), ajoute la sonde `EGRESS_PROBE_ALLOWED` si renseignée, que `EGRESS_PROBE_DENIED` est refusé
  et qu'aucune connexion directe ne sort. Dans compose, `EGRESS_PROXY_REQUIRED=true` : ces checks
  deviennent critiques et le pipeline refuse de démarrer sans proxy.
- cron : `cd /opt/opencode_pipeline && docker compose -f docker-compose.egress.yml run --rm pipeline`
  (watchdog : `... run --rm pipeline python3 watchdog.py --quiet`).

### Passerelle IA OmniRoute

L'overlay `docker-compose.omniroute.yml` ajoute OmniRoute et Redis au réseau filtré. L'agent l'appelle
sur `http://omniroute:20128/v1` ; OmniRoute (.50) sort uniquement via Squid avec
`docker/egress-proxy/allowlist-omniroute.txt`. Redis est placé sur un réseau interne privé partagé
uniquement avec OmniRoute. Le dashboard est publié sur `127.0.0.1:20128` (port hôte configurable
avec `OMNIROUTE_DASHBOARD_HOST_PORT`). `make run-agent RUNTIME=v1 OMNIROUTE=1` et `make check-agent RUNTIME=v1 OMNIROUTE=1` chargent cet overlay
à la demande ; sans `OMNIROUTE=1`, l’agent reste indépendant. `make omniroute-up` démarre seulement la passerelle.

Préparer `.env.omniroute` depuis `.env.omniroute.example` (secrets serveur) et renseigner
`OMNIROUTE_API_KEY` dans `.env.agent` après création d'une clé dans le dashboard. La configuration
OpenCode est montée en lecture seule depuis `OPENCODE_CONFIG_HOME` (défaut `~/.opencode-config`).
Le guide d'installation, de génération du provider OpenCode et de vérification Squid est dans
[`OMNIROUTE.md`](OMNIROUTE.md). Les domaines de l'allowlist OmniRoute sont une base à compléter
après observation des refus `TCP_DENIED` ; ne pas réutiliser l'allowlist complète du pipeline.

### Conteneur IA séparé

> **Lot 1 — état hors du volume de l'agent.** Le service `agent` monte `/data` (les repos) en écriture.
> Le verrou, le heartbeat, l'historique et la liste des issues rejetées sont donc rangés dans `/state`
> (`STATE_DIR`), monté **uniquement** dans le service `pipeline`. Avant le premier `make run-agent RUNTIME=v1` :
> `mkdir -p state && sudo chown 1000:1000 state` (ou `STATE_HOST_DIR=/chemin/hors/des/repos`).
> L'historique existant peut être déplacé : `mv data/.pipeline-history.jsonl state/`. Le visualiseur de
> logs doit alors recevoir `HISTORY_FILE=/state/.pipeline-history.jsonl`. Les logs restent dans
> `/data/.pipeline-logs` (l'E2E de tâche y écrit depuis l'agent) ; `--check-config` signale un
> `STATE_DIR` resté dans `DATA_DIR`.

Avec le lot 14, l'agent ne reçoit plus `GITLAB_TOKEN` dans son environnement. Mais il tourne dans
le même conteneur que le pipeline, qui détient ce token. `docker-compose.agent.yml` sépare les deux :

- service `agent` (`python3 -m opencode_pipeline.agent_server`, même image) : exécute opencode,
  npm et mvn. Il ne reçoit **pas** `.env`, seulement `.env.agent` (clés du fournisseur IA) et refuse
  de démarrer s'il y trouve `GITLAB_TOKEN`, `TELEGRAM_BOT_TOKEN` ou `LOG_VIEWER_PASSWORD` ;
- service `pipeline` : GitLab, git, Telegram. Avec `AGENT_RUNNER_URL`, il délègue opencode et les
  tests du repo au service `agent` (HTTP sur le réseau interne, jeton `AGENT_RUNNER_TOKEN`) ;
- côté `agent` : commandes limitées à opencode/npm/npx/mvn/node (ni shell, ni git), dossier de
  travail obligatoirement sous `/data`, variables `GIT_*`, `LD_*`, `PATH`, `NODE_OPTIONS`... refusées.

```bash
echo "AGENT_RUNNER_TOKEN=$(openssl rand -hex 32)" >> .env
cp .env.agent.example .env.agent   # clés IA seulement, PAS le token GitLab
make agent-up RUNTIME=v1                      # construit l'image et démarre le service agent
make check-agent RUNTIME=v1                   # --check-config : service joignable et sans secret
make run-agent RUNTIME=v1
```

**Hooks et config git.** L'agent peut écrire dans `.git/` : un hook, un filtre `filter.*.clean`
ou un `url.*.insteadOf` serait ensuite exécuté par git lancé par le pipeline, avec le token.
- les hooks sont neutralisés pour toutes les commandes git (`core.hooksPath=/dev/null`, prioritaire
  sur `.git/config`). `PIPELINE_GIT_HOOKS=true` les réactive (déconseillé) ;
- les clés à risque du `.git/config` (`include*`, `filter.*`, `credential.*`, `url.*`, `http.*`,
  `remote.*.pushurl`, `diff.*.textconv`, `merge.*.driver`, `core.sshCommand`...) bloquent le run
  avant le pull et avant `git add`. Clés voulues : `PIPELINE_GIT_ALLOWED_KEYS=clé1,clé2` ;
- `--check-config` contrôle le `.git/config` de chaque repo.

### Lockfile npm et Renovate

Le `docker/npm-tools/package-lock.json` du lot 14 avait été calculé hors npm. Le job CI `npm-lock`
(bloquant) le recalcule avec le vrai npm (`npm install --package-lock-only`), le compare
(`compare-lock.js` : paquets, versions, `resolved`, `integrity`), lance `npm ci` et
`npm audit signatures`, puis vérifie que les `ARG *_VERSION` / `*_SHA512` du Dockerfile
correspondent (`sync-args.js --check`). En cas d'écart, le lockfile de npm est fourni en artefact.
En local : `make npm-lock-check`.

Après une montée de version manuelle :
```bash
cd docker/npm-tools && npm install --package-lock-only --ignore-scripts && cd ../..
node docker/npm-tools/sync-args.js docker/npm-tools/package-lock.json Dockerfile
```

Pour automatiser cette montée de version : `scripts/upgrade-opencode.sh` choisit la dernière version
stable publiée depuis au moins 7 jours (même garde-fou que Renovate), met à jour
`docker/npm-tools/package.json`, le lockfile et les `ARG` du Dockerfile, puis enchaîne
`make npm-lock-check` et `make build RUNTIME=v1`. `--same-minor` reste sur la version mineure courante,
`--version X.Y.Z` cible une version précise, `--dry-run` ne modifie rien ;
`--auth-dir-only --dedicated-auth-dir` se contente de sauvegarder les identifiants opencode et de
réserver un dossier dédié (la base SQLite n'est alors plus partagée avec l'opencode de la machine,
dont une autre version casse le schéma). Sauvegardes dans `~/.opencode-pipeline-backups` (hors dépôt :
elles contiennent des secrets) ; le script ne touche pas aux conteneurs en cours — recréer le service
`agent` après la montée de version.

**Renovate** (`renovate.json`) : outils npm groupés dans une seule MR avec les ARG réalignés
(`postUpgradeTasks`), versions publiées depuis 7 jours minimum, image de base Node
maintenue sur la branche 24 (`allowedVersions` `^24.` — bascule node24), gitleaks suivi
(son sha256 reste à mettre à jour à la main). Job CI `renovate` : pipeline programmé
(CI/CD → Schedules) et variable masquée `RENOVATE_TOKEN` (scopes `api`, `write_repository`).

### Autres points

- Le token GitLab ne transite **jamais** en clair dans les logs (masqué dans
  `git_ops.py` avant tout `logger.debug`/`warning`)
- Versions épinglées dans le `Dockerfile` (image de base, `opencode-ai`) —
  voir `scripts/pin-apk-versions.sh` pour figer aussi les paquets `apk`
- `.dockerignore` empêche `.env` et les secrets de finir dans une image, même
  si le `Dockerfile` changeait un jour pour un `COPY . .` (lot 81 : `.npmrc`,
  clés SSH nommées et keystores `*.p12`/`*.jks` exclus des DEUX contextes, prod et test)
- Pas d'interpolation shell : les commandes git passent par des listes
  d'arguments `subprocess`, éliminant le risque d'injection via un nom de
  repo/branche malicieux issu d'une issue GitLab

### Reliquats de l'audit (lot 82)

Quatre constats de l'audit externe (état « jusqu'au lot 69 ») restés ouverts ou
partiels après les lots 70-81 — tous de gravité moyenne ou faible — fermés ici :

- **Le prompt passe EN DERNIER, après `--` (IA-07)** — le prompt était un argument
  positionnel nu, AVANT `--model` : un texte commençant par « - » pouvait être
  interprété comme une option par le parseur d'opencode. Les trois sites qui
  construisent la commande (tâche/fallback `_build_cmd`, sonde de disponibilité,
  nommage de branche) posent désormais les options D'ABORD et le prompt EN
  DERNIER, après le séparateur : `opencode run --model <modèle> ... -- <prompt>`.
  Aucun contenu, même hostile, ne peut plus être parsé comme option ; le plafond
  argv de sanitize_prompt (100 000 octets, lot 76) reste en place.
- **Verdict ECC : échec fermé sur contradiction (IA-08)** — le parseur acceptait le
  DERNIER verdict (« le dernier gagne ») : un `VERDICT: FAIL` explicite suivi d'un
  `VERDICT: PASS` dans la même sortie était accepté comme succès — la revue
  bloquante ne bloquait pas. Désormais, un SEUL `VERDICT: FAIL` valide (début de
  ligne, hors consigne recopiée) rend le verdict FAIL, quel que soit l'ordre ;
  PASS n'est retenu que si aucun FAIL n'apparaît. L'ancien comportement était
  figé par un test (`test_last_one_wins`) : il devient
  `test_contradiction_est_echec_ferme` (sens inversé, tracé lot 82).
- **MODEL_FIX hérite de la valeur EFFECTIVE de MODEL_DEV (CFG-05)** — la doc
  promettait « Par défaut MODEL_FIX = MODEL_DEV » mais le code posait un littéral
  identique au seul DÉFAUT : changer MODEL_DEV ne changeait pas MODEL_FIX.
  Héritage implémenté (`MODEL_FIX` absent ou vide → valeur de `MODEL_DEV`) ;
  l'exemple `.env.example` reste explicite, la garde de cohérence du lot 63
  verrouille la nouvelle forme exacte du code.
- **Docstrings exactes sur le changement de modèle (IA-04)** — « Changement de
  modèle : AUCUN, nulle part » (budgets.py), « Jamais de changement de modèle
  automatique » (config.py), « Aucun changement automatique de modèle, jamais »
  (pipeline.py) contredisaient le fallback optionnel du lot 69, et le message
  Telegram « Aucun changement de modèle n'est effectué automatiquement » induisait
  l'opérateur. Toutes les formulations disent désormais la nuance exacte : seule la
  chaîne de fallback OPTIONNELLE (MODEL_FALLBACK_ENABLED, false par défaut) peut
  changer de modèle. Un garde de lecture des sources verrouille l'absence des
  phrases absolues et la mention explicite du fallback.
- **Viewer : Content-Security-Policy avec nonce unique (VIE-08)** — la page servie
  ne portait aucune CSP. Désormais : `default-src 'none'`,
  `script-src 'nonce-<aléatoire par page>'`, `connect-src 'self'`,
  `base-uri 'none'`, `frame-ancestors 'none'`, `form-action 'none'` ; la balise
  script du client porte le nonce de la page (généré à CHAQUE requête,
  `Cache-Control: no-store` déjà posé). Limite assumée et documentée :
  `style-src 'unsafe-inline'` (bloc `<style>` et attributs de style générés par le
  client, ex. barres d'étapes). L'exemple Nginx dit explicitement de NE PAS ajouter
  une CSP côté proxy : deux CSP s'appliquent en intersection et celle du proxy,
  sans le nonce, casserait le script inline.
- **Viewer : tri des événements sans NaN (VIE-07)** — le tri
  `Date.parse(a.at) - Date.parse(b.at)` produisait NaN sur un horodatage
  illisible : l'ordre n'était plus garanti (un événement illisible pouvait rester
  AVANT un événement daté, contrairement à l'intention « sans horodatage → en fin
  de liste »). La clé de tri est désormais TOUJOURS un nombre fini ou Infinity
  (illisible = absent → fin de liste, ordre d'émission conservé par sort stable)
  et le comparateur ne peut plus produire NaN (égalité → 0 explicite). L'affichage
  « — » (lot 80) reste inchangé.

Tests : `tests/test_lot82_reliqats_audit.py` (17) + `tests/test_viewer_lot82.cjs`
(5) ; suite complète : pytest 2405 passés (+ 1 skip assumé : gitleaks réel, binaire
absent hors image de test), Node 191/191. Adaptation assumée de quatre tests
qui figeaient les anciens comportements (ordre de la commande lot 69, « dernier
gagne », forme du défaut MODEL_FIX dans la garde lot 63, message Telegram lot 43)
et de quatre regex d'extraction du client (nonce sur la balise script).

### Résidus de l'audit : cohérence Docker, lint/typage, arrêt du viewer (lot 83)

Les trois derniers constats de l'audit externe restés ouverts ou partiels après
les lots 70-82 (tous de gravité faible) sont fermés ici. Le rapport de
vérification (58 constats, état lot 81) les listait ainsi : CFG-06 partiel,
CHN-04 partiel, VIE-09 ouvert.

- **check_docker_coherence.py ne laisse plus rien passer en silence (CFG-06)** —
  quatre angles morts fermés. (1) `requirements-audit.txt/.lock` — l'outil
  pip-audit du job CI — est désormais sous le même contrôle pins ↔ lock ↔
  `--hash` que les dépendances runtime. (2) Le `Dockerfile.test` est couvert :
  son `FROM` doit rester « `${BASE_IMAGE}` » (l'image du pipeline construite
  juste avant, déclarée en ARG — sinon les tests ne testeraient pas la VRAIE
  image) et le doublon d'ARG valué y est détecté (le contrôle lot 81 ne voyait
  que le Dockerfile principal). (3) Un ARG déclaré en casse non canonique
  (« arg mon_arg ») — invisible pour tous les contrôles d'épinglage — est
  signalé. (4) Toute référence `${VAR}`/`$VAR` doit être déclarée (ARG, ENV,
  affectation shell locale, variable de boucle `for`) : une variable absente
  est remplacée par une chaîne vide au build et ne se voyait qu'en aval. Les
  instructions `FROM`/`ARG`/`COPY` sont reconnues quelle que soit leur casse
  (un « copy .env.production / » ne passe plus entre les mailles). Six
  familles de vérification désormais ; zéro faux positif sur le dépôt réel
  (les continuations multi-lignes d'ENV, les variables locales de RUN et les
  boucles `for` sont comprises).
- **Lint et typage durcis (CHN-04)** — ruff gagne quatre familles (`B` bugbear,
  `UP` pyupgrade, `I` imports, `W` pycodestyle) : 212 corrections dont
  vingt manuelles — et le bugbear a attrapé du vrai : SIX fermetures de
  `pipeline.py` captaient des variables de boucle (late-binding : correct
  aujourd'hui car appel synchrone dans l'itération, faux dès que la fermeture
  survit à l'itération) ; les valeurs sont désormais figées dans les défauts
  d'argument (`_on_dev_attempt` lie `task_budget`/`row`/`repo_name`,
  `_run_tests_capturant` lie la liste des empreintes, plus les chaînages
  `raise ... from` de gitlab_client et les `zip(strict=True)`). mypy gagne
  cinq drapeaux (`disallow_untyped_defs`, `strict_equality`,
  `no_implicit_reexport`, `disallow_untyped_decorators`,
  `disallow_subclassing_any`) et couvre désormais
  `scripts/check_docker_coherence.py`. Les restes vers `--strict` sont mesurés
  et écrits dans les configs (voir la section « Lint (Ruff) et typage (mypy) ») :
  `disallow_any_generics` (90 erreurs), `warn_unreachable` (7, dont 5 gardes
  sur l'annotation mensongère de `CmdResult.stdout` — l'annotation véridique
  fait éclater 92 erreurs en aval, chantier séparé), `tests/` hors typage
  (361 erreurs mesurées) mais couvert par ruff.
- **Le viewer s'arrête proprement (VIE-09, volet signal)** — SIGTERM/SIGINT
  étaient laissés au comportement par défaut : le processus mourait en pleine
  réponse (contenu tronqué, connexion coupée sans fin propre). Désormais :
  `server.close()` (plus aucune nouvelle connexion), fermeture immédiate des
  connexions inactives (`closeIdleConnections`), 5 s de grâce pour les
  requêtes en cours puis fermeture forcée (`closeAllConnections` via un timer
  non référencé), sortie TOUJOURS avec le code 0 et un message explicite.
  Prouvé par les tests sur le VRAI processus : arrêt en ~5 ms sans connexion,
  fermeture immédiate d'une connexion keep-alive inactive, garde-fou à ~5 s
  sur une connexion active (en-têtes jamais terminés).
- **Le monolithe du viewer est une décision écrite (VIE-09, volet structure)** —
  `log-viewer.js` reste un fichier unique ASSUMÉ : zéro dépendance npm (stdlib
  Node uniquement), déployable en un seul `COPY` (l'image et
  `docker-compose.logs.yml` n'installent rien au lancement). La contrepartie
  (1 800+ lignes) est structurée par sections internes et couverte par sa
  suite dédiée ; l'extraction en modules exigerait un packaging npm au
  déploiement qui contredirait ce choix. Documenté dans « Garanties et
  limites » du viewer et dans la carte AGENTS.md.

Tests : `tests/test_lot83_residus_audit.py` (13) + `tests/test_viewer_lot83.cjs`
(4, processus réel) ; suite complète : pytest 2418 passés (+ 1 skip assumé),
ruff vert (families B/UP/I/W incluses), mypy 0 erreur (54 fichiers, config
durcie), Node 194/194. Adaptations assumées : les six harnais VM du viewer
ajoutent `on(){}` à leur shim `process` (les handlers SIGINT/SIGTERM sont
enregistrés au chargement du script), l'arbre minimal du harnais lot 46
transporte aussi les fichiers requirements-audit, et vingt corrections bugbear
touchent des tests qui figeaient les anciennes formes (fermetures late-binding,
`assert False`, défauts d'argument appelant une fonction).

### Bloquants sécurité de l'opérateur : cinq points fermés (lot 84)

Cinq bloquants sécurité reproduits par l'opérateur sont fermés ici. Chacun
combinait une faille de fond et un filet qui la laissait passer ; les deux bouts
de chaque chaîne sont verrouillés, et chaque point est prouvé AVANT/APRÈS par le
script de reproduction dédié.

- **La configuration npm/yarn ne peut plus neutraliser les tests (n°1)** — une
  `.npmrc` modifiée par l'IA était classée « code ordinaire » : publiée, une
  ligne `script-shell=/bin/true` faisait réussir `npm test` sans rien lancer
  (cas reproduit). `classify_path` classe désormais `.npmrc`, `.yarnrc` et
  `.yarnrc.yml` à TOUTE profondeur (les workspaces en lisent un par dossier) en
  configuration de validation (`config_test`, bloquée — même discipline que
  pytest.ini/jest.config). Dans la foulée, `package_json_detail` couvre les
  scripts d'encadrement `pretest`/`posttest` — npm les lance AUTOMATIQUEMENT
  autour de `npm test` — : les ajouter, modifier ou retirer bloque la
  publication (et alimente le garde d'auto-correction), une simple dépendance
  reste silencieuse.
- **Le push livre le SHA vérifié, jamais le nom de branche (n°2)** —
  `git push remote branch` pousse ce que la branche locale pointe AU MOMENT du
  push : un processus resté actif qui l'avance dans la fenêtre entre validation
  et publication faisait publier un commit jamais testé (reproduit sur dépôt
  local). Le push envoie désormais explicitement
  `<sha>:refs/heads/<branche>` — le commit vérifié (créé, ou pointe lue dans la
  branche « aucun changement », dont l'arbre égale l'arbre vérifié). Si la
  branche locale a divergé entre-temps, les octets envoyés restent exactement
  ceux du SHA vérifié (rejet non fast-forward ou livraison du bon commit) ;
  l'écart est tracé en warning — pas un motif de refus : refuser jetterait le
  travail validé au lieu de publier le bon contenu.
- **Les secrets de l'historique sont scannés (n°3)** — le scan regardait le
  diff net et l'index : un secret ajouté puis supprimé dans un commit
  intermédiaire partait quand même sur le serveur, invisible des deux.
  `git push` transmet CHAQUE commit : l'extraction couvre désormais les blobs
  de CHAQUE commit de la plage `base..HEAD` (`git rev-list --objects` +
  `git cat-file --batch`, sous-dossier `historique/` de l'extraction, borne
  anti-dérive à 20 000 objets uniques, échec fermé si la plage est illisible).
- **Le nettoyage des survivants ne plafonne plus à 4 générations, et le cgroup
  est obligatoire pour l'agent (n°4)** — le balayage subreaper s'arrêtait à 4
  tours : 8 générations fork/setsid laissaient 4 survivants (reproduit). Il est
  itéré jusqu'à stabilisation (plafond large, scan arrêté dès qu'aucun échappé
  n'est trouvé). Et le confinement cgroup, resté facultatif, devient une
  PRÉCONDITION des commandes de l'agent : `require_cgroup=True` refuse de les
  lancer quand le filet est indisponible ou désactivé (`CgroupRequiredError`,
  échec fermé avant tout Popen ; un attachement impossible après lancement tue
  l'enfant immédiatement) — sauf `PIPELINE_CGROUP_REQUIRED=false`, opt-out
  explicite tracé. Les deux compose livrent la délégation attendue (`cgroup:
  host` + montage rw du sous-arbre délégué `CGROUP_DELEGUE`, cf. commentaires
  de docker-compose.agent.yml). Ce point ferme aussi le volet « exécution » du
  n°2 : plus de survivant, plus de branche avancée en douce.
- **La reprise classe le diff complet depuis le départ de la branche (n°5)** —
  la photo de référence était prise APRÈS réutilisation de la branche : une
  modification de `.gitlab-ci.yml` commitée avant une interruption n'était plus
  contrôlée alors qu'elle apparaît dans la MR (reproduit). La baseline de la
  politique de publication est désormais l'arbre du POINT DE DÉPART de la
  branche (`git merge-base` avec la branche cible, `_baselines_publication`) :
  le diff classé couvre tout ce que la MR montrera. La photo post-préparation
  reste calculée (normalisation de l'index) et sert de repli quand la
  merge-base est incalculable — repli TRACÉ en warning, jamais silencieux.

Tests : `tests/test_lot84_bloquants_securite.py` (31) — classification
npm/yarn, push sous processus parasite (dépôts réels + remote nu local),
extraction d'historique (secret supprimé du net, collisions de chemins, bornes,
échecs fermés), huit générations fork/setsid toutes tuées, refus cgroup fermé
avant tout Popen + opt-out tracé + service agent en 126, baseline merge-base et
repli tracé. Suite complète : pytest 2449 passés (+1 skip assumé), ruff vert,
mypy 0 erreur (54 fichiers), Node 194/194, sync-args, compare-lock, cohérence
Docker. Reproduction : `scripts/repro_lot84_bloquants_securite.py` (5/5 défauts
prouvés AVANT sur prev_lot83, 0/5 APRÈS). Adaptations assumées : les fakes de
`test_opencode_runner` acceptent les kwargs (l'exigence cgroup passe par un
argument nommé), `_push` prend le SHA en argument (garde unitaire du refspec),
et la fixture conftest fournit un filet cgroup fonctionnel hors image de test
(la vraie délégation reste utilisée quand elle existe).

## Préparation de la publication : version, guide d'exploitation et robustesse (lot 85)

L'audit externe réalisé sur l'état lot 84 concluait : « aucun défaut bloquant
dans le code » mais trois manques pour publier une version en bonne et due
forme — tous fermés par ce lot. En vérifiant, le Makefile de l'atelier de
travail s'est révélé indenté par espaces — `make` refusait chaque recette
(« missing separator ») : remis en tabulations, et un test parse désormais
TOUTES les cibles par `make -n` (les livrables zip/git étaient déjà tabulés :
le patch n'ajoute au Makefile livré que les recettes `version`/`version-check`).

**Source unique de version (PKG-01)** : `pyproject.toml` porte
`[project].version` (actuellement `1.1.0`) et rien d'autre de fonctionnel
— pas d'installation pip (le déploiement est l'image Docker), aucune section
`[tool.*]` (pytest.ini, ruff.toml et mypy.ini restent prioritaires et le test
lot 85 le garantit). `CHANGELOG.md` suit Keep a Changelog : entrées historiques
`[1.0.0]` puis `[1.0.0-rc.1]` conservées sous la version courante, résumé
condensé de l'historique 0.x.
Recettes
`make version` (affiche la version) et `make version-check` (cohérence
pyproject ↔ CHANGELOG, échoue sinon). Les tags historiques `v1.0.0-rc.1` puis
`v1.0.0` sont posés sur leurs commits de publication (promotion lot 99) ;
`GUIDE_EXPLOITATION.md` § « Publier une version »
décrit le geste. `LOTS.md` reste le journal lot par lot.

**Tout script cité existe (PKG-02)** : les repros opérateur cités par la
documentation mais restés hors dépôt sont commités —
`scripts/repro_lot81_fumee_outils.py`, `scripts/repro_lot82_reliqats_audit.py`,
`scripts/repro_lot82_viewer.cjs`, `scripts/repro_lot84_bloquants_securite.py`
— et une garde testée balise README.md, LOTS.md, AGENTS.md,
GUIDE_EXPLOITATION.md et SECURITE_ADVERSARIALE.md : chaque référence
`scripts/<fichier>` doit exister dans l'arbre, sinon le test échoue. La garde
croise aussi le guide avec `.env.example` (une variable documentée par le
guide doit exister dans le modèle, et réciproquement le gardien lot 37
`test_env_drift` balaye désormais les repros commités : `CGROUP_DELEGUE` est
documentée dans `.env.example` — interpolation des montages cgroup des deux
compose — et `REPRO_ROOT`/`REPO_LOT84` sont déclarés variables techniques avec
justification).

**Lancement impossible sans traceback (ROB-01)** : `git_ops.run` rattrapait
seulement `FileNotFoundError` (127). Une commande présente mais non exécutable
levait `PermissionError` et interrompait le pipeline d'un traceback (c'est la
cause des trois tests en échec de l'audit externe). Désormais le lancement
échoué ne lève jamais d'exception : introuvable → `CmdResult` 127, présent non
exécutable → 126 (convention Unix), dépassement → 124. Le docstring documente
les trois codes, et un test prouve le 126 sur un vrai binaire sans droit `x`.

**Guide d'exploitation court (DOC-01)** : `GUIDE_EXPLOITATION.md` — une page
de huit sections (rôle, prérequis, installation, variables obligatoires,
profil de production, exploitation courante, dépannage rapide, publication)
qui pointe vers `.env.example` au lieu de dupliquer ses 517 lignes. Le README
reste l'historique thématique complet, `LOTS.md` le journal des lots.

Tests : `tests/test_lot85_publication_1_0_0_rc1.py` (18) — version pyproject et
cohérence CHANGELOG, recettes make (exécution réelle + parse `make -n` de
toutes les cibles), tag annoté `v<version>` présent (sauté sur un arbre livré
sans `.git`), repros commités présents et exécutables, repro lot 84 confirmé
0/5 sur l'état courant, repro lot 85 confirmé 0/3, garde « tout script cité
existe », PermissionError → 126 (simulateur + vrai binaire non exécutable),
127 maintenu, guide exact (variables croisées avec `.env.example`), outillage
non dérangé. Suite complète : pytest 2466 passés (+2 skips assumés : gitleaks
hors image, tag absent d'un arbre sans `.git`), ruff vert, mypy 0 erreur
(54 fichiers), Node 194/194, node --check, sync-args, compare-lock, cohérence
Docker (six familles). Reproduction :
`scripts/repro_lot85_publication.py` (3/3 défauts prouvés AVANT sur
prev_lot84, 0/3 APRÈS).

## Anti-contournement du scan et de la barrière : trois points fermés (lot 86)

L'audit externe de l'état lot 85 relevait trois moyens de faire taire le scan
de secrets ou d'aveugler la barrière de publication — tous reproduits par
l'auditeur, tous fermés ici. La rc.1 livrée intègre ces correctifs : le tag
annoté `v1.0.0-rc.1` est reposé sur le commit de ce lot (le tag était local,
jamais poussé ; aucune version intermédiaire n'a été publiée).

**Substitution d'objets Git (SEC-01, élevé)** : l'agent a accès en écriture à
`.git/` — la seule protection était une consigne dans `agent_rules.md`. Git
permet de faire correspondre un objet à un autre pour toutes les lectures
(`refs/replace/*`, `git replace`) : les contrôles du pipeline (classification du
diff, empreintes `write-tree`, extraction du scan de secrets, `commit-tree`)
lisaient le contenu SUBSTITUÉ pendant que le push transmettait le VRAI. Ni la
comparaison d'empreintes ni la vérification par octets ne le détectaient, car
elles calculent des empreintes à travers git — qui montrait le faux des deux
côtés. Deux remparts : `GIT_NO_REPLACE_OBJECTS=1` est imposé à TOUTES les
commandes git du pipeline (`_git_child_env`) et aux passages gitleaks
(`secret_scan._env_scan`) — les lectures voient le vrai ; et
`substitution_git_detectee` refuse la publication dès qu'existe un mécanisme de
substitution ou d'aveuglement (`refs/replace/*` non vide, `.git/info/grafts`,
`.git/info/attributes`) ou qu'une vérification est impossible (échec fermé) —
branché dans `evaluate_publication`, signalé dans le rapport (`controles.
substitution_git`). Ces mécanismes n'ont aucun usage légitime ici : le pipeline
est le seul committer. En défense d'infrastructure (recommandé, hors du code) :
monter `.git/` en lecture seule dans le conteneur de l'agent — c'est le pipeline
qui commite. `agent_rules.md` interdit désormais explicitement ces mécanismes.

**Secret dans un fichier à extension ignorée (SEC-02, moyen)** : la config
gitleaks par défaut (`useDefault = true`) ignore certaines extensions (.png,
.bin, .jpg…) — un secret en clair dans `assets/logo.png` passait les DEUX passes
(le diff indexé et le scan dir sur l'extraction, qui recopiait les noms
d'origine). L'extraction écrit désormais chaque blob sous un NOM NEUTRE
(`b00001`, `b00002`… sans extension ni arborescence), unique par construction
(plus de suffixe de collision, plus de réécriture `_objets/`) ; la
correspondance nom neutre → chemin publié est conservée (`mapping`, paramètre
optionnel) et les constats du rapport sont traduits vers les VRAIS chemins — la
note d'issue reste exploitable (`assets/logo.png:1`), la allowlist d'extensions
ne peut plus faire taire un scan.

**Fichier publié non scanné (SEC-03, moyen)** : un blob > 8 Mo est sauté par
l'extraction avec une simple ligne de log ; un artefact de 9 Mo contenant un
octet nul était invisible du diff (git le classe binaire) ET du scan dir (sauté
pour taille) : le secret passait, contredisant le principe « le doute bloque ».
Désormais la publication est REFUSÉE tant qu'un fichier publié n'a pas pu être
scanné (> 8 Mo, gitlink, illisible) — le motif cite les chemins — SAUF exception
explicite de l'OPÉRATEUR : `STATE_DIR/.pipeline-scan-exceptions`, un chemin par
ligne (commentaires `#`), exactement tel que cité par la note ; le fichier vit
dans STATE_DIR, hors de portée de l'agent, et ne peut que désigner ce qui reste
non scanné (lignes invalides ignorées avec avertissement). Avec
`SECRET_SCAN_BLOCKING=false` (choix opérateur), la note signale sans bloquer.

Tests : `tests/test_lot86_anti_contournement.py` (20) — variable imposée
(git/non-git/hooks conservés), preuve du scénario d'audit (git naïf lit le FAUX,
le pipeline lit le VRAI, sur un vrai dépôt avec `refs/replace` posée),
détecteur (replace/grafts/attributes/échec fermé), barrière (publication
bloquée, contrôle du rapport), noms neutres et cartographie (publication et
historique, deux versions du même chemin), traduction des constats (unitaire +
note d'issue), blocages (> 8 Mo dans l'image ET dans l'historique, exception
opérateur, mode non bloquant, secret + non scanné cumulés), parseur
d'exceptions. Adaptations assumées : test_lot71 et test_lot84 figeaient les
noms d'origine de l'extraction (c'est la faille — 5 tests adaptés à la
cartographie), l'espion lot 84 accepte le paramètre `mapping`, le repro lot 84
lit le secret dans le contenu extrait (compatible ancien/nouvel nommage).
Suite complète : pytest 2486 passés (+2 skips assumés), ruff vert, mypy 0
erreur, node --check, Node 194/194, make version-check vert. Reproduction :
`scripts/repro_lot86_anti_contournement.py` (3 constats — 3/3 AVANT sur
prev_lot85, 0/3 APRÈS).

## Fichiers de release : LICENSE, VERSION et version-check étendu (lot 87)

La mise en publication demandait trois fichiers standard encore absents, tous
livrés ici. `LICENSE` (MIT — le texte canonique anglais fait foi) déclare sous
quelle condition le contenu du dépôt peut être réutilisé ; le titulaire de
copyright y est mentionné et s'ajuste en une ligne si l'exploitation le
requiert. `VERSION` est un fichier dérivé de la source unique
(`pyproject.toml`) : la version devient visible en tête d'archive sans lire le
TOML ; il est régénéré par `make version` et jamais édité à la main — un
changement de version modifie `pyproject.toml`, le CHANGELOG, régénère
`VERSION` et crée un nouveau tag, rien d'autre. Enfin `make version-check`
vérifie désormais pyproject ↔ CHANGELOG ↔ VERSION EN LECTURE SEULE : il ne
dépend plus de `make version` — un contrôle qui régénère le fichier qu'il
vérifie ne détecterait jamais de divergence — et refuse une VERSION périmée,
divergente ou absente au lieu de la corriger en silence (le message indique la
commande de régénération). Au passage, `version-check` rejoint `.PHONY` (la
cible existait depuis le lot 85 sans y figurer) et l'incident de Makefile
réindenté par espaces du lot 85 s'est reproduit à l'édition : la garde
`make -n` l'a de nouveau attrapé avant toute livraison. La garde anti-dérive
du lot 54 a de même déclenché à la première exécution : les fichiers lus par
la suite pytest entrent dans l'image de test — `Dockerfile.test` reçoit une
ligne COPY dédiée (`pyproject.toml CHANGELOG.md LICENSE VERSION ./`, même
patron que LOTS.md au lot 65 et README.md au lot 66), ce qui referme aussi
l'angle mort du lot 85 (pyproject/CHANGELOG lus par les tests mais jamais
copiés dans l'image). Tests : `tests/test_lot87_fichiers_release.py` (10 :
licence canonique, VERSION cohérent, régénération par make, détection de
divergence/d'absence et propriété de lecture seule sur mini-arbre, gardes de
fichiers non vides, repro vert). Reproduction :
`scripts/repro_lot87_fichiers_release.py` (3 constats — 3/3 AVANT sur
prev_lot86, 0/3 APRÈS ; les constats make s'exécutent sur des copies
temporaires, jamais sur l'arbre cible).

## Automatisation GitHub Actions : lancement des issues et CI (lot 88)

Migration du dépôt sur GitHub (`abderahmane/pipeline-opencode`, privé) : le
`.gitlab-ci.yml` historique n'y sert plus, et le lancement des issues GitLab
`status::todo` ne doit plus dépendre d'un serveur qui boucle sur
`python3 main.py`. GitHub Actions ne peut pas réagir aux événements GitLab
(forges distinctes) — mais le pipeline EST déjà le poller : sélection des
issues ouvertes labelisées `status::todo`, verrou d'exécution dans DATA_DIR,
traitement idempotent. Deux workflows le couvrent donc :

- `.github/workflows/pipeline.yml` — le lancement. Déclenché par un cron
  toutes les 30 minutes (UTC ; GitHub applique les schedules en « best
  effort », le verrou du pipeline rend un chevauchement sans risque) et par
  `workflow_dispatch` (onglet Actions) avec trois entrées : `issue` (cible
  UNE issue, validé strictement numérique avant usage), `resume` (reprise
  lot 32 : branche et MR réutilisées) et `dry_run` — coché PAR DÉFAUT, le
  premier lancement manuel ne fait rien de distant. Le job génère le `.env`
  depuis les secrets/variables du dépôt (umask 077, `chmod 600`, valeurs
  passées par `env:` du step — jamais interpolées dans le script, jamais
  uploadées en artifact), écrit l'auth opencode optionnelle
  (`OPENCODE_AUTH_JSON` → `auth.json` dans le dossier monté sur
  `/home/node/.local/share/opencode`), prépare le sous-arbre cgroup délégué
  exigé par le lot 84 (`sudo mkdir + chown 1000:1000
  /sys/fs/cgroup/opencode-agent`), construit l'image durcie, démarre le
  proxy egress, passe `--check-config` dans le réseau filtré, puis lance
  `python3 main.py` (ou `--issue N [--resume]`). Concurrence : file
  d'attente sans annulation — couper un run pourrait interrompre un push
  d'agent. Artifact final : logs (déjà redigés par `output_redaction`) et
  `.pipeline-history.jsonl`, jamais le `.env` ni l'auth.
- `.github/workflows/ci.yml` — miroir fidèle du `.gitlab-ci.yml` : job
  `test` (pytest, dépendances `--require-hashes`, LE MÊME digest pinné
  `python:3.12-slim@sha256:a6e34…` des deux côtés — vérifié par test) sur
  push/PR, job `smoke` (build de l'image réelle + `smoke_test.py` dans le
  conteneur durci). Le rôle et le déclencheur des deux workflows sont
  séparés À DESSEIN : la CI tourne à chaque commit, le pipeline uniquement
  sur cron/dispatch (il construit l'image complète et exécute l'agent IA).

Secrets à poser (dépôt > Settings > Secrets and variables > Actions) :
`GITLAB_TOKEN` (requis, scope `api`), `TELEGRAM_BOT_TOKEN` (optionnel),
`OPENCODE_AUTH_JSON` (optionnel : contenu de `auth.json` produit par
`opencode auth login`). Variables : `GITLAB_URL`, `GITLAB_NAMESPACE`,
`GITLAB_TASKS_PROJECT`, `GITLAB_REPOS`, `GIT_DEFAULT_BRANCH`,
`ALLOWED_AUTHORS` (fortement conseillé : quiconque peut créer une issue
`status::todo` déclenche l'IA), `SECURITY_PROFILE` (défaut `dev` ; `test`
exige `DRY_RUN=true`). Tests : `tests/test_lot88_github_actions.py` (12,
sans nouvelle dépendance — pas de PyYAML dans l'image de test : déclencheurs
exact, ABSENCE de push/PR sur le job IA, concurrency sans annulation,
permissions moindre privilège, secrets limités à la liste documentée et
aucun token en dur, umask/chmod du `.env`, DRY_RUN par défaut, validation de
l'input `issue`, artifacts sans `.env` ni `auth.json`, digest CI identique
au `.gitlab-ci.yml`, copie `.github/workflows/` dans `Dockerfile.test` —
même raisonnement anti-dérive lot 54). Reproduction :
`scripts/repro_lot88_github_actions.py` (3 constats — 3/3 AVANT sur
prev_lot88 = état lot 87, 0/3 APRÈS).

## Cron ajusté et notification Telegram de fin de run (lot 89)

Deux réglages manquaient au workflow `pipeline.yml` livré au lot 88, plus un
correctif de configuration — tous les trois sur le même thème : rendre le
lancement GitHub réellement exploitable au quotidien sans ouvrir l'onglet
Actions plusieurs fois par jour.

**Cron ajusté (toutes les 2 heures à minute 17).** La cadence du lot 88
(30 minutes) sous-estimait le coût d'un run : chaque passage reconstruit
l'image durcie (~2,5 Go, plusieurs minutes de runner) alors que le pipeline
traite déjà TOUTES les issues `status::todo` à chaque appel — sur un dépôt
privé, le quota de minutes runner n'est pas illimité. La nouvelle ligne est
`17 */2 * * *` : toutes les 2 heures, à minute 17 — GitHub applique les
schedules en « best effort » et concentre la congestion à l'heure pleine,
une minute décalée réduit le retard. Le verrou d'exécution du pipeline rend
un chevauchement sans risque, et `workflow_dispatch` reste le chemin d'un
lancement immédiat (cible précise, reprise, dry run). Pour changer la
cadence : éditer la ligne `cron:` du workflow (exemples : `17 * * * *` =
toutes les heures, `17 */6 * * *` = quatre fois par jour) — GitHub ne permet
pas de la paramétrer par variable de dépôt, elle vit dans le fichier.

**Notification Telegram de fin de run.** Un run cron qui échoue ne se voit
pas sinon : l'onglet Actions n'est pas une supervision. Une dernière étape
(`if: always()`, donc y compris pour un run réussi, échoué ou annulé) envoie
au chat Telegram le résultat (succès, échec, annulé), le déclencheur, la
cible (issue précise ou toutes les `status::todo`), le mode (dry run ou
réel), la durée du run et l'URL des logs. Elle est JAMAIS bloquante
(`continue-on-error: true` — une panne Telegram ne transforme pas un
pipeline vert en run rouge) et silencieuse si `TELEGRAM_BOT_TOKEN` ou
`TELEGRAM_CHAT_ID` ne sont pas configurés. Durcissements : le jeton ne
transite que par l'environnement du step (jamais interpolé dans le script,
jamais imprimé), la réponse de l'API n'est pas affichée (seul le code HTTP
est tracé), le curl porte des timeouts (`--connect-timeout 5 --max-time 15`),
et la durée part d'un horodatage écrit dans `$RUNNER_TEMP` (éphémère, hors
workspace — jamais en artifact).

**Correctif `TELEGRAM_CHAT_ID`.** Le `.env` généré au lot 88 ne le passait
PAS au conteneur : les notifications internes du pipeline (début de run, MR
créée, fin) étaient silencieusement ignorées — `telegram_client` trace
« TELEGRAM_CHAT_ID absent — notification ignorée » — même avec le jeton de
bot bien posé. Il est désormais transmis depuis une VARIABLE de dépôt (pas
un secret : c'est la classification du pipeline lui-même, qui n'a pas besoin
de cacher un chat id sans jeton de bot — `hardening.SECRET_ENV_VARS` ne
l'inclut pas). À poser dans dépôt > Settings > Secrets and variables >
Actions > **Variables** : `TELEGRAM_CHAT_ID`. ATTENTION : posé comme SECRET,
il resterait invisible du workflow et la notification resterait silencieuse.

Tests : `tests/test_lot89_cron_telegram.py` (14, sans nouvelle dépendance —
motifs précis : cron exact `17 */2` et disparition du `*/30`, dispatch
conservé, notification `always()` en dernière position après l'artifact,
`continue-on-error` sans `exit 1`, skip explicite sans jeton/chat, message
complet résultat/cible/durée/URL, horodatage première étape dans
`RUNNER_TEMP` jamais en artifact, jeton jamais en dur et réponse API non
affichée, curl avec timeouts, `TELEGRAM_CHAT_ID` depuis `vars.*` cohérent
avec la classification `hardening.SECRET_ENV_VARS`, liste de secrets
inchangée depuis le lot 88, `.env` portant le chat id, aucun
`${{ secrets.* }}` interpolé dans un `run:`, garde-fous concurrency et
permissions intacts) ; 1 adaptation assumée : la regex cron figée du test
lot 88 (`*/30` → `17 */2`). Reproduction : `scripts/repro_lot89_cron_telegram.py`
(3 constats — CRON-30 cadence trop gourmande, TELE-FIN aucune supervision de
fin de run, TELE-CHAT chat id absent du `.env` généré — 3/3 AVANT sur
prev_lot89 = état lot 88, 0/3 APRÈS).

## Déclenchement chaque début d'heure et sonde GitLab (lot 90)

**Cron horaire.** À la demande de l'opérateur, le workflow `pipeline` se
déclenche désormais CHAQUE DÉBUT D'HEURE : `0 * * * *` (UTC — Dakar est en
GMT+0, les heures locales 13 h, 14 h, 15 h… tombent donc juste). La minute
pleine est la plus congestionnée chez GitHub (schedules appliqués en « best
effort ») : un retard de quelques minutes est normal et sans conséquence —
le verrou du pipeline rend un chevauchement sans risque, et l'heure
suivante rattrape. Si les retards gênent, décaler la minute (`7 * * * *`
pour 13 h 07). `workflow_dispatch` reste le chemin d'un lancement immédiat.

**Sonde GitLab (économie de quota).** À cadence horaire, payer chaque run
complet serait ruineux : le runner GitHub ne garde AUCUN cache de couches
Docker, chaque run reconstruit l'image durcie (~2,5 Go, ~10-15 min de
runner) même s'il n'y a rien à faire. Le job ouvre donc par une SONDE
(`id: sonde`, étape 2, quelques secondes, schedule seulement) : la requête
exacte de `list_todo_issues` (issues ouvertes + label `status::todo`,
chemin projet URL-encodé comme le `quote(safe='')` du client) envoyée avec
le jeton en en-tête `PRIVATE-TOKEN` (jamais dans l'URL), filtre
`ALLOWED_AUTHORS` appliqué comme en aval. Décision :
aucune issue à faire → sortie `todo=false` et les étapes lourdes (checkout
… run … artifact … notification) sont SAUTÉES — ~1 min facturée au lieu de
~15 ; erreur d'API (réponse illisible, non-liste, curl en échec) → run
sauté aussi : l'heure suivante retentera (le pipeline est un poller, rien
ne se perd) au lieu de payer un build complet pendant une panne GitLab.
Sur `workflow_dispatch` la sonde ne tourne PAS — un lancement manuel va
toujours au bout (conditions écrites en `!= 'false'`, jamais `== 'true'`).
La sonde est une OPTIMISATION DE COÛT, pas un filtre de sécurité : le
pipeline reste l'autorité (auteurs, provenance du label, verrou DATA_DIR) ;
au pire elle déclenche un run que le pipeline juge sans travail, ou saute
une heure que la suivante rattrape. Conséquence : la notification Telegram
est silencieuse sur un run sauté (pas de message « succès » chaque heure —
spam qui noierait les vrais signaux).

**Le budget : que peut-on faire avec le quota gratuit ?** Sur un dépôt
PRIVÉ, GitHub n'inclut pas de minutes illimitées — plan **Free :
2 000 minutes/mois** (≈ 33 h 20), Pro : 3 000, Team : 3 000, Enterprise
Cloud : 50 000 (runner Linux `ubuntu-latest` = multiplicateur 1× ; chaque
job est arrondi à la minute supérieure ; un dépôt PUBLIC, lui, est
illimité — mais ce dépôt DOIT rester privé : il exécute l'agent IA).
Décomposition d'un run :

| Scénario | Coût approximatif |
| --- | --- |
| Heure vide (sonde → saut) | ~1 min (arrondi du job) |
| Run avec 1 issue | ~12-18 min de fixe (build froid + egress + check-config) + ~10-25 min d'issue |
| Run avec N issues | fixe + N × ~10-25 min (un seul build pour les N) |

Durée d'une issue (bornes issues de la configuration, pas des mesures) :
la phase dev de l'agent est plafonnée par `TIMEOUT_DEV_SEC` (1800 s = 30
min), les tests par `TIMEOUT_TEST_SEC` (900 s = 15 min) — une issue
standard va typiquement de ~10 à ~25 min (l'agent travaille souvent moins
vite que ses plafonds, la suite de tests du dépôt cible dure quelques
minutes) ; pire cas ~45-50 min + relances (une issue en échec sur limite
de débit repart en `status::todo`). Le run entier reste borné par
`timeout-minutes: 240` (et `RUN_BUDGET_TOTAL_SEC` côté pipeline).

En pratique avec le plan Free : comptez ~720-900 min/mois de plancher
(heures vides) + ~25-40 min par issue traitée — soit environ **30 à 40
issues/mois** avant de toucher le plafond ; au-delà, passer sur Pro
(3 000 min ≈ 60-80 issues/mois) ou réduire la cadence. Le compteur se
surveille dans dépôt > Actions > (run) > « Billing » et dans les
Settings du compte > Billing. Optimisation future si besoin : cache des
couches Docker via `buildx --cache-from type=gha` (ferait tomber le fixe
de ~15 min à ~2-3 min par run avec travail).

Tests : `tests/test_lot90_sonde_horaire.py` (14, sans nouvelle dépendance
— cron exact `0 * * * *` et disparition des anciennes cadences, sonde en
2e position sur schedule seulement, requête miroir de `list_todo_issues`
avec jeton en en-tête, filtre `ALLOWED_AUTHORS`, fail-safe API → run
sauté, sortie `$GITHUB_OUTPUT`, contrat « optimisation pas sécurité »
documenté, 8 étapes lourdes conditionnées + auth combinée, conditions
jamais `== 'true'`, artifact/notification `always() && sonde`, aucun
nouveau secret, garde-fous 88/89 intacts) ; adaptations assumées : regex
cron figées des tests 88 et 89 (`17 */2` → `0 * * * *`) et assertion
`always()` de la notification (lot 89) qui porte désormais la condition
de sonde. Reproduction : `scripts/repro_lot90_sonde_horaire.py` (3
constats — CRON-2H pas le début de chaque heure, SONDE chaque run horaire
payait la construction froide, TELE-HEURE message « succès » chaque heure
vide — 3/3 AVANT sur prev_lot90 = état lot 89, 0/3 APRÈS).

## Sonde de permissions et échauffement de opencode au build (lot 91)

**Le constat.** Le build de l'image durcie a échoué à l'étape finale
(`smoke_test.py --permissions --mode strict`, étape 16/16) avec :
`opencode debug config` impossible — « timed out after 90 seconds » sur la
première sonde (« refus appliqués par opencode (repo sans config) »), alors
que la deuxième sonde (« refus maintenus malgré un opencode.json hostile »)
passait en quelques secondes juste après. Le log dit donc lui-même la cause :
le PREMIER lancement complet de opencode dans une image fraîche
(initialisation de son dossier de données, chargement du plugin ECC et de ses
81 dépendances) dépasse les 90 s du délai sur un runner GitHub Actions ;
une fois ce travail écrit sur disque, l'appel suivant est rapide. Un
opencode sain mais froid était ainsi condamné comme « non vérifiable » —
échec fermé payé à tort, build jeté.

**Deux couches de correctif.**

1. **Échauffement dans le Dockerfile** : une étape
   `RUN python3 smoke_test.py --warmup "$OPENCODE_WARMUP_SECONDS"` précède la
   sonde de permissions. Le délai est de 180 s (entier entre 1 et 600 s),
   suivi du nettoyage borné des processus. Le résultat de l'initialisation
   reste dans la couche d'image. Les logs affichent le statut, le code de
   sortie éventuel et la durée, sans afficher le JSON de configuration.
   L'échauffement est consultatif ; la sonde strict reste l'autorité
   (échec fermé du lot 81). Une valeur de délai invalide échoue au build.
   Réglage local : `make smoke OPENCODE_WARMUP_SECONDS=240` ; build direct :
   `docker build --build-arg OPENCODE_WARMUP_SECONDS=240 .`.
   Dans GitHub Actions, variable de dépôt facultative
   `CI_OPENCODE_WARMUP_SECONDS` (défaut 180).
2. **Réessai unique après timeout dans la sonde** (`agent_permissions._probe`)
   : un timeout du premier appel n'est plus un verdict — la sonde réessaie
   une fois (le premier appel sert d'échauffement, le second mesure vraiment).
   Si les DEUX tentatives expirent, opencode est réellement défaillant et le
   verdict « non vérifiable » tombe comme avant (échec fermé maintenu).
   Pendant le build, la sonde affiche désormais
   « ⏳ … tentative 1/2 … le premier lancement complet d'opencode sert
   d'échauffement, nouvel essai » au lieu de mourir en silence.

**Diagnostic renforcé.** Sur POSIX, `subprocess.run` PERD le contenu d'un
pipe stderr capturé quand le délai expire (le `TimeoutExpired` ne le porte
pas) : ce que opencode avait écrit avant de se figer disparaissait
exactement au moment où il devenait utile. Le stderr de la sonde va
maintenant dans un fichier (même esprit que le lot 21 pour stdout — fichier,
pas pipe) et le détail d'échec le cite tronqué : nombre de tentatives,
rappel de l'échauffement, stderr du blocage. Le brut
« Command … timed out after N seconds » ne revient plus — un diagnostic qui
dit ce qui s'est passé et quoi en conclure.

Tests : `tests/test_lot91_sonde_echauffement.py` (5, sans nouveau secret ni
dépendance — faux binaire opencode par compteur d'appels sur fichier : le
cas du build réel où l'appel 1 expire et l'appel 2 passe → les deux sondes
finissent vertes avec 3 appels ; timeout PERMANENT → les deux tentatives
expirent, échec fermé avec « tentative 2/2 » et « échauffement » dans le
détail, plus jamais le brut subprocess ; stderr du blocage présent dans le
diagnostic ; Dockerfile : échauffement présent AVANT la sonde et
`PERMISSIONS_PROBE=strict` intact ; le délai propre de `git init` (30 s) ne
connaît aucun réessai). Adaptation : les variables internes `FAUX_*` du
repro rejoignent `_TECHNICAL_VARS` du gardien env-drift. Reproduction :
`scripts/repro_lot91_sonde_echauffement.py` (3 constats — REESSAI verdict
immédiat au premier timeout, ECHAUFF-DF pas d'étape d'échauffement avant la
sonde, DIAG brut subprocess sans stderr ni échauffement — 3/3 AVANT sur
prev_lot91 = état lot 90, 0/3 APRÈS).

## Téléchargement de gitleaks résilient aux pannes réseau du builder (lot 92)

**Le constat.** Le build a échoué cette fois à l'étape 9/17 (le téléchargement
de gitleaks) avec `wget: bad address 'github.com'` à ~5 s : le DNS du builder
n'a pas résolu github.com, et le bloc d'origine mourait à la PREMIÈRE
tentative — un wget unique, silencieux (`-q`), sans réessai ni piste d'action.
Le build précédent avait franchi cette même étape : la panne était
transitoire, et un build de ~15 min a été jeté pour quelques secondes de DNS.
Même famille que le lot 91 (la sonde de permissions) : un aléa
d'infrastructure ne doit pas condamner un build ; un échec réel, lui, reste
fermé mais doit être expliqué.

**Le correctif : `docker/install_gitleaks.sh`.** Le téléchargement quitte le
Dockerfile pour un script dédié, testable sans docker ni réseau :

1. **Réessais bornés** (4 par défaut, `GITLEAKS_TENTATIVES`) espacés d'une
   attente croissante 3 s, 6 s, 9 s… (`GITLEAKS_PAUSE` impose une attente
   fixe : surcharge prévue pour les tests) — une panne qui se résorbe en
   quelques secondes est absorbée ; une panne qui persiste ne fait pas
   tourner le build en boucle.
2. **Diagnostic complet** : chaque tentative est tracée (« tentative 2/4 en
   échec ») et l'échec final nomme la piste DNS (« bad address », « Temporary
   failure in name resolution »), suggère de vérifier le réseau du builder
   (`docker build --network=host` en local) et rappelle l'échappatoire
   assumée : `--build-arg GITLEAKS_VERSION=` construit une image SANS gitleaks.
3. **Échec fermé et garde inchangée** (lot 15) : la somme sha256 de la release
   officielle doit correspondre au caractère près, sinon rien n'est extrait —
   un échec de somme est fatal (refaire un téléchargement corrompu depuis
   l'URL officielle ne serait pas un aléa transitoire mais une altération).
   `GITLEAKS_VERSION` vide reste un saut explicite, désormais annoncé.

Tests : `tests/test_lot92_gitleaks_reseau.py` (6, sans réseau ni docker —
faux wget en tête de PATH piloté par compteur d'appels, archive factice dont
la somme sha256 réelle est injectée dans `GITLEAKS_SHA256_AMD64` : réseau
rétabli après 1 échec → installé en 2 appels ; panne persistante → 3 appels
puis échec fermé avec tentatives/DNS/échappatoire ; archive corrompue →
somme invalide, rien n'est extrait ; version vide → saut explicite ;
architecture non gérée → refus clair ; Dockerfile délègue au script, plus
aucun wget inline). Adaptation assumée : l'assertion du lot 15
(« sha256sum -c » dans le Dockerfile) vérifie désormais la délégation au
script — la garde, elle, reste effective (testée dans le script).
Reproduction : `scripts/repro_lot92_gitleaks_reseau.py` (3 constats —
REESSAI verdict à la première tentative, DIAG échec muet sans piste d'action,
FENETRE panne temporelle de 4 s mortelle pour une fenêtre de tolérance
nulle — 3/3 AVANT sur prev_lot92 = état lot 91, 0/3 APRÈS ; le bloc AVANT
est extrait du Dockerfile sondé et exécuté pour de vrai avec le faux wget).

## Image de test complète : plus aucun fichier exigé par la suite absent de /app (lot 93)

**Le constat.** `make test` — la suite pytest tourne DANS l'image de test
(image de prod + `Dockerfile.test`, WORKDIR /app) — a échoué sur 12 tests,
tous de la même famille : des fichiers que la suite lit ou exécute depuis
/app n'y sont pas. 2531 tests passaient autour : le code n'était pas en
cause, l'inventaire de copie l'était. L'image de test a suivi les lots (54,
65, 66, 87, 88 : chaque fichier racine lu par un test finissait par une
ligne COPY dédiée), mais tout le dossier `scripts/` — hors les deux
vérificateurs du lot 52 — et trois racines (`.gitignore`, `AGENTS.md`,
`GUIDE_EXPLOITATION.md`) n'y sont jamais entrés ; make non plus, alors que
la docstring des tests lot 85 assume make « présent dans l'image de test »
(recettes `version`/`version-check` sautées en image, repro lot 87 aux
constats dégradés « constat limité »). Les 12 échecs : test_lot73
(`verif_egress_agent.sh` présent et exécutable), test_lot81 (`.gitignore`
couvre les secrets annoncés), test_lot85 ×7 (cinq repros commités présents,
repros 84 et 85 relancés, garde PKG-02 lisant `AGENTS.md` parmi les cinq
docs, contrat DOC lisant `GUIDE_EXPLOITATION.md`), test_lot87 (repro
relancé).

**Le correctif.**

1. **`COPY scripts/ ./scripts/`** dans `Dockerfile.test` + levée de
   l'exclusion `scripts/*` du dockerignore de test — sans cela le COPY est
   mort-né : un fichier exclu du contexte de build n'est copiable par
   personne. La garde PKG-02 (lot 85) exige que tout script cité par les
   cinq docs existe DANS L'IMAGE (la suite y tourne) et les repros 84/85/87
   s'y exécutent : l'inventaire au cas par cas ne pouvait pas tenir — tout
   nouveau script cité entre désormais automatiquement.
2. **Ligne dédiée pour les trois racines** (`.gitignore`, `AGENTS.md`,
   `GUIDE_EXPLOITATION.md`) + levée de l'exclusion `.gitignore` — même
   raisonnement lot 54 (ligne dédiée, gardes mises à jour).
3. **`apk add --no-cache make` dans l'image de TEST** : les recettes
   `version`/`version-check` (tests lot 85) s'exécutent pour de vrai en
   image et le repro lot 87 produit ses constats complets. L'image de PROD
   reste sans make — sa ligne apk est verrouillée mot pour mot (périmètre
   minimal, contrat lot 52 inchangé).
4. **Adaptations assumées** : gardien lot 54 (`_REQUIS` passe à 9 entrées ;
   les justifications « jamais lu à la racine » de `.gitignore`,
   `AGENTS.md` et `GUIDE_EXPLOITATION.md` étaient devenues fausses —
   retirées) et gardien lot 52 (les scripts dits « locaux »
   `upgrade-opencode.sh` / `pin-apk-versions.sh` entrent désormais dans
   l'image de test, cités par les docs ; l'interdit sur la forme `scripts/`
   nue reste, et l'image de PROD exclut toujours `scripts/` en entier).

Tests : `tests/test_lot93_image_test_completude.py` (4 — les dix fichiers
des 12 échecs dans le contexte de build de test et copiés avant le chown,
bits d'exécution compris ; dockerignore de test sans `.gitignore` ni
`scripts/*` mais vrais secrets toujours exclus ; make en image de test avant
USER node et ligne apk de prod exacte ; anti-dérive PKG-02 côté image — tout
script cité par les cinq docs couvert par un COPY de `Dockerfile.test`).
Reproduction : `scripts/repro_lot93_image_test_completude.py` — le contenu
de /app est simulé depuis les deux Dockerfiles et les deux dockerignore
(sémantique docker « dernier motif gagnant », ré-inclusion sans effet sous
un dossier élagué) : 12/12 manques AVANT sur l'état lot 92, 0/12 APRÈS ;
`--sim DEST` matérialise l'arbre (bits d'exécution préservés) pour relancer
la suite entière — les 12 mêmes échecs que le `make test` réel, reproduits
puis disparus.

## Le conteneur durci réchauffe opencode malgré le tmpfs /home/node (lot 94)

**Le constat.** `make smoke` — `docker run --read-only --cap-drop=ALL …
--tmpfs /tmp … --tmpfs /home/node … python3 smoke_test.py` — a échoué sur les
deux sondes de permissions : « non vérifiable — `opencode debug config` a
échoué (code 1) », sans un mot d'explication, alors que tout le reste passait
(`opencode --version` compris). Le mécanisme : l'échauffement du lot 91 tourne
en `USER node`, son résultat (dossier de données de opencode) est écrit dans
`/home/node` — que la commande durcie canonique monte en **tmpfs VIDE et
jetable**. Au runtime, le tmpfs masque la couche d'image : l'échauffement du
build disparaît, opencode repart **froid à chaque smoke** et son premier
`opencode debug config` échoue (le smoke test est sans réseau par conception ;
le run durci de production ne garde son échauffement que par ses volumes
nommés, que `make smoke` n'a pas). Second défaut révélé au passage : un échec
rapide (code != 0) ne citait RIEN — le stderr capturé en fichier (lot 91)
n'était relu que sur timeout, ce que opencode avait écrit avant de mourir
était jeté exactement quand il devenait utile.

**Le correctif.**

1. **L'échauffement survit au masquage** : le Dockerfile archive le HOME
   chauffé dans `/opt/opencode-warm` juste après l'étape du lot 91 (en
   `USER root`, `cp -a /home/node/. …` — le contenu garde `node:node`, le
   dossier appartient à root : l'agent le lit, ne l'altère pas). `/opt` n'est
   pas masqué par le tmpfs : l'archive reste dans l'image au runtime.
2. **Le smoke test se réchauffe** : `smoke_test.py` restaure l'archive quand
   le dossier de données manque (`~/.local/share/opencode` absent = HOME
   tmpfs vide). Dans le smoke complet, la restauration intervient dès
   l'entrée, avant tout lancement d'OpenCode, même `--version` : une création
   prématurée du dossier de données rendrait la restauration tardive inopérante.
   Le log distingue restauration, HOME déjà initialisé et archive absente.
   No-op au build (déjà chaud) et dans un HOME persisté (volumes
   du run durci de production) ; surcharge possible par
   `OPENCODE_WARM_HOME` (tests/repro). Aucun contournement : on restitue un
   état déjà produit au build — les sondes strict restent l'autorité
   (échec fermé lot 81), un opencode défaillant même réchauffé est toujours
   détecté.
3. **Diagnostic du code != 0** : `agent_permissions._probe` relit stderr ET
   sortie depuis les fichiers (lots 21/91 : fichier, pas pipe) et les cite
   tronqués dans le détail — fin du « a échoué (code 1) » aveugle.

Tests : `tests/test_lot94_warm_home_tmpfs.py` (6 — le scénario make smoke
complet via le VRAI `smoke_test.main` : HOME tmpfs vide réchauffé depuis
l'archive, sondes vertes sans un seul échec du faux opencode ; HOME déjà
chaud jamais écrasé ; archive absente → échec fermé mais stderr enfin cité ;
opencode cassé même réchauffé reste un échec — anti-contournement ; échec
code 3 cite stderr ET sortie ; Dockerfile : archive entre échauffement et
sonde strict, en `USER root`, restauration avant `verify_with_opencode`).
Reproduction : `scripts/repro_lot94_warm_home.py` — 3/3 défauts AVANT sur
l'état lot 93 (MASQUE-DF : tmpfs canonique masque l'échauffement sans
archive ni restauration ; FROID-RUN : le smoke test réel du conteneur durci
simulé échoue « non vérifiable — a échoué (code 1) » ; DIAG : stderr jeté),
0/3 APRÈS.

## Le .gitignore de config que opencode maintient tue opencode en conteneur durci (lot 95)

**Le constat.** `make smoke` — le conteneur durci canonique (`--read-only`)
— a échoué sur les deux sondes de permissions : « non vérifiable — `opencode
debug config` a échoué (code 1) — stderr : Error: Unexpected error /
Unknown: FileSystem.writeFile (/opt/ecc/opencode/.gitignore) ». Le mécanisme
(opencode 1.18.34, `packages/opencode/src/config/config.ts`, confirmé par
repro avec le binaire réel installé depuis le lockfile du projet) :
`Config.ensureGitignore(dir)` écrit `node_modules / package.json /
package-lock.json / bun.lock / .gitignore` dans **chaque répertoire de
config — dont `$OPENCODE_CONFIG_DIR` (`/opt/ecc/opencode`)** — **si le
fichier est absent** ; l'appel est `ensureGitignore(dir).pipe(Effect.orDie)`
et **seule l'erreur `PermissionDenied` est avalée**. Au build, le dossier est
root sur un FS inscriptible : l'écriture en `USER node` échoue EACCES,
avalée — **le build passe toujours** (c'est pourquoi le défaut a survécu à
trois reconstructions). Au runtime durci (`--read-only`, make smoke, job CI,
compose agent : `read_only` + volume `:ro`), elle échoue EROFS : non avalée,
`Effect.orDie` tue opencode au **premier** `opencode debug config` — et
aurait tué de la même façon chaque run réel, pas seulement le smoke.

**Le correctif.**

1. **L'image crée le fichier que opencode veut maintenir** : après le
   déploiement ECC (toujours exécuté, image sans ECC comprise), le Dockerfile
   écrit le `.gitignore` canonique dans `$OPENCODE_CONFIG_DIR` (les cinq
   entrées de `ensureGitignore`, 63 octets — le contenu exact mesuré au repro
   avec le binaire réel). opencode ne réécrit **jamais** un `.gitignore`
   existant : plus aucune écriture n'est tentée, quel que soit le système de
   fichiers — le conteneur durci ne peut plus le tuer. Aucun contournement :
   on restitue l'état que opencode lui-même tente de produire à chaque
   démarrage (au build, l'écriture était refusée par le dossier root et
   avalée — le fichier ne naissait jamais). Le fichier appartient à root :
   l'agent ne peut pas l'altérer.
2. **Le smoke test ferme le cas volume hôte** : en production (compose
   agent), `/opt/ecc/opencode` est monté **en lecture seule depuis un volume
   hôte** (`${OPENCODE_ECC_DIR:-~/.opencode-ecc-config}`) qui **masque** la
   couche d'image — s'il n'a pas le `.gitignore`, chaque run réel mourrait
   cryptiquement. `smoke_test.py` échoue désormais fermé quand une config ECC
   (`opencode.json`/`.jsonc`) est présente sans ce fichier — un dossier sans
   config ECC (image `--build-arg ECC_VERSION=`) n'est pas concerné. Côté
   hôte : `printf 'node_modules\npackage.json\npackage-lock.json\nbun.lock\n.gitignore'
   > ~/.opencode-ecc-config/.gitignore` (une fois, après installation ou mise
   à jour de la config ECC du volume).

Tests : `tests/test_lot95_config_dir_gitignore.py` (8 — le Dockerfile crée le
fichier au contenu canonique, après le déploiement ECC et en `USER root`,
hors du `if ECC_VERSION` ; la réplique fidèle de `ensureGitignore`, exécutée
pour de vrai : EACCES avalé sur un dossier non inscriptible — pourquoi le
build passait —, EROFS fatale sur un FS read-only simulé — le constat du
user —, aucune écriture tentée quand le fichier existe ; le printf extrait du
Dockerfile est rejoué tel quel par `sh` ; le smoke échoue fermé avec une
config ECC sans `.gitignore`, passe avec, reste silencieux sans config ECC ni
`OPENCODE_CONFIG_DIR`). Reproduction : `scripts/repro_lot95_config_dir_gitignore.py`
— 3/3 défauts AVANT sur l'état lot 94 (GITIGNORE-DF : l'image embarque
l'amorce du crash ; MORT-RO : la réplique meurt en read-only avec le constat
exact ; VOLUME-HOTE : le smoke laissait passer un volume hôte sans le
fichier), 0/3 APRÈS.

## Un état Docker Compose obsolète ne bloque plus egress-up (lot 96)

**Le constat.** `make check-agent RUNTIME=v1` a échoué après le WARN bénin « Found orphan
containers (opencode-pipeline-agent-1) » — bénin car l'agent est défini par
l'invocation fusionnée (`docker-compose.egress.yml` + `docker-compose.agent.yml`,
même projet compose `opencode-pipeline`) et l'invocation egress seule ne le
définit pas : compose le signale, il ne le touche pas. L'échec réel : le `up`
meurt sur « Error response from daemon: container 4e551bf… is not connected to
the network opencode-pipeline_pipeline-internal », et le nettoyage de compose
échoue à son tour sur la suppression du réseau avec la même erreur. Cause : un
**endpoint réseau fantôme** — après la mort brutale d'un conteneur (kill -9,
reboot dur de l'hôte, OOM du démon) ou une interruption pendant un up/down
antérieur, le démon garde la trace de connexion de l'ancien conteneur
egress-proxy sur `pipeline-internal` ; il refuse alors à la fois la recréation
du conteneur ET la purge du réseau. Tant que l'état n'est pas nettoyé, `make
egress-up` échoue quoi qu'on fasse — et l'opérateur devait tout purger à la
main.

**Le correctif.**

1. **`make egress-reset`** purge chirurgicalement l'état du projet, par
   labels (`com.docker.compose.project=opencode-pipeline` — la cohérence du
   nom avec `name:` du compose est testée) : rm -f des conteneurs du projet
   (tous états — ce qui purge leurs endpoints), puis pour chaque réseau :
   `network disconnect -f` des résidus que `network inspect` liste encore,
   et `network rm`. Les VOLUMES nommés (`opencode-m2`, `opencode-npm`) ne
   sont jamais touchés, ni les objets d'un autre projet du démon. La cible
   n'échoue jamais ; si un réseau reste non supprimable, un AVERTISSEMENT
   visible demande de redémarrer le démon Docker (dernier recours).
2. **Réessai unique dans `egress-up`**, même philosophie que la sonde
   `_probe` du lot 91 : premier `up` échoué (erreur de build comprise) →
   `egress-reset` → second `up` ; s'il échoue encore, make échoue (échec
   fermé). Les voies `run-egress`, `check-egress`, `agent-up` et
   `check-agent` en bénéficient toutes (elles passent par `egress-up`).
   Volontairement SANS `--remove-orphans` : il supprimerait l'agent à chaque
   `egress-up` — le WARN orphelin est attendu, documenté, et l'agent n'est
   pas touché (il est recréé par l'étape suivante de `agent-up` si le reset
   a dû passer).

Tests : `tests/test_lot96_egress_reset.py` (11, sans docker : analyse
statique du Makefile — cible + .PHONY, cohérence `COMPOSE_PROJECT` ↔ `name:`,
ordre de purge ps → rm -f → inspect → disconnect → rm, ni `volume rm` ni
`down` ni `--remove-orphans`, tolérance `|| true`, réessai exactement unique,
chaîne `run-egress`/`check-egress`/`agent-up` intacte, recettes validées
`sh -n`, recettes tabulées — garde de l'incident d'atelier où l'édition
convertissait les tabulations en espaces). Reproduction :
`scripts/repro_lot96_egress_stale.py` — faux binaire `docker` sur PATH (aucun
démon, aucun réseau réel) simulant le démon à endpoint fantôme avec l'erreur
exacte de l'opérateur : 3/3 défauts AVANT sur l'état lot 95 (git archive
f4e9e34), 0/3 APRÈS ; garde SAIN : en état sain, un seul up et zéro
suppression.

## Le message du service agent n'est plus perdu, et le filet cgroup se vérifie avant le premier run (lot 97)

**Le constat.** Un run réel en mode agent (`AGENT_RUNNER_URL` posé, `make
run-agent`) est mort sur la première tâche en 0,0 s : « [IA] Tâche en échec
(tentative 1/2, exit_code=126) après 0.0s — extrait : » suivi de RIEN. Ni le
log de la tâche (0 octet), ni l'extrait console, ni le viewer ne disaient
pourquoi — l'issue passait en `status::error`, le run finissait
`outcome=no_repos_to_test` et rien ne permettait d'agir. Le mécanisme : le
service `agent` exécute les commandes avec le confinement cgroup OBLIGATOIRE
(lot 84, échec fermé) — sous-arbre cgroup v2 délégué absent sur l'hôte ⇒
`CgroupRequiredError` AVANT tout lancement. Le service renvoie alors
HTTP 200 `{returncode: 126, stderr: "<raison>"}` — et le client
`agent_runner.run_remote`, en mode fusion (`stderr=STDOUT`), écrivait le
`stdout` du service dans le log puis JETAIT son champ `stderr` (condition
« stderr is not subprocess.STDOUT »). Or en mode fusion, ce champ ne porte
précisément que l'erreur de lancement (le stderr de l'enfant, lui, est déjà
fusionné côté service) : la seule copie de la raison disparaissait
exactement là où l'opérateur la cherche. Sortie : exit 126 muet, aucune
piste — alors que le message disait tout : « cgroup v2 délégué
indisponible : ... déléguez un sous-arbre cgroup v2 au conteneur ... ou
posez PIPELINE_CGROUP_REQUIRED=false en le sachant ».

**Le correctif — quatre couches fermées sur un test, et le geste hôte
automatisé.**

1. **`agent_runner.run_remote` n'abandonne plus le message.** En mode fusion,
   le champ `stderr` du service est écrit dans le log de la tâche, préfixé
   « [AGENT] » (il ne peut contenir qu'une erreur de lancement ou de capture —
   jamais de doublon du stderr de l'enfant). Hors fusion, il est le stderr de
   l'enfant : écrit tel quel, sans préfixe, comme avant. L'extrait console de
   « Tâche en échec » et le viewer affichent enfin la cause ; sans raison
   (service muet), rien n'est inventé — 126 reste muet, comme avant.
2. **`cgroups.readiness()`** : le filet est sondé POUR DE VRAI (création puis
   suppression immédiate d'un sous-groupe — le même geste qu'une exécution) et
   le détail est ACTIONNABLE : la racine fautrice (`PIPELINE_CGROUP_ROOT`), le
   montage à créer (`CGROUP_DELEGUE`, cf. `docker-compose.agent.yml`), le
   `chown 1000:1000` côté hôte, ou l'opt-out explicite
   (`PIPELINE_CGROUP_REQUIRED=false`) — pas un simple « indisponible ».
3. **Le contrat `/health` passe en v3** : champ « cgroup »
   `{ready, required, detail}`. Le précontrôle de démarrage
   (`startup_check.check_execution`) REFUSE le run (critique) quand le service
   refusera TOUTE commande (`required` && `!ready`) — l'issue n'est plus
   brûlée sur un échec annoncé —, avertit sans bloquer quand l'opérateur a
   posé `PIPELINE_CGROUP_REQUIRED=false` (décision explicite, tracée), et
   refuse un service v2 ou mal formé — l'image du pipeline et celle de
   l'agent avancent ensemble. `config_check.check_agent_isolation` fait le
   même travail pour `make check-agent RUNTIME=v1`, et `agent_server.main()` annonce
   l'état dès le démarrage dans les logs du conteneur agent lui-même.
4. **`make cgroup-setup`** : le geste hôte que nomme le détail est devenu UNE
   commande — création du sous-arbre délégué (`CGROUP_DELEGUE` lu dans `.env`,
   défaut `/sys/fs/cgroup/opencode-agent`, la même valeur que compose) et
   `chown -R 1000:1000` via sudo, idempotent ; refuse clairement un hôte sans
   cgroup v2. Aucune exécution DANS le conteneur ne peut faire ce geste : le
   montage et le chown sont des opérations de l'hôte — le makefile est le bon
   endroit. Recette tabulée et validée `make -n` (garde de l'incident
   d'atelier du lot 96).
5. **Le 127 qui attendait derrière le 126 est fermé** (constat RESOLUTION du
   repro). `child_environment` (lot 73) retirait PATH et HOME de l'enfant du
   service — or sans PATH, l'exec d'un nom nu (`opencode`, `npm`, `node`) ne
   cherche que `/bin:/usr/bin` (`os.defpath`) et rate `/usr/local/bin` où
   l'image installe opencode et npm : une fois le filet cgroup rétabli, chaque
   commande de l'agent serait morte en 127 sans jamais s'expliquer. Le PATH et
   le HOME du SERVICE — posés par le compose, même confiance que les clés IA
   déjà transmises — atteignent désormais l'enfant, et restent INJECTABLES PAR
   PERSONNE (une requête qui les porte est ignorée ; secrets et le reste du
   filtre — `LD_*`, `GIT_*`, `BASH_ENV`, `PYTHONPATH`, `NODE_OPTIONS` —
   exclus des deux côtés comme avant). Le 127 du service nomme en plus le
   PATH de l'enfant (« — PATH de l'enfant : … ») : un binaire absent devient
   diagnostiquable au lieu d'un « No such file or directory » brut.

Tests : `tests/test_lot97_message_agent_perdu.py` (19 — la raison du service
atteint le log en mode fusion avec préfixe et sans double retour à la ligne,
hors fusion sans préfixe, bout en bout via `run_task` avec extrait console non
vide, service muet toujours muet ; `readiness` prêt sans résidu / racine
absente / écriture refusée / `PIPELINE_CGROUP_KILL=false`, chaque détail
nommant son geste ; contrat `/health` v3 propagé au client, `main()` avertissant
au démarrage ; `check_execution` critique quand le filet manque, non bloquant
quand il est assumé, refus du contrat v2 ; `check_agent_isolation` sur les
quatre états ; `child_environment` garde le PATH/HOME du service et ignore
celui d'une requête, sans PATH du service l'enfant n'en a pas, un 127 bout en
bout nomme le PATH de l'enfant). Adaptations assumées : la fixture conftest du
filet de substitution couvre aussi `readiness()` (un contrat `/health` réel ne
doit pas dépendre du hasard de la machine de développement — un `environ`
explicite garde le comportement réel pour les tests ciblés), et les gardes
lot 16/37 + `test_agent_limits` passent au contrat v3.

Reproduction : `scripts/repro_lot97_message_agent_perdu.py` — un VRAI service
agent (le module de l'arbre sondé, serveur HTTP réel sur 127.0.0.1) et le
VRAI chemin du pipeline (`run_task` → `_run_ai` → `run_remote`), racine cgroup
factice sans `cgroup.controllers` et faux `opencode` (shim créé par le repro
lui-même, en tête de PATH) : 4/4 défauts AVANT sur l'état lot 96 (log de
tâche vide, extrait console vide, contrat `/health` silencieux, commande
jamais résoluble — 127 sous PATH amputé), 0/4 APRÈS ; le faux opencode tourne
réellement dans la phase de non-régression (sa sortie atteint le log).

## Un hôte sans cgroup v2 est nommé, la sortie de secours est écrite (lot 98)

**Le constat.** Sur un hôte SANS cgroup v2 délégable — cas réel : conteneur
k8s en cgroup v1, `/sys/fs/cgroup` tmpfs monté en lecture seule — l'opérateur
qui suit le chemin prévu échoue deux fois : `make check-agent RUNTIME=v1` refuse
(confinement indisponible, lot 84 : comportement voulu) en renvoyant à
`make cgroup-setup`, et `make cgroup-setup` répond « cgroup v2 indisponible
sur l'hôte — cf. GUIDE_EXPLOITATION.md § 7 » : un renvoi à la doc, sans le
cas détecté, sans la racine fautive réelle, sans la sortie de secours. Sur un
tel hôte, le geste hôte est une impasse STRUCTURELLE (pas un oubli) : aucune
commande ne peut y créer un sous-arbre cgroup v2, et la seule voie est
l'opt-out déjà prévu (PIPELINE_CGROUP_REQUIRED=false dans .env.agent, filet
limité à killpg+subreaper, tracé en warning) — que ni le message de la
recette, ni `.env.agent.example` (le fichier que l'opérateur recopie), ni le
GUIDE ne mettaient en face du cas.

**Le correctif — trois couches, échec fermé inchangé.**

1. **`make cgroup-setup` honore la racine du code** : `PIPELINE_CGROUP_ROOT`
   (environnement puis `.env`, défaut `/sys/fs/cgroup` — la même variable que
   `cgroups.configured_root`) au lieu d'un chemin en dur : le message cite la
   racine FAUTRICE réelle, et `CGROUP_DELEGUE` est lu de la même façon
   (environnement puis `.env`).
2. **Le cas cgroup v1 est NOMMÉ** : hiérarchies memory/pids/systemd détectées
   sous la racine ⇒ « hôte cgroup v1 détecté sous … — la délégation cgroup v2
   y est IMPOSSIBLE : exécutez le pipeline sur un hôte cgroup v2, ou posez
   PIPELINE_CGROUP_REQUIRED=false dans .env.agent en le sachant » ; la branche
   générique (racine absente/vide) nomme AUSSI l'opt-out. L'échec reste fermé :
   exit 1 dans les deux branches, rien n'est créé, sudo jamais atteint.
3. **La sortie de secours est visible au bon endroit** : `.env.agent.example`
   documente `PIPELINE_CGROUP_REQUIRED=false` (quand la poser, ce qu'elle
   coûte, ce que `make check-agent RUNTIME=v1` affichera alors), et
   GUIDE_EXPLOITATION.md § 7 gagne l'entrée « make cgroup-setup échoue
   cgroup v2 indisponible / hôte cgroup v1 détecté ».

Tests : `tests/test_lot98_cgroup_setup_v1.py` (12 — recette analysée
statiquement et exécutée POUR DE VRAI via sh sur des racines factices : v1
détecté et nommé, racine vide nommée, opt-out dans les deux branches, échec
fermé avant tout sudo, PIPELINE_CGROUP_ROOT lu dans l'environnement, recette
sh-valide et tabulée ; `.env.agent.example` documente l'opt-out sans toucher
aux avertissements secrets ; GUIDE § 7 gagne l'entrée dédiée).

Reproduction : `scripts/repro_lot98_cgroup_setup_v1.py` — la recette de
l'arbre sondé est extraite, convertie sh (moule lot 96) et exécutée avec une
racine factice (la racine système éventuelle du texte est substituée : le
constat porte sur la LOGIQUE de la recette, déterministe sur tout hôte, sans
sudo ni docker) : 5/5 défauts AVANT sur l'état lot 97 (racine système ignorée
— PIPELINE_CGROUP_ROOT absent de la recette, v1 non détecté, opt-out absent
du message, sortie de secours absente de `.env.agent.example` et du GUIDE),
0/5 APRÈS.

## Publication 1.0.0 : la rc est promue après validation de bout en bout (lot 99)

**Le constat.** La règle posée au lot 88 — « tag 1.0.0 après validation sur
vraies issues » — est désormais remplie : le run opérateur en mode agent
(`AGENT_RUNNER_URL` posé, `make run-agent RUNTIME=v1`) est allé au bout du traitement
tests/commit/push/MR sur une vraie issue. Ce passage est rendu possible par
les lots 97-98 : le filet cgroup est vérifié AVANT le premier run (l'issue
n'est plus brûlée sur un échec annoncé), la raison d'un refus du service
agent atteint le log de la tâche, et la résolution des commandes est rétablie.
Par ailleurs, le job Actions `smoke` (build+test) dont l'échec était connu
depuis le lot 90 a ses trois causes corrigées dans la lignée (lots 91-93) —
mais le geste qui le prouvera, le re-run, n'était documenté nulle part :
aucune commande, aucune condition préalable vérifiable localement.

**La promotion suit la procédure du projet lui-même (GUIDE § 8).** La source
unique de version passe à `1.0.0` (`pyproject.toml`), le `CHANGELOG.md` gagne
l'entrée `[1.0.0] - 2026-11-14` (résumé des familles de lots 87-98, renvoi au
journal détaillé, mention de la validation de bout en bout), `make version`
régénère le fichier `VERSION` dérivé et `make version-check` reste vert
(pyproject ↔ CHANGELOG ↔ VERSION). Le tag annoté `v1.0.0` est posé sur le
commit du lot ; `v1.0.0-rc.1` reste en place, intouché — l'historique des
tags est append-only, comme le CHANGELOG. L'intro du CHANGELOG ne cite plus
un compte de lots (« 86 lignes ») qui vieillissait à chaque lot.

**Adaptation assumée de la garde lot 85.** La garde de version
(`tests/test_lot85_publication_1_0_0_rc1.py`) suit la version courante :
`VERSION = "1.0.0"` — la garde reste celle du lot 85, pointée sur la version
à publier, comme la garde sha256 du lot 15 suit la release officielle ; le
nom du fichier reste celui du lot qui a écrit la garde.

**Le re-run du CI devient un geste documenté (GUIDE § 7).** L'entrée « job
Actions smoke reste rouge » nomme les trois causes historiques corrigées
(91-93), les vérifications locales PRÉALABLES — toutes exécutables sans
docker : pytest, ruff, mypy, `py_compile`, cohérence Docker statique — puis
les commandes exactes (`gh run list --workflow ci --limit 5`, `gh run rerun
<id> --failed`, ou l'interface GitHub) et le rappel qui vaut pour tout
re-run : un re-run ne répare rien, si une cause est de retour le dépannage
précède. GUIDE § 8 généralise au passage son exemple de tag
(`git tag -a v<version>`) pour ne plus vieillir.

Tests : `tests/test_lot99_publication_1_0_0.py` (10). Reproduction :
`scripts/repro_lot99_publication_1_0_0.py` — 5 constats en lecture seule
(SOURCE, CHANGELOG, VERSION, GARDE, RERUN) : 5/5 AVANT sur prev_lot99 =
état lot 98, 0/5 APRÈS.

**Incidence vécue pendant la validation** : la non-régression a révélé le
repro 89 faussement rouge (2/3) sur l'état courant — le lot 90 avait réaligné
le test de sa garde (`test_lot89_cron_telegram.py`) mais oublié le repro :
la cadence `0 * * * *` était « sans cadence attendue » et le motif `if:
always()` du lot 89 ne peut plus être trouvé depuis que la condition est
`if: ${{ always() && … }}`. Garde réalignée au lot 99 : CRON-30 accepte la
cadence horaire avec sonde (l'abandon des `*/30` reste la preuve), TELE-FIN
recherche `always()` — 0/3 sur merged et prev_lot99, la preuve AVANT reste
intacte sur un arbre d'avant lot 89.

## Le test 127 du lot 97 devient hermétique (lot 100)

**Le constat.** `make test` sur l'image échoue : 1 failed, 2620 passed —
`test_service_127_nomme_le_path_de_lenfant` (lot 97) meurt en `TimeoutError`.
Le log du service dit tout : `[agent] opencode (cwd=…, timeout=5.0)` — la
commande a été LANCÉE, alors que le test repartait d'une prémisse :
« opencode n'existe pas sur le PATH de l'environnement de test ». Prémisse
fausse précisément sur les machines que le lot 97 réparait : l'image de test
installe opencode dans `/usr/local/bin`, et le lot 97 fait atteindre ce PATH
par l'enfant (c'est sa fonction). Le service trouvait donc le VRAI binaire
et le lançait (timeout 5 s côté service) pendant que le client du test
n'attend que 3 s — la suite tournait au rouge sur toute machine où opencode
existe, y compris l'image officielle, sur la première vraie exécution de
`make test` après la publication 1.0.0.

**La règle.** Un test bout en bout ne présume jamais l'ABSENCE d'un binaire
que le projet installe lui-même. Le filet cgroup — seule autre dépendance
environnementale de ce chemin — était déjà simulé par le conftest ; le PATH
du service restait le maillon non contrôlé. Le test contrôle désormais ce
PATH (un répertoire vide posé par `monkeypatch.setenv`) : l'absence du nom
est garantie sur toute machine, le 127 reste instantané, et l'assertion
renforcée vérifie que le message nomme EXACTEMENT ce PATH — le contrat
« le 127 nomme le PATH de l'enfant » est vérifié à la lettre. Aucun code
runtime touché : le comportement du service était correct (trouver et
lancer opencode sur le PATH de l'enfant EST le lot 97) ; seul le test
mentait sur son environnement.

Validation : l'échec a été reproduit AVANT correctif (un opencode dormeur
posé sur le PATH → même `TimeoutError` en 3,6 s) puis levé APRÈS (test vert
en 0,54 s avec opencode présent sur le PATH). Tests : lot 97 réaligné (19).
Reproduction : `scripts/repro_lot100_test_127_hermetique.py` — 5 constats en
lecture seule (TEST-PATH, TEST-NOMME, TEST-DOC, LOTS, README) : 5/5 AVANT
sur prev_lot100 = état lot 99, 0/5 APRÈS.

## Les paramètres du pipeline atteignent le workflow Actions (lot 101)

**Le constat (défaut 3, bloquant).** Le job `pipeline` de
`.github/workflows/pipeline.yml` n'exposait que les identifiants et le
projet (GITLAB_*, TELEGRAM_*, ALLOWED_AUTHORS, SECURITY_PROFILE,
GIT_DEFAULT_BRANCH, OPENCODE_AUTH_JSON). Sans `MODEL_DEV` / `MODEL_BRANCHE`
/ `MODEL_FIX`, le pipeline serait retombé sur le littéral
« glm-flash/glm-5.3-flash » de `config.py` — le fournisseur local de
l'opérateur, absent du runner — et chaque tâche serait partie en
`status::error`, sans que `--check-config` le voie (`MODEL_PROBE_ENABLED`
vaut false par défaut). De plus `RUN_BUDGET_TOTAL_SEC` valait 0 alors que
le job porte `timeout-minutes: 240` : GitHub aurait tué le runner en pleine
tâche, l'issue laissée en in_progress.

**La transmission.** Les paramètres se posent désormais en VARIABLES de
dépôt (`${{ vars.X || 'défaut' }}`) — JAMAIS des secrets, jamais une clé
d'API (les clés fournisseur restent dans `OPENCODE_AUTH_JSON`). Les replis
sont les défauts du code (config.py / .env.example) SAUF deux choix
explicites de CE workflow : `MODEL_PROBE_ENABLED=true` (échec tôt si le
modèle est inconnu) et `RUN_BUDGET_TOTAL_SEC=12000` — 200 min, sous les
240 min du runner : l'arrêt est propre, l'issue rendue, le log complet.
Les modèles sont à défaut VIDE (`MODEL_FIX` hérite de `MODEL_DEV`) ;
ECC_* et divers (`TASK_E2E_ENABLED`, `MR_DRAFT`, `PUBLISH_TEST_CHANGE_MODE`,
`LOG_LEVEL`) aux défauts du code. L'étape « Génère le .env » n'écrit une
ligne QUE si la valeur est non vide (fonction `ecrire()`) : une chaîne vide
écraserait des défauts du code (`int("")` lève une exception sur les
budgets ; `env_bool` sur vide rend le défaut au lieu du choix). Les
invariants de sécurité ne sont PAS exposés (STATE_DIR, TASKS_DIR,
LOG_BASE_URL, ALLOW_UNPROTECTED_PROC, SECRET_SCAN_*, ISSUE_PROVENANCE_CHECK,
EGRESS_*, PIPELINE_CGROUP_* — défauts sûrs inchangés).

**Le gardien.** `ALLOWED_AUTHORS` devient OBLIGATOIRE : le job lance du
code d'IA sur un runner — sans liste d'auteurs autorisés, toute issue
`status::todo` d'un compte quelconque déclencherait l'agent. Son absence
échoue au premier pas du job avec un `::error::` explicite ; le lancement
manuel avec `dry_run=true` reste permis (aucune action distante mutante).
Et **`MODEL_DEV` est obligatoire en pratique** : la règle est documentée
dans l'en-tête du workflow et dans le GUIDE (§ 4, « Variables de dépôt du
workflow pipeline »).

Tests : `tests/test_lot101_workflow_pipeline_env.py` (10 — garde de dérive :
toute variable de `env:` est documentée dans `.env.example` ET lue par le
code ; exécution réelle de l'étape extraite du YAML ; gardien exécuté ;
budget sous le timeout du runner ; invariants non exposés ; ordre des étapes). Les gardes de position des lots 89-90 sont réalignées (gardien → horodatage → sonde — l'intention intacte). Reproduction :
`scripts/repro_lot101_workflow_pipeline_env.py` — 5 constats (MODELES,
BUDGET, ECRITURE, GARDIEN, DOC) : 5/5 AVANT sur prev_lot101 = état lot 100,
0/5 APRÈS.

## La suite lit les workflows sans dépendance YAML tierce (lot 102)

**Le constat.** `make test` sur l'image de test (`docker run --rm
opencode-pipeline-test`) mourait À LA COLLECTE : « ImportError while
importing test module tests/test_lot101_workflow_pipeline_env.py —
ModuleNotFoundError: No module named 'yaml' » — 1 error, la suite entière
interrompue avant le premier test (mypy et node jamais atteints). Le lot
101 avait fait importer PyYAML à son test : un module tiers ABSENT de
requirements*.txt/lock (l'installation de l'image est épinglée
`--require-hashes`, aucun paquet yaml au contrat). L'atelier ne voyait
rien parce que son interpréteur avait PyYAML « par hasard » — la famille
exacte du défaut lot 100, en miroir : un test ne présuppose ni l'ABSENCE
d'un binaire que le projet installe (lot 100), ni la PRÉSENCE d'un module
que le projet n'installe pas (lot 102).

**Le correctif.** Le test lot 101 lit désormais le workflow avec un
lecteur minimal du sous-ensemble YAML employé, embarqué dans le module :
mappings, séquences d'items multi-clés, blocs scalaires `|` (lignes
internes verbatim — leurs `#` sont du shell, pas des commentaires YAML),
commentaires pleine ligne, scalaires nus ou quotés. Tout scalaire est
rendu en `str` — aucun piège YAML 1.1 (`on:` reste "on", `false` reste
"false") — et la conversion est explicite au point d'usage
(`int(job["timeout-minutes"])`). Toute construction hors sous-ensemble
(flux `[..]`/`{..}`, ancre/alias, tabulation, `clé:` sans valeur ni bloc,
indicateur autre que `|`, échappement quoté) lève : une dérive de
structure du workflow ne peut pas passer inaperçue. AUCUNE dépendance
n'est ajoutée — le « correctif par ajout de dépendance » est lui-même
bloqué par garde.

**Les gardes.** `tests/test_lot102_yaml_sans_dependance.py` (8) : aucun
`import yaml` dans tests/ (import/from/__import__, à toute profondeur) ;
PyYAML (tout paquet yaml*) interdit dans les manifests et lockfiles ;
tout module tiers importé par tests/ doit être déclaré dans requirements*
(pytest, requests — stdlib, fichiers projet et modules test_* admis) :
un import qui ne passe que par le hasard de l'atelier ne peut plus se
cacher ; refus bruyant du lecteur hors sous-ensemble (10 cas paramétrés) ;
cas couvert complet ; lecture du vrai workflow. Reproduction :
`scripts/repro_lot102_yaml_sans_dependance.py` — 5 constats (IMPORT-YAML,
IMPORT-ORPHELIN, PARSER-TIERS, LOTS, README) : 5/5 AVANT sur prev_lot102
= état lot 101, 0/5 APRÈS.

## La sonde GitLab lit la réponse de l'API (lot 103)

**Le constat (bloquant).** L'exécution de l'étape « Sonde GitLab »
(`id: sonde` de `.github/workflows/pipeline.yml`) avec un faux curl
renvoyant `[{"author":{"username":"bob"}}]` donnait `todo=false` — et ce
POUR TOUTE réponse. L'étape alimentait son filtre python par LE TUBE ET LE
HEREDOC À LA FOIS : `printf '%s' "$reponse" | … python3 - << 'PYSONDE'`.
Les deux visent l'entrée standard de python3 et le HEREDOC GAGNE (il porte
le script) : `json.load(sys.stdin)` relisait une entrée déjà consommée
(EOF immédiat) → « réponse GitLab illisible » → `todo=false` TOUJOURS.
Le cron horaire ne lançait donc JAMAIS le pipeline — ~1 min facturée par
heure, zéro issue traitée : exactement le scénario que la sonde devait
éviter. Le test du lot 90 ne vérifiait que le TEXTE de l'étape (chaînes
présentes dans le `run`), d'où un défaut passé inaperçu à chaque
validation.

**Le correctif (deux lignes, rien d'autre).** La réponse passe par
l'ENVIRONNEMENT du filtre — `todo=$(REPONSE="$reponse"
ALLOWED_AUTHORS="$ALLOWED_AUTHORS" python3 - << 'PYSONDE'` — et le filtre
lit `json.loads(os.environ.get("REPONSE", ""))`. Le jeton reste en en-tête
`PRIVATE-TOKEN`, jamais dans l'URL ni dans un argument.

**La preuve, en exécutant l'étape.** `tests/test_lot103_sonde_gitlab_stdin.py`
(9) extrait le `run` de l'étape par `id: sonde` avec le lecteur du lot 102
(`_lire_workflow`), pose un faux curl en tête de PATH (il journalise ses
arguments et sert le corps depuis un fichier — aucun réseau), exécute le
script avec `bash -e` et les variables du job (GITLAB_TOKEN,
GITLAB_TASKS_PROJECT, GITLAB_NAMESPACE, GITLAB_URL, ALLOWED_AUTHORS,
GITHUB_OUTPUT temporaire), puis compare la ligne `todo=` écrite dans
GITHUB_OUTPUT à l'attendu : auteur autorisé → `true` (LE cas que le défaut
tuait), auteur étranger → `false`, ALLOWED_AUTHORS vide → `true` (pas de
filtre : le pipeline reste l'autorité), liste `[]` → `false`,
`{"message":"401 Unauthorized"}` → `false`, corps illisible → `false`,
corps vide → `false`. Le jeton ne transite QUE par l'en-tête
`PRIVATE-TOKEN` — vérifié contre le JOURNAL des arguments du faux curl,
pas contre le texte de l'étape. Reproduction :
`scripts/repro_lot103_sonde_gitlab_stdin.py` — les 8 mêmes cas exécutés
pour de vrai sur l'arbre sondé (lecteur de l'arbre) : 2/8 AVANT sur
prev_lot103 = état lot 102 (les deux cas « true attendu » répondent
`false`), 0/8 APRÈS.

**Deux gardes rendues sincères sur le uid.** `test_replique_absorbe_
eaccs_comme_au_build` (lot 95) et `test_readiness_ecriture_refusee_nomme_
le_chown` (lot 97) dépendaient d'un `chmod 0o555` que ROOT contourne
(CAP_DAC_OVERRIDE) : le job `test` de `.github/workflows/ci.yml` tourne
dans le conteneur `python:3.12-slim` EN ROOT — les refus d'écriture
attendus n'ont pas lieu et la CI GitHub échouait (`make test` n'est pas
concerné : l'image de test tourne en node). Garde appliquée aux deux
tests — `@pytest.mark.skipif(os.geteuid() == 0, ...)` — même mécanique que
`tests/test_hardening.py` : le test reste intégral en utilisateur normal
et devient sans objet en root au lieu de mentir.

## make test sur l'image : bash est installé par Dockerfile.test (lot 104)

**Le constat.** `make test` sur l'image de test (`docker run --rm
opencode-pipeline-test`) échouait sur 12 tests : « FileNotFoundError:
[Errno 2] No such file or directory: 'bash' » (12 failed, 2645 passed,
2 skipped, `make: *** [test] Error 1`) — les 4 tests d'exécution du lot 101
et les 8 de la sonde du lot 103. L'image de test est Alpine
(node:24.16.0-alpine3.22, via l'image de prod) et Dockerfile.test
n'installait que make ; or les tests exécutent les vraies étapes du workflow
avec `bash -e` — GitHub les exécute avec bash, un autre shell ne serait pas
fidèle — et Alpine n'embarque que busybox sh. Même famille que les lots 100
et 102 : un test ne présuppose pas son environnement — ni l'ABSENCE d'un
binaire que le projet installe (lot 100), ni la PRÉSENCE d'un module que le
projet n'installe pas (lot 102), ni — nouveau — la DISPONIBILITÉ d'un
binaire que le contrat d'image n'assure pas.

**Pourquoi un lot séparé.** Le correctif du défaut 3 avait d'abord été
publié en queue du lot 103, APRÈS une première livraison du lot 103 portant
les défauts 1 et 2 — sous le MÊME nom de patch. L'opérateur qui avait
appliqué la première mouture voyait encore l'échec. Règle tirée de
l'incident : un artefact de livraison ne se remplace jamais sous le même
nom ; le lot 104 re-publie le correctif en lot propre, avec un patch nommé
distinctement (`lot104_image_test_bash.patch`) qui s'applique sur l'état
lot 103 (défauts 1+2).

**Le correctif, trois couches.** (1) Dockerfile.test :
`RUN apk add --no-cache make bash` — image de TEST uniquement ; l'image de
prod garde sa ligne apk EXACTE (la garde lot 93, réalignée, verrouille
toujours la ligne mot pour mot). (2) Le helper `_execute` du lot 101
échoue BRUYAMMENT si bash manque :
`pytest.fail("bash requis par ce test (apk add bash dans Dockerfile.test)")`
— PAS de skip silencieux, PAS de FileNotFoundError muet ; la sonde du
lot 103 réutilise ce même helper (une seule garde). (3) La garde de dérive
`tests/test_lot104_image_test_bash.py` (5) balaye `tests/*.py` en AST,
relève les binaires passés en premier élément d'une liste à
subprocess.run/Popen/check_output/call/check_call et exige chacun fourni
par l'image de test : base (node/npm/npx/sh et applets busybox) ∪
`apk add` des DEUX Dockerfiles (table paquet→binaires ; un paquet inconnu
de la table lève — la table s'étend consciemment, jamais silencieusement)
∪ outils npm (docker/npm-tools). Message de dérive :
« tests/X.py appelle <binaire> absent de l'image de test (leçon lots
100/102/104) ».

**La preuve, sans docker.** `scripts/repro_lot104_image_test_bash.py`
(5 constats, sans réseau ni sudo ni docker) : 3 structurels (IMAGE-BASH,
GARDE-EXECUTE, GARDE-DERIVE) et 2 preuves d'exécution réelle — pytest
ciblé sur les 12 tests du constat (lot 101 + sonde), dans un banc
hermétique dont le PATH est fidèle AU CONTRAT de l'arbre sondé (tous les
binaires de l'hôte SAUF bash si Dockerfile.test ne l'annonce pas ; avec
sinon — le bash vient du contrat, jamais du hasard de l'hôte) et dont le
repli `os.defpath` EST le banc (mini-plugin pytest embarqué : les tests
passent leur env SANS PATH, le fils retomberait sinon sur le
`:/bin:/usr/bin` de l'hôte, où bash existe). 5/5 AVANT sur prev_lot104 =
état lot 103 (12 failed FileNotFoundError muets — la traceback exacte de
l'opérateur), 0/5 APRÈS. Validation complète : pytest 2661 en utilisateur
normal (+3 skips assumés), 2658 en root simulé mécaniquement (6 skips,
0 échec), 2661 dans un venv neuf conforme au contrat (`--require-hashes`,
PyYAML absent), ruff All checks passed, mypy 0 erreur (54 fichiers),
node 194/194, repros 81 à 104 verts.

## make smoke sur machine lente : la sonde de permissions échauffe jusqu'à quatre tentatives (lot 105)

**Constat opérateur réel** : `make smoke` échoue sur une machine hôte lente —
la sonde « refus appliqués par opencode (repo sans config) » dépasse 90 s deux
fois (« ⏳ … (tentative 1/2) », puis « ❌ … non vérifiable — (tentative 2/2) —
le réessai après échauffement a aussi expiré : opencode ne répond pas dans les
délais ») et condamne le smoke, ALORS QUE la sonde suivante (« refus maintenus
malgré un opencode.json hostile ») répond. Un opencode sain mais froid au
point de dépasser 2 × 90 s était condamné « non vérifiable » : le réchauffement
effectif finit par aboutir (chaque appel expiré écrit déjà une partie de
l'initialisation sur disque — dossier de données, plugin ECC), il avait
simplement besoin de plus de deux délais. Le lot 91 n'avait prévu qu'un
réessai (deux tentatives, calibrées sur un runner Actions) et le lot 94 ne
couvre que le froid persisté (tmpfs /home/node), pas la lenteur brute du
premier lancement sur une machine chargée. (De cause à effet, l'opérateur a retrouvé un `.env`
manquant côté build et le smoke repasse avec lui — mais l'effet observé, un
opencode qui finit par répondre condamné après deux délais, est une faiblesse
propre de la sonde : quelle que soit la cause de la lenteur, elle ne doit pas
condamner un réchauffement en cours.)

**Correctif** : `agent_permissions._probe` boucle désormais
`range(1, _ESSAIS_SONDE + 1)` avec `_ESSAIS_SONDE = 4` — les trois premières
tentatives échauffent, la quatrième mesure. Chaque appel expiré avant le
dernier imprime son échauffement (« tentative k/4 — le premier lancement
complet d'opencode sert d'échauffement, nouvel essai ») : l'opérateur voit le
réchauffement avancer au lieu d'un silence de plusieurs minutes. Le diagnostic
final nomme le contrat (« opencode ne répond pas dans les délais (4 tentatives
de 90 s : chaque appel expiré a servi d'échauffement au suivant, le dernier
mesure) »). La nature du verdict NE CHANGE PAS : un opencode muet après
4 × 90 s reste « non vérifiable » (échec fermé lot 81) et un échec rapide
(code != 0) reste immédiat — un seul appel par sonde, aucune boucle dessus.

**Preuves** : tests/test_lot105_sonde_echauffement_etendu.py (6 tests, faux
opencode réimporté du lot 91 : chaud au 3e appel = le constat opérateur exact
avec les DEUX sondes passantes et 4 appels au total ; chaud au 4e appel =
borne du contrat ; muet après 4 tentatives = échec fermé maintenu avec le
nouveau diagnostic ; chaque échauffement imprimé ; échec code 1 immédiat ;
verrous structurels `_ESSAIS_SONDE == 4`, délai par défaut 90 s, boucle). La
garde du lot 91 est réalignée (tentative 4/4, huit appels, DODO 1 s) et
continue de verrouiller. scripts/repro_lot105_sonde_echauffement.py (5
constats : CHAUD-3E-APPEL, CHAUD-4E-APPEL, TENTATIVES-CITEES,
DUREE-ANNONCEE, ECHAUFF-MSG-ETENDU) — 5/5 AVANT sur prev_lot105 = état lot
104 (git archive 927d6fd : le message « tentative 2/2 — le réessai après
échauffement a aussi expiré » de l'opérateur reproduit à l'identique), 0/5
APRÈS. Validation : pytest 2667 passés (+3 skips assumés), ruff All checks
passed, mypy 0 erreur (54 fichiers), node 194/194, repros 81 à 105 verts.

## CI GitHub : le job smoke construit avec le cache GHA et nomme ses échecs (lot 106)

**Constat (chantier ouvert depuis les lots 90-99)** : le runner Actions ne
garde AUCUN cache de couches Docker — le job `smoke` de `.github/workflows/ci.yml`
reconstruisait l'image ~2,5 Go à CHAQUE push/PR (~10-15 min), en rejaouant
TOUS les téléchargements froids (apk, npm ci des 81 archives, pip, ECC,
gitleaks) : un accident réseau d'une seconde rendait le job rouge (la classe
exacte que le lot 92 a fermée côté local pour gitleaks), et le re-run
repartait de zéro. Et quand le job tombait, il ne disait RIEN de sa cause
(espace disque ? builder ? réseau ?) — le classique « no space left on
device » ne se lisait nulle part.

**Correctif (deux mécanismes, aucun masquage)** :

- **Le build passe par le cache GitHub Actions** (chantier du lot 90
  exécuté) : le Makefile paramétrise la COMMANDE de build (`BUILD_COMMAND`,
  défaut INCHANGÉ — `DOCKER_BUILDKIT=1 docker build --progress=plain`, tout
  l'usage local se comporte exactement comme avant) et le job smoke y branche
  un builder buildx en driver docker-container (`opencode-ci` — le driver
  docker par défaut ne sait NI lire NI exporter le cache `type=gha`) avec
  `--cache-from type=gha`, `--cache-to type=gha,mode=max,ignore-error=true`
  puis `--load` (l'image construite DANS le builder conteneur doit rejoindre
  le démon pour le docker run durci). `BUILD_ARGS` et `-t` restent ajoutés
  par la recette `build:` elle-même : l'appelant CI ne réécrit que la
  commande, pas le mécanisme. Premier run après le lot : froid, il ÉCRIT le
  cache ; les suivis rejouent les couches (~2-4 min au lieu de ~10-15). Un
  incident d'écriture du cache (quota, éviction) ne rend pas un build réussi
  rouge (`ignore-error`) — l'image construite et le smoke test restent
  l'autorité. Le job `pipeline` (pipeline.yml) garde son build froid : la
  sonde horaire du lot 90 évite déjà l'essentiel des constructions et ce
  chemin de production ne doit pas dépendre du service de cache.
- **Une étape finale `if: always()` nomme l'état** : `df -h /` (« no space
  left on device » se lit ici), `docker system df`, `docker buildx ls` —
  chaque ligne tolérante (`|| true`) pour ne jamais rendre rouge un run
  vert, aucun masquage : le job reste rouge, le diagnostic s'ajoute.

**Geste opérateur** : pousser main — le PREMIER run après ce lot est froid
et écrit le cache, les suivants sont rapides. Rappel GUIDE § 7 : un re-run
(`gh run rerun --failed`) rejoue le COMMIT du run d'origine — re-runer un
vieux run ne porte jamais les lots publiés depuis.

**Preuves** : tests/test_lot106_actions_smoke_cache.py (10 tests, motifs de
texte — pas d'import yaml, pattern lot 88 ; `make -n` prouve que la
BUILD_COMMAND du CI traverse le prérequis `build:` avec `BUILD_ARGS` et `-t`
ajoutés par la recette). scripts/repro_lot106_actions_smoke_cache.py (5
constats : BUILD-FIGE, CI-SANS-CACHE, CI-SANS-BUILDER, CI-SANS-DIAGNOSTIC,
GESTE-RERUN-MUET) — 5/5 AVANT sur l'état lot 105, 0/5 APRÈS.

## CI GitHub : le job pytest saute sans make — l'audit lot 87 reste fail-closed (lot 107)

**Constat (run GitHub Actions, capture opérateur)** : le job « pytest (logique
métier) » tombait rouge sur UN test —
`tests/test_lot87_fichiers_release.py::test_repro_lot87_vert_sur_etat_courant`
(`assert "0/3" in proc.stdout` raté, « DÉFAUT PKG-04c : make indisponible :
divergence VERSION invérifiable », « 1/3 défauts prouvés : PKG-04c ») —
alors que le job « smoke (image réelle durcie) » était vert. Cause : le job
test tourne dans `python:3.12-slim` (digest pinné) où SEUL `git` est
installé — PAS `make`, par doctrine (le job test valide la logique métier
avec mocks ; `make` est garanti dans l'image de test, lots 93/104, que le
job smoke exécute). Les trois tests make-dépendants du module lot 87
appelaient la garde `_make_disponible()` (skip documenté, pattern lot 85) ;
le quatrième — qui dépend de make INDIRECTEMENT (le repro qu'il lance
fail-close sans make) — l'avait oubliée. Le défaut dormait depuis le lot 87
et n'a éclaté qu'au premier run réellement sans make.

**Correctif (le TEST, jamais l'OUTIL)** : le test repro appelle désormais
`_make_disponible()` en tête — même garde, même message que ses trois sœurs
(« make absent de l'environnement (présent dans l'image de test) »). Sur le
job slim il SAUTE ; dans l'image de test (job smoke) il tourne POUR DE VRAI,
make compris, comme toute la suite. Le repro lot 87 reste LUI INTACT : pour
un audit, « invérifiable » n'est pas un blanc d'excuse — sans make, PKG-04c
compte toujours comme défaut prouvé (échec fermé, moule lot 81) ; cette
sémantique est désormais VERROUILLÉE par un test de comportement pour
interdire toute « réparation » fail-open. Un balayage AST du module lot 87
interdit la récidive : tout test dépendant de make — directement ou via un
sous-processus fail-close — doit porter la garde en première instruction.

**Preuves** : tests/test_lot107_garde_make_job_ci.py (4 tests : structure de
la garde, balayage anti-récidive, verrou fail-closed sur un PATH hermétique
sans make, skip comportemental reproduisant le job slim).
scripts/repro_lot107_garde_make_job_ci.py (5 constats : GARDE-REPRO-ABSENTE,
CI-REPRODUIT, BALAYAGE-CLASSE, VERROU-FAILCLOSE, DOC-MUETTE) — 5/5 AVANT sur
l'état lot 106, 0/5 APRÈS.

**Geste opérateur** : aucun — pousser main, le job « pytest (logique
métier) » repasse (le test bascule de « failed » à « skipped », comme ses
trois sœurs depuis le lot 85).

## CI GitHub : le cache GHA reçoit ses variables ; la sonde GitLab avale les gros corps (lot 108)

**Constat 1 (cache GHA inopérant malgré le lot 106)** : l'étape de build du
job `smoke` lance `docker buildx build --cache-from type=gha --cache-to
type=gha,...` dans une étape `run`. Or le backend gha lit son jeton et son
URL dans `ACTIONS_RUNTIME_TOKEN` et `ACTIONS_RESULTS_URL` (repli
`ACTIONS_CACHE_URL`) — des variables que le runner GitHub n'expose qu'aux
actions JavaScript, JAMAIS aux étapes `run` (la doc Docker le dit
explicitement : les variables doivent être exposées à la main quand on
invoque buildx depuis une étape en ligne). Sans elles, le cache est
inopérant — et `ignore-error=true` masque l'échec d'écriture : le job reste
vert et aucun gain n'apparaît. Les tests du lot 106 ne lisaient que le
TEXTE de la commande : ils ne voyaient pas ce défaut.

**Correctif 1** : dans le job `smoke` uniquement, AVANT le build, une étape
(action officielle `actions/github-script`, épinglée de la même façon que
`actions/checkout@v4` — aucune action tierce) exporte les trois variables
vers `GITHUB_ENV` — pour chacune, seulement si elle est non vide. Le jeton
de cache est MASQUÉ (`core.setSecret`) AVANT son export : GitHub biffe toute
fuite accidentelle de sa valeur dans les logs. Ces variables de cache ne
sont exportées QUE dans ce job `smoke` (pipeline.yml — build froid assumé —
et le job test — aucun docker — n'en ont pas besoin). L'étape « Diagnostic
final » (`if: always()`) est étendue : deux lignes tolérantes (`|| true`)
affichent « présent » ou « absent » pour le jeton et l'URL, sans jamais
écrire leur valeur. pipeline.yml et le job `test` : inchangés.

**Constat 2 (sonde et gros corps, reproduit en exécutant l'étape réelle)**
: la réponse GitLab passait au filtre python par variable d'environnement
(`REPONSE="$reponse"`) — plafonnée à 131 072 octets à l'exec. Au-delà :
« python3: Argument list too long », l'étape sort en erreur sous `bash -e`,
le job horaire devient rouge et ne lance rien. Mesures : 85 Ko → true,
155 Ko → ÉCHEC, 305 Ko → ÉCHEC (100 issues avec descriptions complètes,
`per_page=100`).

**Correctif 2 (minimal)** : la réponse est écrite dans un fichier
temporaire par le builtin `printf '%s'` (un builtin n'est pas soumis au
plafond d'exec), créé par `mktemp` en droits 600 et supprimé par
`trap 'rm -f "$fichier"' EXIT` ; seul le CHEMIN passe au filtre
(`REPONSE_FICHIER`), qui lit ce fichier — fichier absent ou illisible →
todo=false (échec fermé). Rester identique : le heredoc seul sur le stdin
du filtre, le jeton uniquement dans l'en-tête `PRIVATE-TOKEN`, « erreur
d'API → run sauté », les sept cas lot 103, et le faux curl des tests
inchangé (le correctif ne change pas la façon dont curl rend le corps). La
garde de dérive suit : `REPONSE_FICHIER` remplace `REPONSE` dans
`_TECHNICAL_VARS` (tests/test_env_drift.py).

**Preuves** : tests/test_lot108_cache_gha_env_sonde_gros_corps.py (15 :
bloc d'export avant le build avec les trois variables, setSecret AVANT
exportVariable, action officielle épinglée et aucune tierce, export absent
de pipeline.yml et du job test, diagnostic « présent »/« absent » sans
jamais la valeur, invariants lot 106 inchangés, GUIDE § 7, sonde par
mktemp/trap/printf/REPONSE_FICHIER, garde env_drift, exécution réelle
~150 Ko autorisé → true, ~300 Ko étranger → false, ~300 Ko illisible →
false avec étape vivante, aucun fichier temporaire résiduel, jeton en
en-tête seul sur un gros corps, sept cas lot 103 relancés, chaîne doc).
scripts/repro_lot108_cache_gha_env_sonde_gros_corps.py (5 constats :
CACHE-ENV-ABSENT, JETON-NON-MASQUE, DIAGNOSTIC-MUET, GROS-CORPS-150K,
GROS-CORPS-300K — exécutés pour de vrai) — 5/5 AVANT sur l'état lot 107,
0/5 APRÈS.

**LIMITE HONNÊTE du correctif 1** : l'efficacité réelle du cache ne se
prouve pas hors GitHub — tout ce qui est testable ici, c'est que les
variables atteignent le build (export, ordre, masquage, diagnostic sans
valeur). La preuve côté opérateur est la présence de couches « CACHED »
dans le log du build au DEUXIÈME run du job `smoke` (le premier run après
le lot reste froid : il ÉCRIT le cache).

**Geste opérateur** : aucun réglage — pousser main ; au premier run le
cache se remplit, aux suivis chercher « CACHED » dans le log du build. Si
le job horaire a jamais rougi sur « Argument list too long », il repasse :
la sonde avale désormais les réponses jusqu'à 100 issues complètes.

## Passe d'audit : la sonde applique le filtre d'auteurs du pipeline (lot 109)

**Constat (passe d'audit sur l'état lot 108)** : l'étape « Sonde GitLab »
(`id: sonde`) appliquait `ALLOWED_AUTHORS` avec SA propre sémantique —
comparaison exacte de la chaîne `author.username` avec les entrées de la
variable — plus restrictive que l'autorité aval que le lot 90 promettait
(« filtre auteurs appliqué comme en aval »). Le code que le pipeline
applique vraiment (`filter_allowed_tasks` → `issue_trust.parse_allowlist`
+ `is_allowed_user`, sur la liste produite par `config._parse_csv`) tolère
trois formes que le filtre de la sonde rejetait : la CASSE (les noms
d'utilisateur GitLab ne sont pas sensibles à la casse — « Bob » et « bob »
sont le même compte), le préfixe `@` (retiré par `parse_allowlist`) et la
forme `id:<n>` du lot 17 (l'ID numérique survit au renommage du compte ;
appariée sur `author.id`). Sur un tel écart la sonde répond `todo=false` à
CHAQUE heure : le run horaire est sauté en PERMANENCE — job vert, ~1 min
facturée, Telegram silencieux par design sur run sauté — et la propriété
de poller « l'heure suivante rattrape » est fausse : une divergence
permanente ne se rattrape jamais. Famille exacte du défaut lot 103 (la
sonde ne lançait jamais le pipeline), passée inaperçue pour la même raison :
les tests lot 90/103 n'avaient exercé que la forme minuscule-sans-@-sans-id,
et le test lot 90 figeait la LIGNE du filtre sans jamais vérifier sa
sémantique. La même passe relève un écart documentaire : les cartes
`.github/workflows/` de AGENTS.md s'étaient arrêtées au lot 107 (le lot
108 n'y figure pas).

**Correctif** : le filtre heredoc de la sonde devient un miroir fidèle de
`issue_trust` — mêmes opérations, même ordre : entrées `strip()` +
minuscules, détection `id:` sur l'entrée minuscule, `lstrip("@")`, puis
appariement à la `is_allowed_user` (ID entier non booléen d'abord, nom en
minuscules ensuite). `ALLOWED_AUTHORS` vide → pas de filtre (contrat lot
103 inchangé). Le commentaire de l'étape nomme l'autorité et la raison.
Le verrouillage est structurel : `tests/test_lot109_sonde_filtre_auteurs.py`
exécute POUR DE VRAI l'étape (faux curl en tête de PATH, `bash -e`, moule
lot 103) ET l'autorité `issue_trust` réelle (le module du dépôt, via la
chaîne exacte `config._parse_csv` → `parse_allowlist` → `is_allowed_user`)
sur les MÊMES cas — dix cas de parité dont les trois que l'ancien filtre
ratait, l'étranger restant dehors, le cas sans auteur, le contrat
`ALLOWED_AUTHORS` vide — et asserte leur ÉGALITÉ : toute divergence
future casse le test, pas des heures de production. Le test lot 90 qui
figeait l'ancienne ligne est adapté (il exige désormais les markers du
miroir et interdit l'ancienne ligne) ; les sept cas du contrat lot 103
sont vérifiés intacts.

**Preuves** : `scripts/repro_lot109_sonde_filtre_auteurs.py` (5 constats :
FILTRE-CASSE, FILTRE-AROBASE, FILTRE-ID — exécutés pour de vrai contre la
sémantique aval de l'arbre sondé, GARDE-PARITE-ABSENTE, CARTE-108-ABSENTE)
— 5/5 AVANT sur l'état lot 108 (git archive), 0/5 APRÈS.

**Geste opérateur** : aucun réglage — si `ALLOWED_AUTHORS` ne contenait
que des formes que la sonde rejetait (casse, `@`, `id:`), le job horaire
redevient fonctionnel au prochain cron ; les issues restées status::todo
partent à la première heure utile (le verrou et l'idempotence rendent le
rattrapage sans risque). Limite inchangée : la sonde reste une
optimisation de coût SANS contrôle de provenance lot 17 (l'historique
d'étiquettes et de notes coûterait des appels d'API à chaque heure) — le
pipeline reste l'autorité.

## Le job pipeline clone les repos avant le précontrôle (lot 110)

**Constat (précontrôle KO sur GitHub — signalé sur l'état lot 108, re-signalé par l'opérateur sur l'état lot 109 : l'amorce de correctif développée au premier constat n'avait jamais été publiée)** : l'étape « Précontrôle
(--check-config dans le réseau filtré) » du job `pipeline` échoue sur GitHub.
Cause racine : sur un runner neuf, `./data` (monté sur `/data`) est VIDE après
le checkout — et le pipeline NE CLONE JAMAIS les repos lui-même (contrat
documenté : « il ne réécrit pas `.git/config` et ne reclone pas vos repos » ;
au run, repos absents = issue `missing_repos`, échec fermé). Le check
CRITIQUE « Repos présents dans DATA_DIR » de `--check-config` échoue donc
TOUJOURS : `❌ Repos présents dans DATA_DIR — manquant(s) : [...]`. Le
commentaire d'origine du workflow (« Les repos GitLab gérés sont clonés par
le pipeline lui-même ») était une prémisse fausse dormie depuis le lot 88 —
masquée jusqu'ici par la sonde morte sur les gros corps (le run
n'atteignait plus le précontrôle ; le lot 108 l'a réparée et le défaut est
apparu). Aggravant : sans `mkdir` préalable, docker aurait créé `data/` en
`root:root` au montage et le conteneur (`USER node`, uid 1000) n'aurait pu
RIEN écrire — sonde du check-config comprise.

**Correctif (l'infrastructure du workflow, le pipeline reste INTACT)** : une
étape « Clone les repos dans data/ (le pipeline ne clone JAMAIS lui-même) »
juste après l'auth opencode et AVANT le build comme le précontrôle (un
`GITLAB_REPOS` faux échoue en secondes au lieu de payer ~10-15 min de build).
Cloner, c'est LE GESTE DE L'OPÉRATEUR (il clone à la main dans `./data` sur
sa machine) : c'est ici l'infrastructure de confiance du workflow qui
l'exécute pour lui, avec le MÊME mécanisme que `git_ops._git_auth_env` — le
jeton ne transite NI dans l'URL NI dans un argument (un argv est lisible via
`/proc/<pid>/cmdline`) : il vit dans `PIPELINE_GIT_TOKEN` (environnement du
process git) et n'atteint git que par un credential helper éphémère injecté
par `GIT_CONFIG_*` (git >= 2.31, sans fichier sur disque) ; les helpers déjà
configurés sont vidés d'abord. `mkdir -p data` précède tout `docker compose`
et `chown -R 1000:1000` aligne le dossier sur l'uid du conteneur.
`GITLAB_REPOS` est au format `nom:type[:branche]` : seule la partie avant
« : » nomme le dépôt ; les espaces internes sont refusées (le `quote()` fin
de `repo_url` est remplacé par un refus franc). Déjà cloné = ignoré (le
pipeline ne reclone pas). Un nom invalide ou un clone raté = `::error::` +
exit 1 (échec fermé). Le commentaire SÉCURITÉ du workflow est réécrit (plus
de prémisse fausse) et `PIPELINE_GIT_TOKEN` rejoint `_TECHNICAL_VARS`
(tests/test_env_drift.py).

**Preuves** : tests/test_lot110_clone_repos_runner.py (14 : unicité et
position de l'étape, mécanisme jeton miroir de git_ops, token uniquement
dans le préfixe `PIPELINE_GIT_TOKEN`, mkdir/chown uid 1000, idempotence,
échec fermé, gardes d'entrées, prémisse corrigée, invariant « le code ne
clone jamais » + `missing_repos` intact, garde env_drift, chaîne doc ;
EXÉCUTIONS RÉELLES : le précontrôle sur env runner neuf → `❌ Repos
présents dans DATA_DIR` + exit 1 puis ligne verte avec le résultat du clone,
et l'étape de clone exécutée pour de vrai sur remotes git locaux — faux sudo
journalisant — avec idempotence, refus de traversée `../sneaky` sans rien
créer hors `data/`, et chasse à la fuite : le jeton n'apparaît nulle part
dans la sortie d'un clone raté). scripts/repro_lot110_clone_repos_runner.py
(5 constats : PREMISE-CLONE-MENTEUR, PRECONTRÔLE-KO-RUNNER-NEUF,
DATADIR-ROOT, RUN-AVAL-MISSING-REPOS, DOC-GUIDE-MUETTE) — 5/5 AVANT sur
l'état lot 109, 0/5 APRÈS.

**Geste opérateur** : aucun réglage nouveau — GITLAB_REPOS, GITLAB_NAMESPACE,
GITLAB_URL et GITLAB_TOKEN sont déjà ceux du job. Pousser main : au prochain
run réel (issue status::todo ou dispatch), l'étape clone les repos dans
`data/`, le précontrôle les trouve, et le run suit — sur la machine locale,
RIEN ne change (le clone à la main reste le geste, le pipeline ne reclone
toujours pas).

## La suite de tests ne condamne plus un contrat avec un sommeil étranger au projet (lot 111)

**Constat (run GitHub Actions, job « pytest (logique métier) »)** :
`FAILED tests/test_lot69_fallback_modeles.py::
test_12_sans_fallback_comportement_strictement_inchange — At index 0 diff:
0.001 != 5.0` (1 failed, 2708 passed, 21 skipped, 37 subtests passed). Le
test vérifie le comportement SANS fallback : un échec transitoire est rejoué
sur le MÊME modèle après l'attente `retry_wait` historique (5.0 s par défaut)
— il capture les attentes en remplaçant `time.sleep` par un enregistreur.
Or `time.sleep` est un attribut de module GLOBAL : la capture historique
(`sommeils.append`) enregistrait les sommeils de TOUT le process, y compris
ceux d'un thread tertiaire (dépendance, infrastructure) qui passerait par là
pendant la fenêtre du test. Sur le runner CI, un sommeil parasite de 0.001 s
s'est intercalé AVANT l'attente attendue (5.0) et le contrat du lot 69 a été
condamné alors qu'aucun code du projet n'avait changé. La preuve d'innocence
est complète : code du dépôt et zip opérateur identiques bit à bit ; AUCUN
`0.001` nulle part dans le dépôt ; `requirements-dev.lock` n'installe QUE
pytest 9.0.3 + requests/dotenv/mypy/ruff (aucun `time.sleep` dans pytest,
pluggy ou leurs dépendances) ; la suite complète locale est VERTE en 9.0.2
comme en 9.0.3 (2727 passed). Le défaut n'est pas reproductible hors CI —
c'est exactement la classe « la suite trébuche sans défaut du code », dont le
flaky `test_agent_limits` (fenêtre 0.08 s, prouvé sur l'état lot 109 pur)
est l'autre membre connu.

**Correctif (tests seuls, code de production INTACT)** :
`sans_sommeils` filtre par pile d'appel — seuls les sommeils demandés par le
code du paquet `opencode_pipeline` sont comptés. Le filtre ne MASQUE rien :
un sommeil demandé par `opencode_runner` reste compté exactement comme avant
(test_12 vérifie toujours `[5.0]`) ; un sommeil demandé par un thread
tertiaire est ignoré ET nommé sur la sortie du test avec sa pile d'appel
(pytest n'affiche la sortie que du test en échec : silence en vert,
diagnostic complet en rouge — si un jour le parasite venait du paquet
lui-même, le log CI donnerait son appelant). Nouveau test_13 : le constat CI
exact (thread tertiaire qui dort 0.001 s) ne fait plus échouer la capture et
le contrat reste armé (`[5.0]`). Même lot, même classe : la fenêtre du flaky
CI connu `test_agent_limits::test_real_child_timeout_then_another_command`
passe de 0.08 s à 0.5 s — le contrat testé (timeout RÉEL sur un vrai enfant,
sortie partielle récupérée, reprise sur une commande suivante) est intact ;
l'ancien 0.08 s exigeait que fork+exec+import de python tienne en 80 ms, ce
qu'un runner chargé ne garantit pas.

**Geste opérateur** : pousser main — le prochain run du job « pytest
(logique métier) » est vert sans toucher au code de production ni à la
configuration. Si un jour un échec de capture revient, la sortie du test
échoué contient désormais les lignes `[lot111] sommeil ignoré (...) — pile :
...` : l'appelant du parasite y est nommé.

## L'attach cgroup est prouvé, pas supposé (lot 112)

**Constat (runner GitHub, premier cycle réel)** : la première commande de
l'agent atteint le lancement puis échoue à 0,0 s —
`CgroupRequiredError: attach cgroup impossible`, `exit_code=126`. Le
sous-groupe était pourtant bien créé (`mkdir` OK) : c'est l'écriture du pid
dans `cgroup.procs` qui est refusée (`EACCES`, `Permission denied`). La
cause est structurelle : le conteneur du pipeline vit dans le scope cgroup
du démon Docker (ex. `/system.slice/docker-<id>.scope`), HORS du sous-arbre
délégué monté comme `/sys/fs/cgroup` ; cgroup v2 exige l'écriture sur
`cgroup.procs` de l'ancêtre commun source/destination — ici la racine
cgroup, propriété de root. Le `chown 1000:1000` du sous-arbre ne suffit donc
pas, et deux angles morts l'avaient laissée passer : `attach()`
journalisait en DEBUG (invisible dans les logs du run) et `readiness()`
ne sondait qu'un `mkdir`/`rmdir` — un faux « filet opérationnel » — pendant
que le précontrôle mono-conteneur ne vérifiait le cgroup nulle part.

**Correctif (l'invariant est intact : confinement obligatoire, échec
fermé, `PIPELINE_CGROUP_REQUIRED=true` par défaut, aucun opt-out
silencieux)** :
- **Diagnostic visible** : `attach()` journalise l'échec en WARNING (chemin,
  pid, errno/strerror) et mémorise la cause ; `CgroupRequiredError` la porte
  dans son message — « attach cgroup impossible (PermissionError: [Errno 13]
  Permission denied) : ... le processus du pipeline doit RÉSIDER dans le
  sous-arbre cgroup délégué (cgroup_parent... make cgroup-setup...) ».
- **Précontrôle honnête** : `readiness()` fait un VRAI attach — un enfant
  jetable (lancé dans sa propre session) est attaché au sous-groupe par le
  MÊME code qu'une exécution réelle, puis tué, récupéré et le sous-groupe
  supprimé, sans rien laisser derrière soi, y compris en cas d'échec partiel.
  Le précontrôle mono-conteneur gagne le check critique
  `check_cgroup_filet` (dans `run_all_checks`, donc `--check-config`) :
  l'échec apparaît AVANT de toucher au statut d'une issue, et `/health`
  (contrat v3) reflète la même sonde.
- **Délégation correcte** : les deux compose font vivre le conteneur DANS
  le sous-arbre délégué — `cgroup_parent: opencode-agent.slice` +
  montage `CGROUP_DELEGUE=/sys/fs/cgroup/opencode-agent.slice` (le MÊME
  sous-arbre). L'ancêtre commun d'un attach devient le sous-arbre chowné
  1000 : l'écriture de migration est permise. Le nom `.slice` est valable
  pour les DEUX pilotes : avec le pilote systemd (défaut sur GitHub Actions —
  vérifier `docker info --format '{{.CgroupDriver}} {{.CgroupVersion}}'`), le
  parent DOIT être un nom de slice (systemd crée la slice à la demande) ;
  avec le pilote cgroupfs, c'est un simple répertoire sous la racine.
  `make cgroup-setup` active aussi les contrôleurs dans le sous-arbre
  (`cgroup.subtree_control`), pas seulement à la racine (la distribution ne
  descend que d'un niveau par génération) — la règle « pas de processus dans
  un groupe interne » est respectée (processus dans les feuilles seulement :
  scope du conteneur et sous-groupes de run).
- **Preuve dans le workflow** : une étape « Preuve de l'attach cgroup réel »
  (après le build, avant le run) exécute la MÊME sonde dans les conditions
  EXACTES du conteneur (même image, même service compose : `cgroup_parent` et
  montage inclus) et échoue en `::error::` si le filet ne peut pas être posé.
  `PIPELINE_CGROUP_REQUIRED=false` n'est jamais posé.
- **Tests** : hermétiques (racine cgroup factice en répertoire temporaire —
  aucune dépendance à root ni à un cgroup réel) : EACCES simulé → WARNING +
  cause dans `CgroupRequiredError` + enfant tué + groupe nettoyé ;
  `readiness()` KO quand le mkdir réussit mais l'attach est refusé, OK quand
  tout passe, zéro résidu dans les deux cas ; garde statique de
  l'infrastructure (compose, workflow, Makefile). Repro opérateur :
  `scripts/repro_lot112_attach_preuve.py` (5 constats — ATTACH-MUET /
  CAUSE-PERDUE / SONDE-COMPROMISE / PRÉCONTRÔLE-AVEUGLE /
  DÉLÉGATION-HORS-ARBRE — 5/5 sur l'état lot 111, 0/5 après).

**Geste opérateur** : appliquer le patch ou le zip, puis sur le runner il ne
reste RIEN à faire (le workflow prépare le sous-arbre `.slice`, contrôleurs
aux deux niveaux, et prouve l'attach avant le run). En machine hôte déjà
déployée : relancer `make cgroup-setup` (crée `opencode-agent.slice`,
contrôleurs racine + sous-arbre, chown 1000) — si vous aviez posé
`CGROUP_DELEGUE=/sys/fs/cgroup/opencode-agent` dans `.env`/`.env.agent`,
alignez-le sur `/sys/fs/cgroup/opencode-agent.slice` (ou `CGROUP_PARENT`).
Vérification : `make check-agent RUNTIME=v1` doit afficher « attach vérifié ... filet
opérationnel ».

## Le placement du conteneur dans le sous-arbre est prouvé, pas présumé (lot 113)

**Constat (runner GitHub, deuxième cycle réel)** : l'étape de preuve du lot 112
a fait EXACTEMENT son métier — elle a fermé le run AVANT de toucher à une issue
— mais sur un défaut différent du premier : « attach refusé sous
/sys/fs/cgroup (PermissionError: [Errno 13] Permission denied) : créer le
sous-groupe réussit mais le noyau refuse d'y déplacer un pid ». Or le montage
pointait le bon sous-arbre chowné 1000 (le mkdir le prouvait) et
`cgroup_parent: opencode-agent.slice` était déclaré. Doc noyau (cgroup-v2,
« Delegation Containment ») : pour migrer un pid, l'écrivain doit avoir
l'écriture sur `cgroup.procs` de la DESTINATION et de l'ANCIÊTRE COMMUN
source/destination ; une restriction d'espace de noms donne ENOENT (et
`cgroup: host` était appliqué — preuve par l'errno). Conclusion : l'ancêtre
commun vu par le noyau était ENCORE la racine root — le scope du conteneur de
sonde n'était PAS dans le sous-arbre : `cgroup_parent` n'avait pas pris effet
pour ce conteneur, et rien dans le lot 112 ne le VÉRIFIAIT (ni l'alignement
résolu par compose, ni le placement réel, ni un filet si le moteur ignore la
déclaration).

**Correctif (l'invariant est intact : confinement obligatoire, échec fermé,
`PIPELINE_CGROUP_REQUIRED=true` par défaut, aucun opt-out silencieux)** :
- **Le démon place lui-même les conteneurs** : l'étape de préparation écrit
  `cgroup-parent: opencode-agent.slice` dans `/etc/docker/daemon.json` (fusion
  JSON stdlib, sans écraser les clés existantes) puis redémarre docker — TOUS
  les conteneurs (sonde, run réel, agent, proxy) naissent DANS le sous-arbre
  délégué, indépendamment du support de `cgroup_parent` par compose ; l'état
  cgroup (slice, contrôleurs, chown) survit au redémarrage, et ce pas du job
  n'a encore ni conteneur ni image en cours.
- **Matérialisation puis re-chown** : `systemctl start opencode-agent.slice`
  matérialise la slice AVANT le chown final — si systemd retouche la slice au
  premier scope créé dedans, l'état vu par l'attach reste garanti 1000:1000.
  `make cgroup-setup` fait le même geste côté hôte déployé.
- **Preuve à trois maillons** (étape « Preuve de l'attach cgroup réel »,
  après build, avant run) : 1) ALIGNEMENT — `docker compose config` (json,
  stdlib) résout `cgroup_parent` et le montage `CGROUP_DELEGUE` : s'ils ne
  désignent pas le MÊME sous-arbre, ::error:: avec les deux valeurs ; 2)
  PLACEMENT — le conteneur affiche `/proc/self/cgroup` (doit montrer
  `0::/opencode-agent.slice/...`) et la propriété uid du montage, et refuse en
  « ECHEC PLACEMENT » (exit 3) avec le remède AVANT la sonde ; 3) la sonde
  `cgroups.readiness()` fait le VRAI attach. Les trois diagnostics du constat
  restent dans le message d'erreur (docker info ; cgroup_parent/CGROUP_DELEGUE
  MÊME sous-arbre ; cat /proc/1/cgroup).
- **Messages vérifiables** : `attach()` (WARNING) et le détail de
  `readiness()` portent désormais la résidence LUE (`cgroup_soi()` :
  `/proc/self/cgroup`, ligne `0::`) à côté de la résidence attendue
  (`.../opencode-agent.slice/...`), nomment `cgroup_parent non appliqué` et le
  remède (`cgroup-parent` dans `/etc/docker/daemon.json`) ; idem pour
  `CgroupRequiredError` — plus jamais un débat d'hypothèse : le placement se
  VÉRIFIE.
- **Tests** : hermétiques (racine cgroup factice) — `cgroup_soi()` (parsing
  `0::`, injectable), détail d'échec portant la résidence lue + le remède
  daemon.json, message `CgroupRequiredError` avec la vérification de
  résidence, gardes statiques du workflow (daemon.json + matérialisation +
  re-chown ordonnés, alignement résolu avant la sonde, placement prouvé avant
  `readiness()`, diagnostics du constat conservés, opt-out interdit), gardes
  compose (lot 112 intact : `cgroup: host` + `cgroup_parent` des deux
  services) et Makefile (matérialisation + re-chown + echo placement). Repro
  opérateur : `scripts/repro_lot113_placement_cgroup.py` (5 constats —
  SONDE-SANS-PLACEMENT / ALIGNEMENT-INVÉRIFIABLE / PLACEMENT-NON-GARANTI /
  CHOWN-AVANT-MATÉRIALISATION / REMÈDE-SANS-GESTE — 5/5 sur l'état lot 112,
  0/5 après).

**Geste opérateur** : appliquer le patch ou le zip — sur le runner GitHub il
ne reste RIEN à faire (l'étape de préparation pose daemon.json + matérialise
la slice + re-chowne ; la preuve verrouille alignement, placement et attach
avant le run). Sur une machine hôte déjà déployée : relancer `make
cgroup-setup` (matérialise la slice, re-chowne, affiche la vérification de
placement) ; si vous aviez un `/etc/docker/daemon.json`, la clé
`cgroup-parent` y est ajoutée sans toucher aux autres — redémarrez docker
(`sudo systemctl restart docker`) puis vérifiez DANS un conteneur :
`cat /proc/self/cgroup` doit montrer `.../opencode-agent.slice/...`.
Vérification : `make check-agent RUNTIME=v1` doit afficher « attach vérifié ... filet
opérationnel ».

## La preuve de l'attach lit la config résolue avec le profil activé (lot 114)

Constat (runner GitHub, premier cycle réel du lot 113) : l'étape « Preuve de
l'attach cgroup réel » ferme le run en 0 s — « Traceback (most recent call
last): File "<string>", line 3, in <module> KeyError: 'pipeline' » — AVANT
tout diagnostic. Le maillon d'alignement (lot 113) lisait
`json.load(...)['services']['pipeline']` sur une config résolue qui ne
contenait pas le service.

- **Cause racine** : le service `pipeline` est déclaré sous `profiles: [run]`
  dans `docker-compose.egress.yml` (pour que `docker compose up` ne démarre
  que le proxy), et « docker compose config » n'inclut PAS les services à
  profiles tant que le profil n'est pas activé — contrairement à « run »,
  qui active automatiquement le profil du service ciblé (les
  `run --rm pipeline` réels des lots 110-112 atteignaient bien la sonde :
  la preuve par l'exécution). La config résolue ne contenait donc que
  `egress-proxy` : KeyError brut, muet sur sa cause, sans remède.
- **Profil activé explicitement** : la preuve résout désormais
  `docker compose -f docker-compose.egress.yml --profile run config --format
  json` — le même modèle que les étapes `run --rm pipeline` d'aval, qui
  activent le profil du service ciblé sans le dire.
- **Échecs nommés, jamais un KeyError brut** : le bloc Python du maillon 1
  écrit ses diagnostics sur STDERR (stdout est capturé par `LUS=$(...)` : tout
  message y serait avalé — le traceback du constat était visible précisément
  parce que python écrit ses exceptions sur stderr). JSON invalide → « n'a pas
  produit de JSON lisible » ; service absent → « service 'pipeline' ABSENT de
  la config résolue (services vus : …) » avec le remède `--profile run` ; le
  shell nomme l'interruption (« Preuve interrompue AVANT tout diagnostic »).
- **Remède imprimable exact** : le message « ECHEC PLACEMENT » du maillon 2
  imprime maintenant la commande à copier telle quelle — le lot 113 en
  tronquait la moitié (`{.CgroupVersion}` au lieu de `{{.CgroupVersion}}`,
  règle d'échappement `{{` → `{` des f-strings).
- **Tests** : `tests/test_lot114_preuve_profile_run.py` (10 hermétiques — le
  bloc Python EMBARQUÉ est extrait POUR DE VRAI du YAML, déséchappé comme le
  ferait bash dans la chaîne double-quotée de `python3 -c "..."`, dédenté,
  puis EXÉCUTÉ sur des config résolues représentatives : service absent →
  erreur nommée sans traceback et stdout vide, JSON invalide → erreur nommée,
  config alignée → les deux valeurs lues ; rendu du remède f-string vérifié
  exact ; gardes statiques : `--profile run` obligatoire sur toute résolution,
  plus aucun accès direct `['services']['pipeline']`, diagnostics sur stderr,
  contrats lot 112/113 intacts, opt-out interdit). Repro opérateur :
  `scripts/repro_lot114_preuve_profile_run.py` (3 constats —
  CONFIG-SANS-PROFIL / KEYERROR-BRUT / REMÈDE-TRONQUÉ — 3/3 sur l'état lot
  113, avec le traceback de ligne 3 IDENTIQUE au constat, 0/3 après).

**Geste opérateur** : rien à faire sur le runner — le correctif est dans le
workflow, pousser main et observer le prochain run réel (la preuve doit
désormais atteindre l'alignement, puis le placement, puis la sonde).


## La possession du sous-arbre cgroup est ré-affirmée, vérifiée et refusée (lot 115)

Constat (runner GitHub, troisième cycle réel — pipeline #14) : la preuve de
l'attach ferme toujours le run (« Process completed with exit code 1 »,
annotation « Attach cgroup impossible ... (bloquant sécurité n°4) »). Le lot
114 a prouvé sa valeur (le KeyError est mort, la preuve atteint ses
diagnostics) mais l'échec reste indiscernable depuis les seules annotations,
et deux maillons n'étaient pas garantis.

- **Annotations par maillon** : le message « ::error:: » de l'étape de preuve
  était STATIQUE — identique pour l'exit 3 (placement) et l'exit 1 (attach) —
  l'annotation seule ne disait pas QUEL maillon avait refusé. Depuis le lot
  115, chaque échec porte son maillon : PLACEMENT REFUSÉ (code 3), POSSESSION
  DU MONTAGE REFUSÉE (code 4), Attach cgroup impossible (code 1), code
  inattendu (infrastructure) — et le succès est nommé aussi (« Preuve
  complète (lot 115) : alignement résolu, placement réel, possession du
  montage, attach réel — filet opérationnel »).
- **Chown perdu entre préparation et preuve** : le chown posé en préparation
  pouvait être perdu avant la sonde (~15 min de build : systemd matérialise
  la slice au PREMIER scope créé dedans et peut recycler une slice redevenue
  vide ; « systemctl start » sur une slice n'est pas une matérialisation
  durable). La préparation matérialise désormais la slice DURABLEMENT avec un
  gardien (`systemd-run --unit=opencode-agent-keeper --slice=opencode-agent.slice`,
  une slice peuplée n'est pas recyclée), puis pose contrôleurs + chown, puis
  VÉRIFIE par lecture (stat) et refuse (fail-closed) si le sous-arbre
  n'appartient pas à 1000 ; l'étape de preuve RÉ-AFFIRME le chown (répertoire
  + cgroup.procs) et le re-vérifie juste avant la sonde (maillon 1 bis).
- **La propriété du montage est REFUSÉE, plus affichée** : le lot 113
  affichait « propriété du montage : ... (attendu : 1000) » sans le faire
  respecter. La sonde appelle désormais `cgroups.possession_montage()` sur
  `PIPELINE_CGROUP_ROOT` (la même racine que le code du pipeline) et sort en
  exit 4 nommé si la racine ou `cgroup.procs` n'appartient pas à 1000 — le
  remède nomme `make cgroup-setup` et le gardien, JAMAIS l'opt-out (un défaut
  de possession est une défaillance d'infrastructure, pas une décision
  d'opérateur).
- **Diagnostics enrichis** : `cgroups.possession()` rend la possession
  (uid/gid/mode) d'un chemin cgroup ; les détails d'échec de
  `readiness()`/`attach()` portent la possession constatée du montage — un
  « attach refusé » avec mkdir OK désigne sans ambiguïté un ancêtre commun
  non possédé. `make cgroup-setup` fait le même geste côté hôte (gardien +
  chown + vérification fail-closed).
- **Tests** : `tests/test_lot115_possession_cgroup.py` (15 hermétiques —
  possession/possession_montage avec `stat_fn` injecté, bloc embarqué extrait
  POUR DE VRAI du YAML puis exécuté avec le module cgroups simulé : possession
  refusée → exit 4 et readiness() non appelée, possession acceptée → ordre
  possession PUIS sonde et exit 0, placement devant possession → exit 3 ;
  gardes : maillon 1 bis avant la sonde, gardien AVANT le chown AVANT la
  vérification, message statique MORT, refus par maillon, opt-out interdit,
  contrats lot 112/113/114 intacts). Repro opérateur :
  `scripts/repro_lot115_possession_cgroup.py` (5 constats —
  MESSAGE-STATIQUE-INDISTINCTE / MONTAGE-AFFICHE-PAS-REFUSE /
  CHOWN-PERDU-ENTRE-PREP-ET-SONDE / MATERIALIZATION-FRAGILE /
  DETAIL-SANS-POSSESSION — 5/5 sur l'état lot 114, 0/5 après).

**Geste opérateur** : rien à faire sur le runner — le correctif est dans le
workflow, pousser main et observer le prochain run réel (les annotations
nomment désormais le maillon exact en cas d'échec). Sur un hôte déjà déployé,
relancer `make cgroup-setup` (gardien + chown + vérification) ;
`systemctl status opencode-agent-keeper` doit montrer le gardien actif.
## La fusion du workflow corrigé sur GitHub avec l'état lot 115 (lot 117)

Constat : le lot 115 (possession cgroup) est appliqué chez l'opérateur et
`.github/workflows/pipeline.yml` a été corrigé directement sur GitHub (avec
Copilot, validé sur un run réel — « les configs sont bons »). La fusion prend
le zip lot 115 comme référence et intègre le fichier GitHub pour toutes ses
étapes (slice SANS TIRET surchargée au niveau du job, chemins opencode dans
le workspace, preuve par heredocs quotés, diagnostics hôte sur tout échec).
Au passage, la fermeture referme QUATRE régressions que la version Copilot
portait (déjà prouvées au lot 116 de l'atelier, une fusion parallèle non
reprise ici car l'opérateur vit sur sa lignée 115) et RÉ-APPLIQUE les
garanties lot 115 que le fichier GitHub ne portait pas (il dérive d'un état
antérieur au lot 115).

- **Régressions refermées** : (1) le filtre d'auteurs de la sonde était
  re-indenté DANS la boucle `for` du heredoc PYSONDE — filtrage cumulatif sur
  ensembles PARTIELS : une issue appariée par une entrée ultérieure était
  écartée pour toujours (sonde plus restrictive que l'autorité aval → heures
  entières sautées) — parité lot 109 rétablie et exécutée en vrai sur les cas
  de régression ; (2) la porte « Lance le pipeline » portait
  `todo != 'resolve'` (toujours vrai : le step serait parti même quand la
  sonde saute le run → job rouge chaque heure) — rétablie en `!= 'false'` ;
  (3) le remède « service 'pipeline' ABSENT … » finissait par « la preuve
  app[...] » (artefact de copier-coller) — remède complet restauré ; (4) le
  secret OPENCODE_AUTH_JSON était interpolé dans un `sudo sh -c` (visible
  dans /proc/<pid>/cmdline, contre la règle d'en-tête du workflow) —
  écriture par builtin printf + fichier provisoire RUNNER_TEMP + `sudo
  install`, zéro argv.
- **Garanties lot 115 ré-appliquées sur la forme fusionnée** : le gardien
  `opencode-agent-keeper` (systemd-run `--slice=opencodeagent.slice` — le
  gardien REMPLACE la matérialisation fragile « systemctl start ») + la
  VÉRIFICATION fail-closed du chown (stat lu en retour, ::error:: + exit 1)
  à la préparation ; le maillon 1 bis (ré-affirmation du chown répertoire +
  cgroup.procs puis lecture stat, refus nommé) juste avant la sonde ; la
  sonde heredoc PYPREUVE appelle `cgroups.possession_montage()` sur
  `PIPELINE_CGROUP_ROOT` et sort en exit 4 NOMMÉ (POSSESSION) entre le
  placement (3) et l'attach (1) ; les annotations portent leur MAILLON et le
  succès reste nommé (« Preuve complète (lot 115) »).
- **Slice sans tiret, partout dans le job** : `CGROUP_PARENT:
  opencodeagent.slice` + `CGROUP_DELEGUE: /sys/fs/cgroup/opencodeagent.slice`
  — systemd lit le tiret d'un nom de slice comme une HIÉRARCHIE (le conteneur
  vivait dans /opencode.slice/opencode-agent.slice/docker-<id>.scope pendant
  que le répertoire chowné était /sys/fs/cgroup/opencode-agent.slice : un
  AUTRE cgroup → ancêtre commun racine → EACCES). Les défauts LOCAUX des
  compose restent inchangés : la surcharge du job l'emporte sur le runner.
- **Tests** : tests/test_lot117_fusion_possession.py (8 hermétiques — le
  filtre sonde est EXÉCUTÉ sur les cas de régression, une copie fidèle de la
  régression prouve que ces cas la verrouillent, porte false, remède
  complet, slice sans tiret + zéro usage opérationnel de l'ancien nom,
  workspace + secret hors argv, gardien + vérification fail-closed, maillon
  1 bis + possession exit 4 + annotations par maillon, heredocs compilés +
  newline finale) ; les gardes 112/113/114/115/90/101 sont réalignés
  GARANTIES INCHANGÉES ; scripts/repro_lot117_fusion_possession.py (755 — 6
  constats : 6/6 AVANT sur le fichier opérateur posé sur la base, 0/6 APRÈS
  fusion et sur le zip lot 115 pur).

**Geste opérateur** : appliquer le patch ou extraire le zip, REMPLACER le
`.github/workflows/pipeline.yml` de GitHub par la version fusionnée (toutes
les corrections Copilot y sont conservées), pousser main — rien d'autre ; le
prochain run réel doit traverser la preuve (alignement → placement →
possession → attach) puis les issues.


## Issues Flutter dans GitHub Actions : le workflow `pipeline-flutter` (lot 121)

Le workflow `pipeline` tourne dans l'image Alpine, où Flutter ne fonctionne pas (cf. lot 119). Les repos Flutter
passent donc par un workflow jumeau, `.github/workflows/pipeline-flutter.yml`, en **mode agent** : le service
`agent` est l'image Debian de `Dockerfile.agent-flutter` (`docker-compose.flutter.yml`), le service `pipeline` reste
Alpine. Déclencheur : **`workflow_dispatch` uniquement** (plus de cron GitHub, cf. « Mode autonome » ci-dessous) : à la demande
depuis l'onglet Actions (toutes les issues, ou une seule avec `issue` = son numéro, `resume` et `dry_run` identiques), ou par
appel d'API (n8n) avec `sonde=true`. Même groupe de concurrence : jamais deux runs en même temps.

Variables de dépôt à poser (Settings > Secrets and variables > Actions > Variables), en plus de celles de `pipeline` :

| Variable | Valeur |
|---|---|
| `GITLAB_REPOS_FLUTTER` | repos Flutter, format `GITLAB_REPOS` (ex. `videos-short:flutter`). Vide : le run planifié est sauté en silence |
| `FLUTTER_VERSION` | version stable (ex. `3.47.5`, celle de `flutter --version`) |
| `FLUTTER_SHA256_AMD64` | champ `sha256` de cette version dans `releases_linux.json` |
| `REPO_SCOPE_SKIP` | `true` (**à poser aussi pour `pipeline`**, cf. ci-dessous) |

**Périmètre de repos (`REPO_SCOPE_SKIP`).** Les deux workflows lisent le même projet d'issues. Sans réglage, une issue
dont un label `repo::` n'est pas dans `GITLAB_REPOS` passe en `status::error` : chaque workflow marquerait en erreur
les issues de l'autre. Avec `REPO_SCOPE_SKIP=true` (déjà posé dans `pipeline-flutter`, variable de dépôt pour
`pipeline`), ces issues restent `status::todo`, ignorées par le run courant ; la sonde GitLab applique la même
règle, donc un run n'est pas payé pour des issues qui ne sont pas les siennes. Une issue sans label `repo::` reste
refusée avec un message précis ; une issue mélangeant repos Flutter et non-Flutter n'est traitée par aucun run
(avertissement) : la scinder. Défaut `false` : comportement historique inchangé.

Le workflow amorce la config ECC de l'agent depuis l'image (le compose agent la monte en lecture seule), génère un
jeton agent propre au run, prouve l'attach cgroup sur le service `agent` (confinement toujours obligatoire) et
archive `pipeline-flutter-logs`. Limite : image Debian sans Java ni Chromium — pas de repo Spring/Angular ici.
Le premier build télécharge le SDK (plusieurs minutes de runner facturées).

## Mode autonome : déclenchement par n8n et garde-fous

Pour une application personnelle dont les MR sont mergées par un automate (n8n, règle GitLab) : `pipeline-flutter` n'a
**plus de cron**. GitHub retarde ou saute les déclenchements planifiés (écarts de plus de 3 h constatés) ; le rythme est
donc donné par n8n, qui appelle `POST /repos/<proprio>/<dépôt>/actions/workflows/pipeline-flutter.yml/dispatches` avec
`{"ref":"main","inputs":{"issue":"","resume":"false","dry_run":"false","sonde":"true"}}` : toutes les 45 minutes
(filet de sécurité) **et** juste après chaque merge de MR (le run suivant démarre sans attendre). L'entrée `sonde=true`
exécute la sonde GitLab de tête de job : sans issue `status::todo`, le run saute la construction de l'image (quelques
secondes facturées) ; sans `sonde`, un `workflow_dispatch` manuel va toujours au bout. Le jeton GitHub de n8n n'a besoin
que du droit « Actions : lecture et écriture » sur ce dépôt. Sans milestone, un run traite UNE issue (la plus
ancienne) ; n'utilisez pas de milestone dans ce mode.

Deux garde-fous évitent d'empiler du travail sur un état incertain. Ils sont lus avant toute écriture ; en cas de
lecture GitLab impossible, le run est suspendu (échec fermé) :

| Variable (dépôt GitHub / `.env`) | Effet | Défaut |
|---|---|---|
| `STOP_IF_OPEN_MR` | aucune issue ne démarre tant qu'une MR ouverte du compte du pipeline attend son merge sur un repo du lot (issue de statut `blocked_open_mr`, simple journal : c'est l'état normal) | `true` dans `pipeline-flutter`, `false` ailleurs |
| `STOP_IF_ERROR` | aucune issue ne démarre tant qu'une issue `status::error` du même repo attend l'opérateur (`blocked_error`, une notification Telegram par ensemble bloquant) | `true` dans `pipeline-flutter`, `false` ailleurs |

`--issue N` (mode ciblé) ignore ces garde-fous : la demande explicite de l'opérateur prime. Pour reprendre après une
erreur : corriger l'issue, la remettre en `status::todo` ou la fermer. Coût : un run toutes les 45 minutes — un dépôt privé
consomme vite le quota gratuit de minutes GitHub si l'image Flutter est reconstruite à chaque run (dépôt public : sans
limite ; sinon runner auto-hébergé ou cache de couches). Le merge automatique de code écrit par une IA reste de la
responsabilité de l'automate : exiger tests verts, aucun test modifié, diff borné, aucun secret.

## Repartir d'une branche existante : « Branche de départ »

Après une MR refusée (revue automatique, tests), refaire le travail depuis `main` risque de tourner en rond. Une issue
peut donc demander de **continuer** une branche déjà poussée par le pipeline : une ligne, placée avant `## Description`
(ni la description ni le prompt ne la contiennent) :

```
Branche de départ : feat_ajout-export_261028010203_ab12cd34
```

(variante `start_branch: …`). Le pipeline récupère cette branche sur GitLab et continue dessus : créée localement depuis
le remote, ou avancée en fast-forward si une copie locale existe ; `main` y est fusionnée comme pour toute branche
réutilisée ; le prompt reçoit le résumé des commits déjà présents (comme `--resume`). La MR refusée doit avoir été
**fermée** : une nouvelle MR s'ouvre sur la même branche (une MR encore ouverte serait réutilisée). Refus explicites
(l'issue passe en `status::error` avec une note, jamais de repli silencieux sur `main`) : branche introuvable sur le
remote, copie locale divergente, nom invalide pour git, nom ne commençant pas par `feat_` (aucune branche protégée ni
d'un autre auteur), issue dans un lot de plusieurs tâches (Groupe). Le workflow n8n de revue crée cette issue
(« Correction 1/2 », deux corrections au plus) quand l'IA refuse une MR, ferme la MR et lance le pipeline sur cette issue.

## Cron du workflow `pipeline` : supprimé (rythme donné par n8n)

Le workflow `pipeline` n'a **plus de cron** : le `0 20 * * *` du lot 120 est retiré, comme celui de `pipeline-flutter`.
GitHub applique les schedules en « best effort » (retards de plusieurs heures, déclenchements sautés). Le workflow ne se
lance donc que par `workflow_dispatch` : à la demande depuis l'onglet Actions, ou par appel d'API (n8n) avec l'entrée
`sonde=true` (même rôle que pour `pipeline-flutter`, cf. « Mode autonome : déclenchement par n8n ») : la sonde GitLab de
tête de job saute le run, en quelques secondes facturées, s'il n'y a aucune issue `status::todo`. Sans `sonde`, un
lancement manuel va toujours au bout. Le changement ne prend effet qu'une fois `pipeline.yml` poussé sur la branche par
défaut. L'ancien paragraphe (une fois par jour à 20 h, lot 120) est conservé ci-dessous pour l'historique.

### Historique : cron du workflow `pipeline`, une fois par jour à 20 h (lot 120)

À la demande de l'opérateur, le workflow `pipeline` ne se déclenche plus chaque début d'heure mais **une fois par
jour à 20 h** : `0 20 * * *` (UTC ; Dakar est en GMT+0, 20 h locale = 20 h UTC). Cela remplace le cron horaire du
lot 90 ; la sonde GitLab en tête de job est inchangée (un run sans issue `status::todo` s'arrête en quelques
secondes). La minute pleine étant la plus congestionnée chez GitHub (schedules en « best effort »), un retard de
quelques minutes est normal ; si cela gêne, décaler la minute (`7 20 * * *` pour 20 h 07). Pour traiter une issue
sans attendre : `workflow_dispatch` depuis l'onglet Actions. Le changement ne prend effet qu'une fois
`pipeline.yml` poussé sur la branche par défaut.

## Les outils ECC de l'image trouvent @opencode-ai/plugin (lot 118)

**Constat (run GitHub Actions, mode mono-conteneur)** : la « Sonde de modèle » et les
tâches échouent en ~3 s avec `UnknownError / Unexpected server error`. Le diagnostic
`opencode run --print-logs` montre la vraie cause, AVANT tout appel de modèle :
`ResolveMessage: Cannot find module '@opencode-ai/plugin/tool' from
/opt/ecc/opencode/tools/check-coverage.ts` (session morte à `loop step=0`). Ce n'est ni
le fournisseur, ni l'authentification, ni le modèle.

**Cause** : les outils ECC (`tools/*.ts`) importent `@opencode-ai/plugin`.
`ecc-install` dépose `package.json` et `package-lock.json` dans `$OPENCODE_CONFIG_DIR`
(`/opt/ecc/opencode`) mais n'installe PAS `node_modules`, et au runtime opencode ne peut
pas l'installer (dossier root, conteneur `--read-only`). En mode agent, le dossier hôte
monté sur `/opt/ecc/opencode` (`docker-compose.agent.yml`) contenait déjà `node_modules`
(installé par vos propres lancements d'opencode) : le défaut restait invisible hors de ce
montage — il n'apparaît que dans l'image seule (mono-conteneur, runner GitHub).

**Correctif** : le Dockerfile installe les dépendances AU BUILD, depuis le lockfile de
RÉFÉRENCE livré par le paquet `ecc-universal` (déjà figé par
`docker/npm-tools/package-lock.json`) : `cmp` refuse un `package-lock.json` de la config qui
en diffère, `npm ci --ignore-scripts` vérifie l'empreinte de chaque archive. Les
dépendances vivent dans `/opt/ecc/deps` (root, lecture seule pour l'agent) ;
`$OPENCODE_CONFIG_DIR/node_modules` n'en est qu'un lien (la config scannée par AgentShield
reste intacte, le contrôle `ECC_INTEGRITY_CHECK` ignore les liens). La résolution est
prouvée au build (import réel depuis `tools/`) et au `make smoke` (échec fermé si le module
manque, y compris avec un dossier hôte monté sans `node_modules`). Image sans ECC
(`ECC_VERSION=` vide) : sans effet.

**Geste opérateur** : reconstruire l'image (`make build RUNTIME=v1`), puis `make smoke`. Version
installée : celle du lockfile ECC de référence (voir `/opt/ecc/deps/package-lock.json`).

## Projets Flutter : `flutter test` (lot 119)

`GITLAB_REPOS=videos-short:flutter` (format `nom:type[:branche]`). Pour un repo `flutter`, le pipeline lance
`flutter pub get` (relancé seulement si `pubspec.yaml`/`pubspec.lock` changent ; une réparation automatique sur
« Could not find package »), puis `flutter analyze --no-pub` (même exigence que `.gitlab-ci.yml` : le moindre
message, info comprise, fait échouer ; `flutter test` n'est alors pas lancé), puis `flutter test --no-pub`, sans aucun secret. Pas d'émulateur ni de
`integration_test`.

**Image agent Debian dédiée.** Le SDK Flutter Linux est glibc. Sous Alpine (musl, même avec `gcompat`) les
threads n'ont que 128 Ko de pile : `flutter test` échoue en « Stack Overflow » dès qu'un `MaterialApp` avec
`Scaffold` se construit (constat réel, pile non réglable par `ulimit`). Le service `agent` utilise donc
`Dockerfile.agent-flutter` (`node:24-trixie-slim` : node, git, python3, ripgrep, opencode, ECC, Flutter ; pas de
Java/Maven/Chromium) ; le service `pipeline` reste sur l'image Alpine. Mêmes outils npm figés et mêmes ARG que
l'image Alpine (un test refuse toute divergence).

```
FLUTTER_VERSION=<x.y.z> FLUTTER_SHA256_AMD64=<sha256> make build-agent-flutter
make check-agent RUNTIME=v1 FLUTTER=1      # puis : make run-agent RUNTIME=v1 FLUTTER=1
```

`<x.y.z>` : version du canal stable (`flutter --version`). `<sha256>` : champ `sha256` de cette version dans
`storage.googleapis.com/flutter_infra_release/releases/releases_linux.json`. Le build vérifie l'archive et lance un
vrai widget test (`MaterialApp` + `Scaffold`) : un SDK inutilisable fait échouer le build. amd64 seulement. Les
volumes `opencode-pub` et `opencode-flutter-sdk` (SDK complet, écrit par flutter à l'exécution ; `docker-compose.flutter.yml`) rendent le conteneur en lecture
seule utilisable ; après un changement de `FLUTTER_VERSION`, supprimer le volume `opencode-flutter-sdk` (`docker volume rm opencode-pipeline_opencode-flutter-sdk`) après chaque reconstruction de l'image du SDK. Les repos
spring/angular exigent l'image Alpine : ne pas les mélanger dans un même run `FLUTTER=1`. Les allowlists Squid
ouvrent `.pub.dev` et `storage.googleapis.com` (ce dernier héberge tout bucket Google : retire les deux lignes
sans repo flutter). Sans cgroup v2 (Docker Desktop sur Mac) : `PIPELINE_CGROUP_REQUIRED=false` dans `.env.agent`,
choix assumé réservé au test local.

## Différences par rapport à la version n8n d'origine

- **Pas de serveur n8n à faire tourner** : juste Python + Docker + cron/systemd.
- **État local, pas de `staticData` global** : variables Python normales
  passées entre fonctions — plus lisible et testable.
- **Pas d'interpolation shell** (voir Sécurité ci-dessus).
- **Auto-correction et retry** : n8n n'avait ni l'un ni l'autre.
- **Suite de tests formalisée** : n8n ne peut pas être testé unitairement de
  cette façon.

## Ce que ce projet n'apporte PAS

Pas de gain de vitesse notable par rapport à n8n : le temps du pipeline est
dominé par les appels LLM (`opencode run`, jusqu'à 30 min par tâche) et les
tests, pas par l'orchestration. Le vrai gain est l'indépendance vis-à-vis de
n8n, la lisibilité, la testabilité et l'observabilité (logs, dead man's
switch) — pas la performance brute.

## Limitations connues / améliorations possibles

- Garde-fou de commit : si le `.gitignore` d'un repo est incomplet, les nouveaux `node_modules/`,
  `dist/`, `build/`, `target/`, `coverage/` (à la racine), `.env*` (sauf `.env.example`), clés
  (`*.key`, `*.pem`...) et `*.log` sont laissés hors du commit, puis signalés (note sur l'issue,
  section dans la MR, Telegram). Les fichiers déjà suivis par le repo ne sont pas concernés
- Pas de nettoyage automatique des branches orphelines (tâche échouée = branche
  qui reste indéfiniment)
- Tâche multi-repo : l'IA est lancée une fois par repo, avec un prompt recadré sur ce repo ;
  un échec d'exécution IA dans l'un d'eux écarte tous les repos de la tâche ; les étapes ultérieures de tests/push/MR restent par repo, sans transaction distribuée
- Viewer intégré : Basic obligatoire hors loopback, HTTPS/tunnel et limitation
  des tentatives requis à distance (pas de rate-limit Basic intégré).
- Pas de parallélisation des repos (non nécessaire tant qu'il y en a peu ;
  remplacer la boucle `for repo_name in touched_repos` dans `_test_commit_push`
  par `concurrent.futures.ThreadPoolExecutor` si besoin un jour — chaque repo
  est indépendant)

## Image de test : contexte complet et fixtures isolées

L'image `Dockerfile.test` contient les fichiers Docker, Compose, CI, Renovate
et `docker/` que les tests inspectent, ainsi que les deux vérificateurs
de `scripts/` que la suite charge à la collecte (`check_env.py`,
`check_docker_coherence.py`) — le reste de `scripts/` reste hors image.
Elle fournit aussi les fichiers racine que la suite lit depuis `/app` :
les trois exemples `.env*.example` (catalogue `check_env`, boucle de dérive
code↔exemples, profil de sécurité) et `SECURITE_ADVERSARIALE.md` (matrice
des menaces), à valeurs factices — le contrat
`test_lot54_image_test_fichiers_racine.py` échoue si un futur test lit un
nouveau fichier racine non copié, ou si un `COPY` embarque un `.env` réel.
Ces fichiers sont copiés explicitement dans
l'image de test uniquement ; `.env`, clés privées et données locales restent
exclus du contexte. Le `.dockerignore` de production reste inchangé.

Les tests des commandes ECC utilisent des chemins temporaires et effacent
`OPENCODE_CONFIG_DIR` dans leur helper lorsqu'ils simulent une installation
absente. Le test dédié à cette variable la définit explicitement. La
configuration ECC réelle de l'image reste disponible au runtime.

Si le scan AgentShield de l'image doit temporairement rester en avertissement :
```sh
make test ECC_SHIELD_BUILD=warn
make lint ECC_SHIELD_BUILD=warn
```
Les permissions opencode restent en mode strict. Un échec de pytest empêche
toujours le lancement de mypy ; relancer les tests après correction.

## E2E ciblé sur la tâche Angular

Cette option ajoute un contrôle **réel Playwright**, indépendant du verdict IA et
des MCP. Elle est désactivée par défaut et ne change pas les autres types de repo.

```dotenv
TASK_E2E_ENABLED=true
TASK_E2E_BASE_URL=
TASK_E2E_TIMEOUT_SEC=900
```

### Prérequis et portée

- Dans chaque repo Angular : `@playwright/test` fixé par le lockfile du projet,
  installé localement ; le pipeline n'utilise pas `npx` et ne télécharge pas un outil à la volée.
- Navigateur Playwright compatible et dépendances système dans l'environnement qui
  exécute les tests. En mode séparé, c'est le service `agent`, pas le conteneur pipeline.
- La v27 **n'installe pas Playwright MCP, les navigateurs ni un service navigateur**.
  L'image actuelle Alpine/Chromium pour Karma ne garantit pas la compatibilité
  Playwright. Prévoir un environnement validé ; ne pas contourner ce besoin avec
  `--privileged`, un socket Docker hôte ou une désactivation globale du sandbox.
- Une configuration Playwright existante adaptée au projet et des comptes/données de test.
  Les E2E peuvent modifier l'application distante, même en `DRY_RUN=true`.
- Le modèle reçoit la consigne de créer/adapter `e2e/tasks/issue-<IID>.spec.ts`
  à partir des critères de la tâche. Chaque issue du lot concernant le repo doit avoir son fichier.
  Le MCP, s'il est installé séparément, peut aider ; il n'est pas requis pour exécuter les specs.
- Sans critères suffisants, ne pas inventer un parcours : compléter l'issue puis relancer.

### Application locale ou déployée

URL vide : le `webServer` de `playwright.config.ts` démarre/arrête l'application locale,
avec un timeout borné. Configurer le démarrage depuis la branche courante, pas un serveur
de développement oublié (`reuseExistingServer: false`).

URL non vide : `TASK_E2E_BASE_URL` contient une URL HTTP(S) sans identifiants, query ou fragment.
La configuration du repo doit explicitement la lire et ne pas démarrer de serveur local
dans ce mode. Il n'y a pas d'injection automatique dans une config qui ignore la variable.

Extrait à adapter **dans la configuration existante**, sans l'écraser :

```ts
const deployedUrl = process.env.TASK_E2E_BASE_URL?.trim();
// Dans defineConfig({...}) :
use: {
  // Conserver les autres réglages existants.
  baseURL: deployedUrl || 'http://127.0.0.1:4200',
},
webServer: deployedUrl ? undefined : {
  // Adapter au script et au port du repo.
  command: 'npm run start -- --host 127.0.0.1 --port 4200',
  url: 'http://127.0.0.1:4200',
  reuseExistingServer: false,
  timeout: 120_000,
},
```

L'URL doit servir la version de la branche testée pour valider les modifications.
La v27 ne déploie pas de preview et ne peut pas certifier la correspondance URL ↔ branche.
En multi-repo Angular avec des URLs différentes, utiliser des runs séparés et `--issue`.
Le réglage URL de cette version est global au run.

Le navigateur doit appliquer la politique proxy du déploiement ; Chromium n'honore pas
nécessairement HTTP_PROXY automatiquement. Configurer `use.proxy` dans Playwright si nécessaire,
et autoriser uniquement les destinations/ports utiles dans Squid. Ne pas rattacher l'IA à
tout `opencode-network` ni ouvrir tous les ports pour contourner un échec réseau.
Pour l'application locale, configurer le bypass loopback nécessaire dans la config navigateur.

### Résultat et blocage

Le pipeline fige les empreintes des specs de tâche avant la boucle d'auto-correction unitaire.
Après les tests habituels réussis, il exécute le CLI local via l'environnement nettoyé
et le transport agent existant, avec timeout, un worker, zéro retry et `--forbid-only`.
Il demande un rapport JSON et les traces conservées en cas d'échec.

Chaque fichier de tâche doit attester au moins un test réussi ; absence, rapport invalide,
test ignoré/fixme, expected failure, test instable ou échec → `task_e2e_failed`,
issues en `status::error`, aucun commit/push/MR du repo concerné.
Une modification des specs depuis leur empreinte initiale bloque aussi.
Une panne de l'autre repo du lot reste isolée conformément au comportement existant.

Cette première version **ne lance pas d'auto-correction E2E**. Corriger via une nouvelle tâche/run.
Les assertions doivent être relues humainement : un rapport JSON ne prouve pas qu'elles couvrent
réellement les critères, et du code de test malveillant pourrait fabriquer un rapport.
Ce contrôle n'est donc pas une frontière de sécurité contre le code exécuté.

Résumé posté dans les issues et la MR ; logs et traces restent sous
`DATA_DIR/.pipeline-logs` : logs `run-<id>-task-e2e-*.log` et traces
`task-e2e-<id>-*`, hors du repo et du commit. Ces fichiers peuvent contenir
des données de test, captures, réponses réseau ou secrets de session : limiter l'accès et
ne pas les publier sans revue. Les secrets connus sont masqués dans le log texte, pas
garantis absents des pièces jointes navigateur. Prévoir la rétention et le nettoyage
des répertoires de traces. Le lot 2 purge aussi les répertoires `task-e2e-*` expirés, sans suivre les liens symboliques.

### Activer et vérifier

Reconstruire puis exécuter les validations réelles :

```sh
make build RUNTIME=v1 ECC_SHIELD_BUILD=strict
make test ECC_SHIELD_BUILD=strict
make lint ECC_SHIELD_BUILD=strict
```

Mettre le paramètre dans `.env` du pipeline. `TASK_E2E_BASE_URL` est transmis par le pipeline
à la commande E2E dans le service séparé ; ne pas mettre de secrets GitLab/Telegram dans
`.env.agent`. Recréer le service agent avec vos fichiers Compose habituels pour utiliser
la nouvelle image. L'extension réseau OmniRoute livrée séparément n'est pas incorporée au ZIP v27 :
conserver son `-f docker-compose.network.yml` si utilisé.

`python3 main.py --check-config` vérifie les réglages et le CLI local, sans exécuter de navigateur.
Il ne certifie ni l'URL, ni les parcours, ni la version déployée. Un run réel reste obligatoire.## Captures des tests E2E dans les issues GitLab

Cette extension **ne concerne que les E2E de tâche Angular** du lot 27.
Pas de capture pour une erreur unitaire, une CLI absente ou un navigateur qui ne démarre pas.
Désactivée par défaut : l'envoi d'images est une publication de données.

```dotenv
TASK_E2E_ENABLED=true
TASK_E2E_SCREENSHOTS_ENABLED=true
TASK_E2E_TIMEOUT_SEC=900
TASK_E2E_BASE_URL=
```

Conserver dans la configuration Playwright du repo les autres options et ajouter :
```ts
use: {
  // ...options existantes, notamment baseURL...
  screenshot: 'only-on-failure',
  trace: 'retain-on-failure',
},
```

Ces variables se configurent dans `.env` du **pipeline** ; pas de token GitLab dans
`.env.agent`. Rebuild de la v28 et recréation du service agent avec les fichiers Compose
habituels (inclure l'extension réseau OmniRoute si utilisée). Les captures/traces passent
par le volume `/data` déjà partagé, aucun nouvel endpoint de lecture du service agent.

En échec, le pipeline sélectionne seulement les pièces jointes `screenshot` PNG des
résultats `failed` ou `timedOut` dont le fichier est `e2e/tasks/issue-<IID>.spec.ts`.
La capture est téléversée via `POST /projects/:id/uploads` dans `GITLAB_TASKS_PROJECT`,
puis intégrée en Markdown à la note de la bonne issue ; au maximum 3 PNG par issue/repo
et exécution, chacune <= 2 MiB et <= 4 millions de pixels (4096 max par dimension).
Les chemins doivent rester dans l'output frais de cette exécution, sans symlink ni
hardlink. Métadonnées PNG non nécessaires retirées. Aucun ZIP de traces ni vidéo envoyé.

**Les pixels ne sont ni anonymisés ni analysés pour détecter des secrets.** Utiliser
uniquement comptes/données de test et un projet GitLab destiné aux mêmes lecteurs.
La visibilité des uploads dépend de GitLab et de ses réglages : une issue confidentielle
ne garantit pas à elle seule que son image reste accessible aux mêmes personnes.
Ne pas utiliser des uploads pour stocker des secrets. La réponse GitLab est validée ;
aucune redirection et aucun Markdown fourni par le serveur ne sont réutilisés.

Si le rapport est tronqué/invalide ou la capture absente/refusée, on poste le diagnostic
sans image. Une panne de téléversement est signalée dans la note et ne change jamais le
verdict du test : repo bloqué, aucune MR/push. Si GitLab refuse aussi la note, l'échec
reste consigné localement. `DRY_RUN` interdit uploads et notes distantes, mais exécute
toujours les tests et peut écrire des captures locales.

Les captures et rapports sont produits par du code non fiable : les bornes et validations
de fichiers limitent la lecture/publication, elles ne prouvent pas qu'un test ni une image
sont authentiques. La revue humaine des critères/assertions reste nécessaire.
Aucune suppression automatique des captures locales ni des uploads GitLab ; appliquer
une politique de rétention séparée. Pas de navigateur/MCP installé par ce lot, aucune
modification de réseau, permissions ou `--no-sandbox`. Vérifier réellement une première
exécution échouée avec navigateur après `make build RUNTIME=v1/test/lint ECC_SHIELD_BUILD=strict`.
## Correctif audit — lot 2

- `GIT_TIMEOUT_SEC=300` borne chaque commande Git. Le push fait au plus trois essais
  (+ 4 s de retry et délai d'arrêt de processus) ; HTTP Git coupe aussi un débit
  inférieur à 1000 octets/s pendant 30 s.
- Les listes d'issues paginent via `X-Next-Page`, jusqu'à 20 pages (2000 issues).
  Une pagination incohérente/trop longue provoque une erreur, jamais un traitement
  silencieux d'une liste tronquée.
- `main.py` : `0` = terminé sans échec / aucune tâche / verrou occupé ;
  `1` = configuration manquante ou exception ; `2` = egress obligatoire absent ;
  `3` = run avorté ou tâche/repo en échec (même si d'autres repos ont réussi).
  Ce code ne garantit pas que tous les appels externes best-effort aient réussi.
- Le heartbeat est écrit après acquisition du verrou. Régler
  `HEARTBEAT_MAX_AGE_SEC` au-dessus de la durée maximale de run + intervalle cron :
  les invocations bloquées ne masquent plus un run bloqué. Ce signal ne prouve
  ni la fin ni le succès du run.
- Purge : fichiers `.log` et répertoires `task-e2e-*` plus vieux que
  `log_retention_days` (7 jours), selon mtime. Liens symboliques non suivis,
  erreurs de fichiers non bloquantes ; purge désactivée si la plateforme ne
  fournit pas la suppression anti-symlink.
- `agent_server` refuse les Content-Length malformés/dupliqués et les timeouts
  non finis ou > 86400 s. Timeout omis/null = 86400 s (24 h).
  Capture en pipes drainés : seuls les 4 Mio finaux par flux sont conservés,
  avec `stdout_truncated` / `stderr_truncated`. Pas de spool disque illimité.
  La borne porte sur les octets capturés, pas sur la taille JSON HTTP encodée.
- À l'origine livré séparément ; le correctif log-viewer est désormais fusionné dans cette édition intégrée.

## Correctif avant-tests (1 à 4)

- **Nommage local** : slug + horodatage UTC + suffixe aléatoire. Aucun appel IA pour nommer une branche.
- **AgentShield strict** : si ECC et AgentShield sont activés et blocking=true, aucun scan absent/invalide n'autorise l'IA. En mode warning ou désactivé, il n'y a pas cette garantie.
- **Dépôt sale refusé** : modifications indexées/non indexées et fichiers non suivis interdisent la préparation. Les suppressions automatiques `reset --hard`/`clean -fd` ont été retirées de cette étape. Les fichiers ignorés (ex. node_modules) restent permis, mais checkout/merge ne peuvent pas les écraser ; pull est remplacé par fetch + merge protégé.
- **Après un run échoué**, les modifications restent sur disque : sauvegarder/revoir/commiter ou nettoyer MANUELLEMENT dans le clone dédié, puis remettre l'issue en todo. Aucun nettoyage implicite au run suivant.
- **Tâche multi-repo** : tous ses repos doivent être préparés et leurs scans autoriser l'exécution avant son premier appel IA. Un refus pré-IA n'écarte pas les repos utilisables par des tâches indépendantes. Un échec après modifications retire tous les repos de la tâche ; les tâches précédentes devenues partielles sont écartées transitivement.
- **Statuts critiques** : in_progress ET to_test nécessitent un PUT réussi et un GET confirmant les labels et l'état ouvert. Une panne de confirmation in_progress ne lance pas l'IA ; une panne to_test interdit tests/push pour les repos de la tâche. Les notes/notifications de tâche restent best-effort.
- **Mode dry-run inchangé** : pas de labels/MR/push distants, mais opérations Git locales, IA et tests peuvent toujours se produire. Ce n'est PAS un mode d'audit lecture seule.
- **Exclusion** : une seule installation active par projet de tâches, avec un seul verrou partagé sur stockage local. Un PUT suivi d'un GET confirme un état mais n'est PAS une réservation distribuée atomique. Ne pas lancer plusieurs installations indépendantes sur les mêmes issues ; un coordinateur distribué est un chantier séparé.
- **Limite multi-repo** : la garantie porte sur la préparation et l'exécution des tâches. Les tests/push/MR restent par repo : un échec ultérieur peut laisser un autre repo poussé. Aucun commit distribué/rollback des pushes n'est introduit.
- Le précontrôle automatique complet (point 5) reste hors périmètre ; le log-viewer sécurisé est inclus dans cette édition intégrée.


## Instance GitLab configurable (point 6)

Une seule configuration pilote l'API, le fetch/push HTTPS, les diagnostics
(`--check-config`, `debug_task.py`) et la sonde réseau :

```dotenv
GITLAB_URL=https://gitlab.entreprise.example:8443/gitlab
GITLAB_NAMESPACE=division/sous-groupe
GITLAB_TASKS_PROJECT=division/sous-groupe/taches
EGRESS_PROBE_ALLOWED=
```

Sans variable, le comportement reste `https://gitlab.com`. `GITLAB_URL` désigne
**l'installation**, pas `/api/v4`, un projet ou un remote `.git`. HTTPS est
obligatoire ; port et préfixe d'installation sont conservés. Un slash final
est normalisé. URLs avec identifiants, query/fragment, caractères de contrôle,
encodages `%` ou segments de traversée sont refusées avant les appels réseau.
Les hôtes doivent être ASCII (utiliser le nom DNS punycode pour un domaine IDN).
Une instance unique sert tous les repos et le projet de tâches d'un run ;
pas de configuration par repo, ni de mode SSH/HTTP ajouté par ce correctif.

Les chemins de namespace/projet restent relatifs, sans répéter le préfixe
d'installation. Les noms des dossiers locaux restent ceux de `GITLAB_REPOS`.
Les remotes HTTPS utilisés par le pipeline sont construits explicitement
depuis cette configuration : il ne réécrit pas `.git/config` et ne reclone pas
vos repos. Vérifier les clones et branches avant de changer d'instance.

### Authentification et redirections

- Token conservé hors URLs et argv ; helper Git limité à l'hôte, au port et au
  préfixe configurés, avec `credential.useHttpPath=true`.
- Redirections API et Git refusées, y compris vers la même instance. Configurer
  directement l'URL finale et vérifier `external_url`/reverse proxy côté GitLab.
  Aucun fallback vers `gitlab.com` en cas d'échec.
- Les liens `web_url` des MR nouvelles ou retrouvées doivent rester sous
  l'installation configurée. Un lien externe est refusé ; la MR distante
  peut cependant déjà exister (pas de rollback). Diagnostiquer sur GitLab
  avant une nouvelle tentative.
- Scope du token : `api` et droits Git appropriés sur tous les projets concernés.
  Identifiants de test uniquement pour la validation staging.

### Proxy et certificat privé

La variable ne modifie **jamais automatiquement** la politique de filtrage.
Avec `docker-compose.egress.yml`, remplacer `.gitlab.com` dans
`docker/egress-proxy/allowlist.txt` par l'hôte exact de l'instance, sans schéma,
port ni préfixe ; garder seulement les destinations nécessaires. Pour HTTPS
sur 8443, ajouter **ce port précis** aux deux ACL `SSL_ports` et `Safe_ports`
de `docker/egress-proxy/squid.conf`, puis recréer le proxy après modification
de l'image/config. Ne pas autoriser tous les ports ni tout un domaine interne.

Pour une autorité de certification privée, monter un bundle PEM **en lecture
seule dans le pipeline**, lisible par UID 1000, puis configurer :
```dotenv
REQUESTS_CA_BUNDLE=/certs/trusted-ca.pem
GIT_SSL_CAINFO=/certs/trusted-ca.pem
```
Ajouter le montage aux configurations Compose effectivement utilisées (ou
à un fichier override). Ne pas utiliser `verify=False` ni
`GIT_SSL_NO_VERIFY=true`. Le bundle doit contenir les autorités nécessaires
aux autres appels HTTPS du pipeline, notamment Telegram si activé ; les
autres outils/services peuvent nécessiter leur propre magasin de confiance.
Le viewer n'a pas besoin de contacter GitLab : il affiche les liens du journal,
avec port et préfixe préservés.

### Validation

Exécuter `python3 main.py --check-config`, puis un run sur un projet staging
et vérifier issue/statuts, fetch/push et MR. Les suites locales couvrent API
simulées, noms/ports/préfixes, refus des redirections, véritable helper Git
local et rendu viewer. **Pas de certification d'une instance auto-hébergée,
de son proxy/certificat, ni d'un build/déploiement Docker réel.**


## Logs par run et liens fiables — correctif 1 à 3

- Un UUID de 32 caractères est créé avant le traitement du run ; le même `run_id`
  est conservé dans l'historique, y compris en cas d'interruption ou de verrou refusé.
- Logs de tâches, corrections/replis, ECC et E2E : fichiers plats
  `run-<run_id>-<phase/issue/repo>-<empreintes>.log`, réservés avec `O_EXCL`, mode 0600.
  Deux runs de la même issue ne réutilisent plus `9.log`.
  Les retries d'un même appel IA restent dans son fichier, comme auparavant.
- L'historique contient `logs` (nom réel, issue éventuelle, repo, phase).
  Les fichiers réservés mais encore vides correspondent à un appel sans sortie
  (par exemple interrompu juste après réservation), pas à un résultat réussi.
- L'onglet Historique affiche les liens de chaque run. Le récap Telegram propose
  `?run=<run_id>` ; les notes d'erreur de tâche utilisent les fichiers effectivement
  réservés pour ses repos, jamais un `9.log` inventé. Un refus avant IA indique
  explicitement qu'aucun log n'a été produit.
- Les logs de diagnostic `debug_task.py` ont aussi des noms uniques, mais cette
  commande autonome n'ajoute toujours pas un run dans l'historique du pipeline.
- Les anciens fichiers et historiques restent lisibles ; aucun renommage/migration
  automatique ni lien reconstitué sans preuve vers un ancien run.
- La conservation reste de 7 jours par défaut (`log_retention_days`) :
  le manifeste peut donc citer un fichier déjà purgé. Aucun stockage permanent ou
  immuable n'est promis ; les volumes et le compte de l'agent restent des frontières
  distinctes à protéger.
- Le viewer affiche les erreurs accès refusé, log absent/purgé, historique dépassant les limites de lecture,
  erreur serveur/réseau ou JSON invalide, avec Réessayer. Les erreurs de stats et
  d'historique sont indépendantes. Les anciennes sorties ne sont pas affichées comme
  actuelles après une erreur de lecture. Le rafraîchissement périodique est conservé ;
  flux incrémental, recherche et téléchargement ne sont pas ajoutés dans ce correctif.

### Adresse des liens

Dans `.env` du **pipeline** (pas `.env.logs`) :
```dotenv
LOG_BASE_URL=https://logs.example/pipeline/
```
Cette adresse doit déjà être accessible aux destinataires. Les appels API du
navigateur sont relatifs au chemin du viewer, permettant un préfixe de reverse
proxy. Configurer le proxy pour servir `/pipeline/`, rediriger `/pipeline` vers
`/pipeline/` et retirer le préfixe vers le viewer ; HTTPS, authentification et
limitations d'accès restent indispensables. Ne pas mettre un mot de passe ni
un token dans l'URL. La variable ne change pas le binding loopback ni les ports.

Pour un tunnel SSH, choisir une URL locale adaptée au tunnel des destinataires,
par exemple `http://localhost:17000/`. `localhost` dans une notification désigne
la machine du lecteur, pas celle du pipeline.

Reconstruire les images, recréer le viewer et relancer le pipeline avec la
nouvelle `.env` ; ne pas ajouter de token pipeline dans `.env.logs`.

## Viewer : suivi, recherche et exploitation (points 4 à 6)

Le viewer est autonome ; il ne lance pas le pipeline. Démarrer avec `make logs-up`
après reconstruction de l'image et configuration de `.env.logs`.

- **Suivi incrémental** : première lecture des derniers 64 KiB, puis uniquement
  les nouveaux octets par blocs de 64 KiB. Un fichier inchangé ne renvoie pas
  son contenu. Pause/Reprendre conserve le curseur ; remplacement ou troncature
  déclenche une nouvelle fenêtre. Le navigateur garde au plus un million de
  caractères, pas le fichier entier.
- **Recherche** : saisir un texte dans la fenêtre affichée ; surlignage sûr,
  sans exécuter le HTML des logs. Ce n'est pas une recherche dans tout le fichier.
- **Téléchargement** : fichier `.log` complet, après authentification et contrôles
  de confinement ; plafond 64 MiB, quatre streams simultanés. Contient potentiellement
  des données sensibles : le conserver dans un emplacement autorisé.
- **Filtres** dans Historique : issue, repo, run, résultat (`completed`, `tests_oom`,
  etc.). Ils s'appliquent aussi à la liste de logs et aux statistiques. Les
  champs sont des correspondances exactes basées sur les métadonnées de runs,
  pas sur une interprétation du nom de fichier. Sans manifeste (ancien run),
  certains filtres ne peuvent pas associer ses fichiers.
- **Pagination** : 50 runs récents par page, boutons Première page / Suivante.
  Lorsqu'un autre run change l'historique, un message demande de repartir à la
  première page. Une page peut être raccourcie par le plafond de réponse de 4 MiB.
- **Métriques affichées** : pic mémoire max/moyen, tests OOM, runs et totaux
  critiques/élevés/bloqués AgentShield, en plus des cartes existantes.

### Rétention de l'historique : sauvegarder avant migration

Le pipeline conserve les lignes les plus récentes jusqu'à atteindre **les deux**
plafonds : `HISTORY_MAX_RECORDS=1000` et `HISTORY_MAX_BYTES=8388608` (8 MiB).
`HISTORY_MAX_RECORDS<=0` ne désactive plus la limite en octets.
`HISTORY_RECORD_MAX_BYTES=524288` limite une entrée à 512 KiB. Une entrée qui
dépasse cette taille est refusée avec une erreur dans les logs du pipeline,
sans faire échouer le run et sans fragment JSON écrit.

Le compactage est atomique, dans le même volume `/state` ; l'ancien ou le nouveau
fichier reste entier pour le lecteur. Une courte attente sur un verrou d'historique
local sérialise également les écritures des invocations refusées par le verrou
principal. Après 2 s de contention, l'entrée est abandonnée avec erreur :
ce n'est pas un journal d'audit avec garantie de livraison. Ne pas utiliser NFS.

**Le premier append de cette édition compacte également l'ancien historique.**
Copier `.pipeline-history.jsonl` vers un stockage autorisé avant mise à jour si
les anciennes lignes doivent être conservées. Aucun fichier d'archive historique
ne sera créé automatiquement ; les lignes les plus anciennes sont supprimées
lors du compactage. La rétention des fichiers de logs reste séparée (7 jours par défaut).

Le viewer lit par blocs, sans plafond ancien de 16 MiB sur l'ensemble :
un historique valide de 17 MiB est lisible. Une limite de sécurité de **64 MiB**
au total et **1 MiB par ligne** reste active. Statistiques calculées en streaming ;
un fichier hors limites est refusé, pas chargé en entier.

### Santé et accès distant

`docker compose -f docker-compose.logs.yml ps` indique la santé du service ;
`/healthz` est une réponse minimale sans secrets, non authentifiée pour le
checker interne. Elle confirme seulement que le serveur HTTP répond, pas
que les volumes sont lisibles ni que le pipeline progresse. Docker ne redémarre
pas un conteneur simplement parce qu'il est `unhealthy` ; `restart: unless-stopped`
s'applique aux sorties du processus.

Si la colonne `PORTS` de cette commande reste vide et que
`curl http://127.0.0.1:7000/healthz` refuse la connexion alors que le
conteneur est `Up`, le conteneur n'a aucune publication de port : Docker
n'en crée pas pour un conteneur attaché uniquement à un réseau
`internal: true` — `docker compose config` affiche pourtant le mapping.
Le réseau `logs-private` du viewer est donc un bridge standard, sans
`internal` ; l'exposition reste bornée au loopback par le `host_ip` du
mapping (`127.0.0.1:PORT:7000`) et le réseau reste propre à ce projet
compose.

Les mauvaises tentatives Basic sont limitées par IP socket directe :
`LOG_VIEWER_AUTH_MAX_FAILURES=10` par 60 s, réponse 429 et `Retry-After: 60`.
Une fois bloquée, une bonne authentification attend aussi la fin de fenêtre.
Le compteur est local au processus et remis à zéro au redémarrage ; aucun
`X-Forwarded-For` non vérifié n'est utilisé. Derrière un proxy, son IP peut être
commune à tous les visiteurs : éviter de provoquer un blocage collectif.

Pour l'accès partagé, `docker/log-viewer-nginx.conf.example` fournit un **exemple**
HTTPS avec limite de requêtes et connexions. À adapter sur un Nginx existant
(certificats, DNS, `server_name`, chemin et droits), puis `nginx -t` avant reload.
Aucun Nginx/certificat/port public n'est installé par le pipeline. L'exemple masque
la route de santé sur le proxy public et garde le viewer sur loopback.
Sinon conserver le tunnel SSH documenté. Ne jamais exposer Basic en HTTP public.

Tests supplémentaires : `tests/test_history_limits.py`, `tests/test_viewer_operations.cjs`
et cas DOM dans `tests/test_viewer_errors.cjs`. Vérifier d'abord en staging :
ces tests ne remplacent ni un navigateur réel ni un déploiement Docker/Nginx.

## Sorties OpenCode bornées et cache viewer (points 1 et 6 suivants)

Cette édition conserve les fonctions logs/viewer 1–6. Elle ne modifie pas
le timeout/annulation navigateur, les messages de téléchargement, le filtrage
des secrets ni l'archivage facultatif proposés séparément.

### Pipeline : stdout/stderr drainés, disque et lectures bornés

`run_task` utilise un pipe drainé par blocs de 64 KiB vers le log, sans accumuler
la sortie de processus en mémoire ni spool disque non borné.

| Variable (pipeline) | Défaut | Intervalle |
|---|---:|---|
| `OPENCODE_LOG_MAX_BYTES` | 33554432 (32 MiB) | 1024..67108864 |
| `OPENCODE_RETURN_MAX_BYTES` | 1048576 (1 MiB) | 256..4194304, <= plafond log |

Le plafond disque inclut le marqueur et **tous les retries d'un même fichier**.
Une petite réserve est gardée pour `[OUTPUT_LIMIT]`. Après dépassement, le
collector continue à drainer/jeter les octets : la commande n'est pas tuée
immédiatement et peut continuer à modifier le dépôt jusqu'à sa fin/timeout.
Le code de tâche devient **122**, sans retry ni succès ambigu, même si la
commande elle-même sort avec zéro. Les mécanismes de refus habituels empêchent
les tests/push de cette tâche ; ils ne restaurent pas automatiquement les fichiers.

Le tuple `run_task` retourne le petit log complet, sinon **sa fin bornée** avec
un avertissement. Le fichier contient le préfixe capturé : consulter le viewer.
Les extraits d'échec utilisent une lecture seek/read bornée (pas `read_text`).
Les commandes ECC dont le rapport dépasse la fenêtre retournée sont refusées
avec exit122, même si le fichier est encore sous le plafond disque : un verdict
partiel ne peut pas être accepté. Les gros rapports ECC peuvent donc exiger un
ajustement prudent du plafond mémoire.

Le service agent conserve sa limite existante 4 MiB par flux : un drapeau de
troncature distante provoque également exit122 pour OpenCode. Le transport
HTTP JSON est plafonné à 64 MiB, compte tenu de l'échappement JSON possible ;
il n'est pas un flux live. Reconstruire/recréer pipeline et agent ensemble.

Ces limites portent sur les fichiers stdout/stderr produits par `run_task`,
pas sur les fichiers écrits directement par l'IA dans son volume, ni sur
toutes les sorties npm/mvn. Elles ne sont ni quota de volume Docker, ni limite
CPU, ni nettoyage de secrets. Le helper historique de nommage IA reste
disponible pour anciens callers ; le pipeline principal nomme sans IA.

### Viewer : caches partagés et index local borné

- Catalogue partagé entre liste et métadonnées, expiration **1 seconde**.
  Changement d'identité/mtime/ctime du dossier invalide avant expiration ;
  la taille d'un log en cours peut rester ancienne jusqu'à une seconde.
- Index en mémoire des **seules métadonnées** stats/filtres ; reconstruit après
  modification inode/taille/mtime/ctime de l'historique. Maximum 10 000 records
  et 8 MiB sérialisés, sinon repli streaming complet : pas de lignes omises.
- Statistiques : LRU 32 clés (filtres, période, version historique), TTL
  1 seconde pour les fenêtres temporelles.
- La recherche API `q` dans le JSON entier reste en streaming ; elle n'est
  pas restreinte aux métadonnées indexées. Les pages conservent le JSON réel.
- Aucun cache des octets des logs, des identifiants ni de l'autorisation.
  Chaque lecture/téléchargement revalide fichier/confinement. `no-store` HTTP
  demeure ; les caches sont locaux au processus et disparaissent au redémarrage.

8 MiB est une borne du contenu sérialisé de l'index, **pas du RSS total Node**.
Les mises à jour froides, les gros historiques hors index et la recherche `q`
font encore des lectures synchrones : cette édition n'est pas une base indexée
persistante ni une garantie de montée en charge. Les lecteurs peuvent encore
être retardés par une reconstruction froide ; mesurer en staging.

### Validations et mesure locale

`tests/test_bounded_output.py` teste notamment sorties/lectures bornées,
retry unique, refus du rapport partiel, capture réelle via pipe, timeout,
lien/special file, fils parallèles et fermeture de descripteurs.
`tests/test_viewer_cache.cjs` exécute le serveur HTTP avec horloge/compteurs FS :
hits sans relecture, invalidation, LRU, fallback et accès refusé malgré cache chaud.

Des scripts de charge et de comparaison de versions (`load_viewer.py`,
`verify_limits.py`) avaient été livrés dans l'archive du correctif « Sorties
OpenCode bornées » ; ils ne font pas partie de cette édition : reconstituer au
besoin un test de charge local, sur fixtures temporaires sans tokens externes.
Ces outils ne constituent pas un SLA.


## Précontrôle obligatoire au lancement et serveur d'exécution borné

### Démarrage normal

`python main.py` (y compris `--issue` et `DRY_RUN=true`) exécute un
précontrôle bloquant **avant** `run_pipeline` : pas de verrou de run, heartbeat,
purge, récupération de tâches orphelines, modification GitLab, commande IA ou
préparation de branche tant que les checks critiques ne passent pas.
Aucun drapeau ni variable ne le désactive. Un refus de précontrôle renvoie **4** ;
les erreurs de construction de configuration/token manquant gardent **1**.
Un refus ne crée pas de ligne d'historique de run : consulter stdout/stderr.

Le contrôle vérifie :
- modèles, types de repos, timeouts et plafonds OpenCode ;
- confinement et présence de **tous** les repos configurés, racines Git et
  clés Git locales à risque ; pas de fetch, reset, clean, checkout ni commit ;
- droits data/logs/state, fsync et prise/libération de flock sur une sonde
  temporaire ; fichiers d'état réguliers, non liés, ouverts en lecture/écriture ;
- outils du pipeline et outils **dans le service distant** si utilisé ; sinon
  outils locaux ; AgentShield/gitleaks obligatoires seulement si configurés
  comme bloquants ; réglages/CLI E2E si activés ;
- accès GitLab en GET `/user` et projet de tâches, sans redirection ni lecture
  du corps de réponse ; aucune mutation et aucun appel Telegram ;
- service distant joignable, contrat v2, outils déclarés, absence de secrets
  du pipeline déclarés, racine DATA_DIR identique et limites explicites.
  Un service déjà occupé fait refuser le démarrage.

**Sondes :** des répertoires data/state/logs peuvent être créés, puis des fichiers
aléatoires mode 0600 y sont écrits/fsync/supprimés. Rien n'est écrit dans les dépôts ;
l'ancien nom fixe `.config_check_write_test` n'est pas utilisé. Les suppressions de
sondes utilisent le descripteur du répertoire ouvert, pas un chemin remplaçable.
Ce n'est donc pas un contrôle entièrement sans écritures sur les volumes.

En mode distant, `STATE_DIR` et `DATA_DIR` doivent être **disjoints** (ni ancêtre
ni descendant), sans liens ; l'état ne doit pas être dans un repo, même en local.
Le compose agent conserve `/state` exclusivement pour le pipeline. Vérifier les
montages réels : l'absence de secrets et les chemins annoncés dans `/health` ne
constituent pas une attestation de sécurité du conteneur.
En mode local, le fallback `STATE_DIR=DATA_DIR` reste autorisé, mais n'isole pas
l'état de l'IA locale. Flock exige un stockage local ; une sonde réussie ne prouve
pas que le volume est local et ne fournit pas de coordination distribuée.

Les travaux locaux sales sont conservés ; le refus de repo sale demeure dans la
préparation par tâche. Le précontrôle ne remplace ni AgentShield par tâche ni les
vérifications Git avant push. Il ne teste pas le fournisseur IA, les permissions
de push/MR, les branches distantes, ni une exécution Playwright réelle. Il vérifie
la présence de la configuration proxy si requise, **pas** sa politique réseau.
`--check-config` reste le diagnostic détaillé facultatif (sondes réseau,
notifications, branches, hardening) ; `--history` et `--stats` n'exécutent pas le
précontrôle. Les appels Python directs à `run_pipeline` ou `debug_task.py` ne
passent pas par cette garde de `main` : les intégrateurs doivent appeler
`run_startup_checks(config)` et refuser explicitement si False avant de lancer.

### Serveur HTTP d'exécution

Une seule commande est autorisée **globalement dans le processus serveur**, même
sur deux repos différents. Le mutex couvre l'exécution, le nettoyage des descendants
et le drainage des sorties : nécessaire au nettoyage subreaper global.
Pas de file d'attente : `/run` occupé => **503**, `Retry-After: 1`.
Le client actuel traite ce refus comme un échec, sans relancer automatiquement une
commande potentiellement mutante. Ne pas ajouter de retry aveugle après timeout.

| Variable service agent | Défaut | Plage |
|---|---:|---:|
| `AGENT_MAX_CONNECTIONS` | 8 | entier 2–64 |
| `AGENT_READ_TIMEOUT_SEC` | 5 s | 0,1–120 s |
| `AGENT_REQUEST_DEADLINE_SEC` | 15 s | 0,1–300 s |
| `AGENT_WRITE_TIMEOUT_SEC` | 10 s | 0,1–120 s |

Les réglages invalides empêchent le serveur de démarrer. Les connexions HTTP actives
sont plafonnées avant la création du thread de traitement ; saturation => 503 sans
file applicative. La file d'acceptation du noyau reste celle du serveur TCP, ce
n'est pas un quota de connexions de tout l'hôte.
Les threads HTTP et timers sont bornés par ces slots ; `/health` peut aussi être
refusé si tous les slots sont occupés. Aucune réservation de slot santé.

Lecture : délai d'inactivité + deadline totale **en-têtes et corps**, pour arrêter
les clients qui envoient très lentement. Corps inachevé => 400 ; timeout de corps
=> 408 si le client est encore joignable. Un timeout d'en-têtes peut simplement
fermer la connexion. Une requête par connexion, `Connection: close`.
La deadline de lecture est annulée avant une commande validée : elle **ne raccourcit
pas** son timeout d'exécution (maximum existant 86 400 s).
Le timeout d'écriture est un timeout socket d'inactivité, pas un budget total de
réponse. Déconnexion client : la commande en cours poursuit jusqu'à sa fin/timeout ;
pas d'annulation implicite, puis le mutex est libéré. Limites de sorties existantes
conservées (4 MiB de tail par flux serveur, drapeaux de troncature).

`GET /health` reste authentifié et n'exécute aucune commande. Il ajoute contrat
v2, racine, disponibilité des outils, limites et état occupé.
**Mettre à jour pipeline ET service agent ensemble** : un ancien serveur sans
contrat v2 est désormais refusé par le lancement normal. Recréer le service agent
après un changement de réglages (un simple restart ne recharge pas le compose).

### Validation et déploiement

Tests sur HTTP/socket réels locaux, subprocess locaux et fixtures GitLab GET ;
pas de build Docker, pas de déploiement ni d'essai GitLab/OpenCode réels.
Sauvegarder état/historique/logs, arrêter les exécutions existantes, reconstruire
l'image puis recréer agent/pipeline/viewer suivant votre compose.
Ne pas démarrer la nouvelle image en concurrence avec l'ancienne installation.
Faire `--check-config`, puis le premier lancement normal sur staging.
Le précontrôle est un instantané, pas une réservation atomique distribuée :
garder une seule installation active par projet de tâches.


## Filtrage des sorties et chaîne de build (points 4–5)

### Réduction des secrets dans les sorties
Les valeurs d'environnement dont le nom contient TOKEN, PASSWORD, SECRET, API_KEY,
ACCESS_KEY, PRIVATE_KEY ou CREDENTIAL sont masquées par `***` lorsqu'elles font au
moins **8 octets UTF-8**. Les réglages explicitement non secrets (`MAX_TOKENS`,
`SECRET_SCAN_ENABLED`, etc.) sont exclus. Les secrets supplémentaires de la commande
sont également pris en compte. Maximum : 256 valeurs, 64 KiB par valeur, 1 MiB cumulé ;
au-delà, démarrage/capture refusé sans imprimer ces valeurs.

La capture OpenCode et la capture distante filtrent **avant écriture ou sélection
de la fenêtre finale**. Un secret coupé entre blocs est retenu puis masqué ; le buffer
en attente est au plus la longueur maximale du secret moins un octet. Cela peut
retarder l'affichage des derniers octets jusqu'au prochain bloc ou à la fin.
Les plafonds portent toujours sur les octets bruts, retries inclus : une grande
sortie répétant des secrets ne contourne pas l'échec 122.

Les handlers du logging configuré, les résultats de tests, les notes GitLab, les
titres/descriptions de MR et les messages Telegram filtrent avant envoi ou
troncature. Les tokens fournis directement aux clients GitLab/Telegram sont pris
en compte pour leurs messages. Les sorties Git utilisées comme données internes
(hash, refs, configuration) restent intactes ; leurs extraits journalisés sont masqués.
Le prompt OpenCode complet n'est plus journalisé en DEBUG.

**Limites importantes :**
- secrets inconnus, transformations/encodages, valeurs de moins de 8 octets,
  clés présentes seulement dans un fichier, captures PNG et fichiers écrits
  directement par le code du dépôt ne sont pas garantis nettoyés ;
- les anciens logs ne sont pas réécrits ; vérifier/purger les archives exposées
  et révoquer tout secret ayant fuité, pas seulement supprimer sa trace ;
- filtrer une valeur dans un rapport peut modifier un texte métier : examiner les
  faux positifs, ne pas traiter le masque comme un verdict de sécurité ;
- les handlers ajoutés par un programme externe doivent ajouter `SecretLogFilter`
  eux-mêmes ; la capture mémoire brute des tests locaux n'est pas remplacée par
  ce correctif ;
- ne jamais transmettre la liste des secrets du pipeline au service distant.
  Celui-ci filtre les valeurs qu'il connaît localement ; le pipeline filtre les
  siennes à réception. Isolation, droits, TLS et scan gitleaks restent nécessaires.

### Bases immuables et dépendances Python verrouillées
Les bases externes de production, proxy et CI sont désignées par **digest** ;
`docker/base-images.json` conserve les références vérifiées sur les registres.
Un tag versionné peut être republié : il n'est pas immuable à lui seul.

Entrées éditables : `requirements.txt`, `requirements-dev.txt`,
`requirements-audit.txt`. Fichiers réellement installés :
`requirements.lock`, `requirements-dev.lock`, `requirements-audit.lock`.
Ils contiennent les dépendances transitives et hashes SHA-256 publiées sur PyPI.
Docker, image de test et CI utilisent `--require-hashes --only-binary=:all:`.
Il n'y a pas de repli silencieux vers une compilation source non verrouillée.

Versions directes corrigées après audit : requests **2.33.0**, python-dotenv
**1.2.2**, pytest **9.0.3**. Les autres versions directes sont conservées.
Pour travailler localement :
```sh
python3 -m pip install --require-hashes --only-binary=:all: -r requirements-dev.lock
```
Mise à jour explicite, avec uv 0.12.9 utilisé pour cette livraison :
```sh
uv pip compile requirements.txt --generate-hashes --universal --no-header -o requirements.lock
uv pip compile requirements-dev.txt --constraint requirements.lock --generate-hashes --universal --no-header -o requirements-dev.lock
uv pip compile requirements-audit.txt --generate-hashes --universal --no-header -o requirements-audit.lock
```
Revoir le diff et les hashes, auditer, puis relancer les tests. Une version absente
ou sans wheel compatible fait échouer l'installation. La régénération elle-même
résout les versions transitives et n'est donc pas censée produire automatiquement
le même fichier des mois plus tard ; c'est le lock commité qui sert de référence.

### Contrôles de vulnérabilités CI
`python-vulnerability-audit` audite les trois locks avec pip-audit verrouillé ;
constat ou erreur du scanner : job bloquant, sans exclusion de CVE.
Le job smoke construit également le proxy et fournit les archives des deux images.
`image-vulnerability-audit` analyse ces **images réellement construites** avec
Trivy épinglé, et bloque sur HIGH/CRITICAL ou erreur de base de vulnérabilités.
Les rapports sont conservés comme artefacts CI. Une base indisponible n'est pas
considérée comme une absence de vulnérabilités.

Ce contrôle peut révéler des vulnérabilités dans les bases Node/Alpine, npm ou
paquets OS existants : la livraison n'affirme pas que les images sont exemptes de
CVE. Corriger les versions concernées puis reconstruire, plutôt que désactiver
le garde-fou.

**Reproductibilité améliorée, pas build totalement hermétique :**
les dépôts APK restent évolutifs, les paquets OS ne sont pas tous verrouillés,
et les scripts d'installation/outils peuvent encore télécharger des composants.
Le lock npm et ses contrôles existants sont conservés. L'image de test utilise
l'image locale fraîchement construite via BASE_IMAGE, pas une nouvelle base externe.
Les hashes attestent l'archive attendue, pas l'innocuité de son code.

Reconstruire et recréer pipeline, service d'exécution et viewer ensemble.
Tester d'abord en staging. Aucun Docker build ni scan des images finales n'a été
réalisé dans l'environnement de préparation.


## Fiabilité du rafraîchissement navigateur

Le viewer utilise un ticket et un `AbortController` par panneau (catalogue,
contenu, statistiques et historique). Le délai de **10 secondes** couvre la
réception des en-têtes et la lecture du corps JSON. À expiration, le panneau
affiche une erreur sûre et libère son verrou de rafraîchissement. La sélection
d'un autre log, un nouveau filtre, une période/page différente, la navigation
entre vues et la pause annulent les demandes devenues inutiles. Une ancienne
réponse ou erreur ne peut pas écraser le nouveau panneau.

Après échec, les rafraîchissements automatiques d'un panneau attendent au moins
**2, 4, 8, 16 puis 30 secondes**, indépendamment des autres panneaux. Un succès
réinitialise ce délai ; le bouton Réessayer peut le contourner pour une erreur
réseau. Les en-têtes `Retry-After` valides de HTTP 429/503 sont respectés même
pour un réessai manuel, avec un plafond client de **5 minutes**. Le délai retenu
est indiqué dans le panneau. Les intervalles de polling peuvent ajouter quelques
secondes d'attente : ce ne sont pas des tâches temporisées à la milliseconde.

Un onglet masqué ne lance plus de rafraîchissement et annule ses demandes en
cours. Le retour reprend seulement la vue active, sans enlever la pause choisie
par l'utilisateur, ni perdre son filtre ou son curseur incrémental. Le départ
de page suspend également les demandes ; le retour du cache de navigation
(`pageshow`) réactive la vue. La pause du suivi ne suspend que le contenu :
le catalogue peut continuer à se rafraîchir si l'onglet est visible.

Le timeout repose sur la boucle JavaScript du navigateur : une page figée peut
retarder le traitement du timer. L'annulation est **côté client**, pas une
garantie que le calcul du serveur est interrompu. Le téléchargement natif reste
distinct de ces demandes API ; aucun nouveau mécanisme de téléchargement ou
de stockage n'est introduit.

### Mise à jour du viewer

Les formats d'historique, de log, les endpoints et la configuration restent
inchangés. Reconstruire l'image commune puis recréer le viewer autonome :

```sh
make build RUNTIME=v1
docker compose -f docker-compose.logs.yml up -d --force-recreate logs
```

Recharger ensuite la page navigateur. Cette correction ne nécessite pas le
redémarrage du pipeline/service d'exécution déjà à la version précédente.
Ne pas fusionner le compose du viewer avec celui du pipeline. Garder Basic auth
derrière HTTPS ou un tunnel pour l'accès distant. Les audits d'images bloquants
et les autres protections des livraisons précédentes sont conservés.


## Lot 29 — consolidations de sécurité issues de l'audit

Correctifs appliqués à la suite de l'audit de sécurité (rapport du 15/10/2026 :
0 constat critique/élevé, 1 moyen, 6 faibles, 2 info). Chaque recommandation de
l'audit (R1–R7) est tracée ici ; tests correspondants dans
`tests/test_lot29_audit.py` (`test_r1_…` à `test_r7_…`), anciens tests mis à jour quand le
comportement changeait volontairement.

- **R1 (moyen C1) — échec de la protection /proc BLOQUANT en mono-conteneur.**
  `deny_proc_inspection()` (PR_SET_DUMPABLE=0) empêche l'IA et ses tests de lire
  les secrets du pipeline via `/proc/<pid>/environ`. Son échec n'était qu'un
  avertissement : le run démarrait avec ses secrets lisibles. Désormais le run est
  refusé (code de sortie 4), sauf en **mode agent** (le code non fiable tourne dans l'autre conteneur, `/proc` local n'est plus la frontière) ou avec
  `ALLOW_UNPROTECTED_PROC=true` (contournement EXPLICITE pour le développement hors
  Linux). `debug_task.py` applique la même décision. La protection reste tentée dans
  tous les cas ; seule la décision change.

- **R2 (faible C2) — debug_task.py confiné comme le pipeline.** Le script de debug
  reconstruisait le chemin du dépôt par simple concaténation du label issue, sans
  confinement ni verrou, et ignorait ALLOWED_AUTHORS. Il passe maintenant par
  `_repo_dir_problem()` (nom simple, présent dans `GITLAB_REPOS`, dossier direct de
  `DATA_DIR`, pas un lien symbolique), respecte `ALLOWED_AUTHORS` (le prompt d'un
  auteur non autorisé ne devient pas une exécution IA sous prétexte de debug) et
  prend le verrou anti-exécution : plus d'IA de debug en parallèle d'un run.

- **R3 (faible C4) — écriture durcie des fichiers d'état.** Heartbeat, journal des
  issues rejetées et marqueur d'alerte watchdog utilisaient `write_text` simple :
  un lien symbolique posé sur ces chemins (l'IA travaille dans `DATA_DIR` et a pu
  écrire) aurait été suivi, et les fichiers naissaient en 0644. Ils partagent
  désormais `hardening.write_state_file()` : `O_NOFOLLOW` (ELOOP sur lien), mode
  0600 à la création ET sur un fichier existant (fchmod, les anciens fichiers sont
  resserrés au passage), écriture complète + fsync. L'historique, le verrou et les
  logs du pipeline utilisaient déjà ce style de motifs.

- **R4 (faible C3) — avertissement sur les secrets au nom atypique.** La liste de
  retrait d'environnement (`untrusted_env`) est nominative : un secret posé sous un
  nom hors liste (ex. `MY_SERVICE_TOKEN`) resterait visible de l'IA. Le précontrôle
  et `--check-config` signalent désormais TOUTE variable dont le nom ressemble à un
  secret (mêmes mots-clés que la redaction) sans être couverte — les NOMS seuls,
  jamais les valeurs — avec la liste où l'ajouter. Les réglages connus non secrets
  (`SECRET_SCAN_ENABLED`, `SECRET_SCAN_TIMEOUT_SEC` — un timeout gitleaks, pas un
  secret —, `MAX_TOKENS`...) sont exclus.

- **R5 (faible C5) — profil de sécurité affiché (décision produit).** Le quickstart
  reste volontairement le chemin le moins durci (rétrocompatibilité, essais) :
  `EGRESS_PROXY_REQUIRED`, `ECC_AGENTSHIELD_ENABLED` et `ALLOWED_AUTHORS` restent
  opt-in. En contrepartie, chaque `--check-config` et chaque précontrôle affiche un
  check « Profil de sécurité » listant les durcissements manquants et la variable à
  activer. Un déploiement réel doit viser le profil complet : réseau filtré,
  AgentShield actif, auteurs d'issues restreints, en plus du conteneur durci
  et du mode agent.

- **R6 (faible C6) — sonde Telegram sans redirections.** `check_telegram_bot`
  (`--check-config`) suit les redirections HTTP : une 30x aurait fait atterrir le
  token du bot sur une destination inattendue et masqué un reverse proxy mal
  configuré. `allow_redirects=False`, comme tous les autres appels réseau du pipeline.

- **R7 (faible C7) — plus aucun `sh -c` dans le codebase.** Le lancement
  d'AgentShield était le seul `sh -c` du projet (pour rediriger le rapport vers un
  fichier). `git_ops.run()` accepte désormais un descripteur `stdout` : la commande
  reste une forme en liste sans shell, la redirection est gérée par le pipeline,
  le fichier de rapport est ouvert `O_NOFOLLOW`/0600 et fermé/supprimé dans tous
  les cas. Le comportement (rapport complet, code de sortie conservé) est inchangé.

**Sortie de run** : le code 4 signifie désormais « précontrôle critique en échec OU
protection /proc indisponible en mono-conteneur ». **Variables ajoutées** :
`ALLOW_UNPROTECTED_PROC` (défaut `false` — ne poser à `true` que pour du développement
hors Linux, en conscience). Aucune migration : les fichiers d'état existants sont
resserrés en 0600 à leur prochaine écriture.

## Lot 30 — affichage paramétrable des commandes exécutées (débogage)

Besoin : comprendre **exactement quelle commande** le pipeline lance (tests
unitaires, E2E Playwright, git, IA) sans ouvrir les fichiers de log. La commande
était déjà redigée puis journalisée… en niveau DEBUG, donc invisible en
exploitation. Un seul interrupteur l'affiche désormais en INFO, dans la sortie
du run :

```dotenv
SHOW_COMMANDS=true    # ou 1/yes/on ; absent ou false = comportement antérieur
```

- **Ce qui est affiché** : chaque commande passée par `git_ops.run()` (git, npm
  test, mvn test, CLI Playwright de l'E2E de tâche...) sous la forme
  `[cmd] <commande> (cwd=<répertoire>)`, et la commande `opencode run` de la
  phase IA sous `[IA] Commande exécutée : ...` (prompt tronqué à 160 caractères
  par argument pour rester lisible).
- **Sans les secrets, par construction** : les valeurs sensibles voyagent par
  l'environnement assaini (`untrusted_env`), jamais par argv ; en plus, chaque
  argument passe par la redaction existante (tokens GitLab `glpat-...`,
  affectations `XXX_TOKEN=...`, entêtes `PRIVATE-TOKEN`) avant affichage. Un
  prompt d'issue qui contiendrait un token collé ne le remonterait pas.
- **`--check-config` reflète l'état** : une ligne « Affichage des commandes »
  indique si l'option est active, avec un rappel de la variable.
- **Usage recommandé** : activer le temps d'un débogage (ex. rejouer la commande
  E2E affichée à la main), puis désactiver — en exploitation normale, la ligne
  ajoute du bruit sans apport. Tests : `tests/test_lot30_affichage_commandes.py`.

La commande E2E de tâche affichée est exactement celle décrite au chapitre
« E2E ciblé sur la tâche Angular » : CLI local du repo, filtre regex ancré sur
les specs scellées, `--reporter=json --workers=1 --retries=0 --forbid-only
--trace=retain-on-failure --output <artefacts>`, env `CI=true` et
`TASK_E2E_BASE_URL` posés par le pipeline.

## Lot 31 — modèles IA dédiés aux actions ECC

Besoin : ne pas dépenser le même modèle (et le même budget) partout. Jusqu'ici,
toutes les actions ECC — revue de sécurité `/security`, relecture `/code-review`,
message de commit, `/build-fix` dans l'auto-correction — utilisaient le modèle
des tâches (`MODEL_DEV`), et `/build-fix` le modèle de correction (`MODEL_FIX`).
Cinq variables permettent désormais de leur donner à chacune le modèle voulu :

```dotenv
ECC_MODEL=opencode/big-pickle           # modèle de TOUTES les actions ECC (repli commun)
ECC_MODEL_SECURITY=opencode/big-pickle  # revue de sécurité /security
ECC_MODEL_REVIEW=opencode/big-pickle          # relecture /code-review
ECC_MODEL_COMMIT_MESSAGE=opencode/big-pickle  # message de commit Conventional Commits
ECC_MODEL_BUILD_FIX=opencode/big-pickle # /build-fix dans l'auto-correction des tests
```

- **Priorité par action** : variable dédiée (`ECC_MODEL_SECURITY`...) >
  `ECC_MODEL` > modèle historique de l'action (`MODEL_DEV` ; `MODEL_FIX` pour
  `/build-fix`). Une variable laissée vide ou absente retombe sur ce repli ;
  aucune n'est posée par défaut dans le code : sans elles, le comportement est
  strictement celui d'avant le lot 31. Les valeurs ci-dessus sont celles de
  l'exemple livré `.env.example` (lot 62).
- **Exemple** : un modèle « raisonneur » lent mais rigoureux pour la revue de
  sécurité, un modèle rapide et bon marché pour la relecture et le message de
  commit, un modèle fort pour corriger les builds — pendant que `MODEL_DEV`
  reste le modèle des tâches elles-mêmes.
- **Rien d'autre ne change** : mêmes prompts, mêmes commandes ECC
  (`--command security` / `code-review` / `build-fix`), même timeout
  (`ECC_SECONDARY_TIMEOUT_SEC`), mêmes garde-fous lecture seule ; le modèle
  effectif reste visible dans chaque ligne de log `[IA] Exécution de la tâche —
  modèle=…` et dans le `[autocorrect] … avec le modèle …`.
- **`--check-config` affiche le mapping effectif** : une ligne « Modèles IA des
  actions ECC » liste `security=…, review=…, commit_msg=…, build_fix=…`, qu'un
  modèle dédié soit posé ou en repli.
- Tests : `tests/test_lot31_ecc_models.py`.


## Lot 32 — reprise d'une issue (`--issue N --resume`)

Une tâche a déjà été traitée, mais la MR a été recalée en revue, les tests
tombent en CI, ou vous voulez simplement ajouter des consignes : au lieu de
repartir de zéro sur une nouvelle branche (comportement des runs normaux, qui
génèrent un nom de branche unique à chaque exécution), le mode reprise
**continue le travail existant**.

```bash
# 1. Remettre l'issue en file (le pipeline ne traite que les status::todo)
#    → dans GitLab : remplacez le label status::error / status::to_test par status::todo
# 2. (Recommandé) Précisez dans la description de l'issue CE QUE vous attendez
#    de cette reprise (« corrige le retour de revue », « les tests X échouent »…)
# 3. Lancez la reprise :
python main.py --issue 12 --resume
```

Ce que fait le mode reprise, étape par étape :

- **Même branche** : le nom de branche du run précédent de cette issue est
  retrouvé dans l'historique des runs (`.pipeline-history.jsonl` — runs ciblés ET runs de lot, dont les IIDs sont enregistrés). S'il est
  introuvable (historique purgé, première exécution), une branche
  **déterministe** `feat_resume_issue12` est utilisée : deux reprises
  successives tombent toujours sur la même branche. Le nom ne dépend PAS de la
  description ou du titre de l'issue — vous pouvez les modifier entre deux
  reprises sans casser la reprise.
- **Prompt enrichi** : avant l'IA, le travail déjà présent sur la branche est
  résumé (liste des commits `git log --oneline`, `git diff --stat` contre la
  branche de base) et ajouté à la fin du prompt avec la consigne de CONTINUER
  et ajuster l'existant, pas de recommencer. Branche encore vierge → prompt
  inchangé. C'est pour cela que modifier la description de l'issue est utile :
  l'IA reçoit le contexte du travail fait ET vos nouvelles instructions.
- **Branche à jour** : `create_or_checkout_branch` refusionne la branche de
  base (`main`) dans la branche de reprise avant le travail, comme pour un
  run normal.
- **Tests, commit, push** : identiques à un run normal (auto-correction ECC,
  scan de secrets, fichiers exclus…).
- **MR réutilisée** : la branche étant la même, `create_merge_request` se
  heurte au 409 de GitLab et réutilise la MR **ouverte existante** au lieu
  d'en créer un doublon (nouveau commit poussé = la MR se met à jour toute
  seule). Une MR fusionnée/fermée ne bloque pas : une nouvelle MR est créée
  sur la même branche.

Limites assumées :

- Si l'historique a été purgé ET que la branche précédente avait un nom
  généré (`feat_<slug>_<date>_<uuid>`), la reprise repart de la branche
  déterministe : les commits de l'ancienne branche ne sont pas repris
  automatiquement (récupération manuelle possible : `git merge <ancienne
  branche>` dans le repo, ou renommez l'ancienne branche en
  `feat_resume_issueN`).
- Le mode reprise est mon-repo-multitâche comme le mode ciblé : une seule
  issue (`--issue`), hors regroupement par Groupe.
- La description de la MR ouverte n'est pas réécrite : les nouvelles lignes de
  tâche apparaissent dans les commits et la revue, pas dans le texte initial
  de la MR.

Tests : `tests/test_lot32_reprise_issue.py`.


## Lot 33 — titre de MR généré comme le commit, revues dans la MR

Deux évolutions de la livraison, toutes deux **sans effet tant qu'ECC ne tourne
pas** (ni `ECC_COMMIT_MESSAGE_ENABLED`, ni `ECC_CODE_REVIEW_ENABLED`, ni
`ECC_SECURITY_REVIEW_ENABLED`, ni `SECRET_SCAN_ENABLED` avec constats) :
sans ECC, le titre et la description des MR restent strictement ceux d'avant.

### Le titre de la MR reprend le message de commit

Le titre était un générique sans information : `Auto: todo-backend - feat_x`.
Désormais, quand l'IA a généré un message de commit Conventional Commits
(`ECC_COMMIT_MESSAGE_ENABLED=true`), la MR porte **le même titre que le
commit** — `feat(api): ajoute /ping` — lisible dans la liste des MR, cohérent
avec l'historique git du dépôt, et directement exploitable par les outils qui
parsent Conventional Commits (commitlint, semantic-release).

- Le préfixe `MR_DRAFT_PREFIX` (`Draft: `) reste appliqué devant.
- Repli automatique sur l'ancien titre `Auto: {repo} - {branche}` quand ECC
  n'a pas produit de message exploitable (ou est désactivé).
- Le titre reste sous la limite GitLab (255 caractères), par sécurité.

### Les revues de code et de sécurité accompagnent la MR

Les rapports de relecture `/code-review`, de revue de sécurité `/security` et
le scan de secrets (gitleaks) étaient postés uniquement sur l'issue : le
relecteur devait aller les chercher au moment de juger la MR. Ils arrivent
désormais à **deux niveaux dans la MR** :

1. **Description** — une section résumé lisible d'un coup d'œil :

   ```markdown
   ### 🛡️ Revues automatiques

   Tâche(s) liée(s) : [#12](https://gitlab.exemple/groupe/taches/-/issues/12)
   - Revue de sécurité (ECC) : **PASS** ✅
   - Relecture de code (ECC) : effectuée — rapport complet dans les notes de la MR
   - Scan de secrets (gitleaks) : constats signalés — voir la note de discussion
   ```

2. **Notes de discussion de la MR** — les rapports complets (les mêmes que sur
   l'issue), en fil de discussion : le relecteur peut y répondre directement,
   et le verdict est visible au moment précis du merge.

Les notes sont postées sur la MR à chaque run qui la crée **ou la réutilise**
(reprise incluse : les revues du nouveau travail arrivent sur la MR existante). Une revue de sécurité FAIL **bloquante** ne produit pas de MR
(rien n'est poussé) : ses conclusions restent sur l'issue, seul canal possible.

### Revues dans la MR ou sur l'issue ? (analyse)

Les deux, avec des rôles distincts — c'est ce que le lot 33 applique :

- **La MR est l'emplacement principal**, car ces résultats portent sur le
  **diff**, pas sur la tâche : c'est exactement ce que le relecteur humain doit
  voir au moment où il décide du merge. GitLab place déjà ses propres résultats
  qualité/sécurité (widgets Code Quality, SAST) dans la MR — les revues ECC au
  même endroit respectent le réflexe du relecteur. L'issue, elle, se ferme à la
  livraison : les verdicts y seraient « enterrés » au moment où ils servent.
- **L'issue reste le journal d'exécution du demandeur** : tests, E2E, fichiers
  exclus, secrets, et les mêmes rapports ECC (rien n'y est retiré). Elle trace
  ce qui s'est passé par run, la MR concentre ce qui compte pour merger.
- **Quand il n'y a pas de MR** (tests en échec, secrets détectés, revue de
  sécurité FAIL bloquante), l'issue est le seul canal — comportement inchangé.
- En sens inverse, la description de la MR référence désormais les issues
  sources par **URL complète** (une référence `#12` pointerait vers l'issue 12
  du dépôt, pas du projet de tâches).

Rétrocompatibilité : aucune variable d'environnement nouvelle. Pour retrouver
l'ancien titre de MR, désactivez `ECC_COMMIT_MESSAGE_ENABLED` ; pour ne plus
publier les revues dans la MR, désactivez les revues elles-mêmes (elles ne
seraient alors plus disponibles nulle part).

Tests : `tests/test_lot33_titre_mr_et_notes.py`.

## Lot 34 — vérification du `.env` (`scripts/check_env.py`)

Le `.env` concentre tout ce qui peut empêcher un run de démarrer correctement :
un fichier jamais créé, un token oublié lors d'une installation, une variable
laissée vide, une faute de frappe silencieuse (la variable inconnue est
ignorée, son homonyme correct garde son défaut), ou encore une variable
renommée par une mise à jour. Jusqu'ici, ces problèmes n'étaient visibles
qu'au moment du `--check-config` — qui vérifie en plus les tokens RÉELS, les
accès réseau, les outils et les repos, mais suppose Docker et un `.env`
déjà chargé. Le lot 34 ajoute un premier niveau de vérification, statique et
sans dépendance :

```bash
python3 scripts/check_env.py        # vérifie .env (défaut : racine du projet)
python3 scripts/check_env.py --show # liste les paramètres obligatoires avec un exemple de valeur
python3 scripts/check_env.py --show --all   # + recommandées et optionnelles documentées
python3 scripts/check_env.py --json # rapport machine (CI, outillage)
python3 scripts/check_env.py --strict   # un avertissement suffit à faire échouer
make check-env                      # raccourci Makefile
```

### Ce qui est vérifié

1. **Existence et droits du fichier** — absent, le script explique comment le
   créer (`cp .env.example .env`) ; présent avec des droits permissifs (groupe
   ou autres en lecture), il rappelle `chmod 600 .env` : le fichier contient
   des tokens.
2. **Paramètres obligatoires présents et non vides** — `GITLAB_TOKEN` et
   `TELEGRAM_BOT_TOKEN` (sans eux, aucun accès API ni notification), avec
   pour chaque manque son rôle et un exemple factice. Cas particulier :
   `MODEL_DEV` et `MODEL_FIX`, dont l'absence applique le défaut du projet
   mais dont une valeur PRÉSENTE ET VIDE fait refuser le démarrage par le
   précontrôle — le script reproduit exactement cette distinction.
3. **Profil de sécurité** — les trois recommandations du README
   (« Sécurité ») : `ALLOWED_AUTHORS` rempli, `ECC_AGENTSHIELD_ENABLED=true`,
   `EGRESS_PROXY_REQUIRED=true`. Un avertissement, jamais un échec : mêmes
   sémantique et libellés que le check « Profil de sécurité » de
   `--check-config`.
4. **Hygiène du fichier** — variables obsolètes (`ECC_SECURITY_SCAN_ENABLED`
   et consœurs, retirées du projet : leur présence est sans effet et trompeuse),
   variables inconnues ni documentées ni cataloguées (faute de frappe
   probable), doublons (la dernière valeur gagne, comme docker compose) et
   lignes non analysables.

Le script lit les valeurs mais ne les affiche JAMAIS — ni en mode texte, ni en
JSON : seuls la présence, l'absence ou la vacuité sont rapportées, et les
exemples affichés (`--show`) sont des valeurs factices du catalogue. L'analyse
suit les conventions de `docker compose --env-file` : commentaires `#`,
préfixe `export` facultatif, guillemets simple/double retirés, commentaire en
fin de ligne (un `#` précédé d'un espace), dernière occurrence d'une clé
prioritaire. Codes de retour : `0` OK (avertissements tolérés), `1` échec
(fichier absent, obligatoire manquant/vide, ou `--strict` avec avertissement),
`2` option invalide.

Portée volontairement limitée : ce script ne remplace pas
`python3 main.py --check-config` (tokens réels, GitLab, Telegram, outils,
repos, E2E, AgentShield) — il répond vite et sans Docker à la question
« mon `.env` est-il complet ? ». Un test de garde vérifie que le `.env.example`
livré satisfait lui-même tous les paramètres obligatoires du catalogue, et que
la liste des variables obsolètes reste alignée sur celle de `config_check.py`.

Tests : `tests/test_lot34_check_env.py`.

## Lot 35 — audit « tout ce qui existe est documenté » (README ↔ code)

Recoupement inverse de cette documentation : chaque commande (`main.py`, `watchdog.py`,
`debug_task.py`, `smoke_test.py`, `scripts/check_env.py`), chaque cible du `Makefile`, chaque
script, chaque variable d'environnement lue par le code et chaque module de `opencode_pipeline/`
a été comparé au README, et les comportements documentés ont été rejoués (suite pytest complète,
lint Ruff, mypy, tests viewer Node, `--history`/`--stats`, watchdog, viewer en mode local). Ce lot
ne change **rien** au code : seuls des manques de documentation ont été comblés.

- **`scripts/upgrade-opencode.sh` documenté** (il ne l'était nulle part) : voir la section
  « Lockfile npm et Renovate ».
- **Cibles Makefile secondaires documentées** : `make egress-up` (proxy seul), `make agent-up RUNTIME=v1`
  (service agent seul), `make logs-down` (arrêt du viewer), `make test-image` (images sans
  exécution des tests).
- **Variables ajoutées à la table `.env`** : `OPENCODE_FAIL_FAST` (portée du retry) et
  `SECRET_SCAN_TIMEOUT_SEC` (timeout gitleaks) — déjà présentes dans `.env.example`, elles
  manquaient au README.
- **Section « Structure » complétée** : `startup_check.py`, `run_logs.py`, `bounded_log.py`,
  `output_redaction.py`, `task_e2e.py`, `task_e2e_evidence.py`, `tests_summary.py`,
  `gitlab_url.py` et `scripts/upgrade-opencode.sh` — leurs fonctionnalités étaient documentées,
  pas leurs fichiers.
- **Référence corrigée** : les scripts `validation/load_viewer.py` et `validation/verify_limits.py`
  cités dans « Validations et mesure locale » appartenaient à l'archive du correctif « Sorties
  OpenCode bornées » et ne font pas partie de cette édition — le texte le dit désormais.
- Compte de tests actualisé (« 1 400+ tests »).

Aucune variable ni comportement nouveau : aucune migration.

## Lot 36 — effort de raisonnement des modèles (`--variant`)

Besoin : que les modèles tournent **au maximum de leur effort de raisonnement**, sans réglage
manuel par appel. Vérification faite sur le binaire épinglé (`opencode-ai` 1.18.34, comme les
1.19.x récents) : `--effort` et `--reasoning-effort` n'existent pas — l'effort de raisonnement
passe par `--variant` (« provider-specific reasoning effort, e.g. high, max, minimal », voir
`opencode run --help`).

```dotenv
OPENCODE_REASONING_EFFORT=high   # défaut : au maximum
OPENCODE_EFFORT_FLAG=--variant   # nom du drapeau CLI, surchargable
```

- **Portée** : TOUS les appels IA — tâches (`MODEL_DEV`), auto-correction (`MODEL_FIX`, y
  compris `/build-fix`), revues ECC (`/security`, `/code-review`), message de commit,
  `debug_task.py`, et l'ancien helper de nommage de branche. En mode agent, la
  commande complète traverse le transport HTTP : le service `agent` exécute l'argv tel quel,
  aucun changement de son côté.
- **Valeur provider-specific** : transmise telle quelle (ex. minimal/low/medium/high/max/xhigh
  selon le modèle). Un modèle sans variante peut refuser le drapeau : poser
  `OPENCODE_REASONING_EFFORT=` (vide) le retire de tous les appels — comportement antérieur,
  effort laissé au fournisseur.
- **`--check-config` affiche l'état** : une ligne « Effort de raisonnement » donne la valeur et
  le drapeau effectifs (personnalisés ou défauts), comme pour SHOW_COMMANDS.
- **Drapeau mal formé** (sans `--`) : ignoré avec un avertissement unique, repli sur `--variant`
  — une erreur de réglage ne casse jamais les appels.
- SHOW_COMMANDS montre le drapeau dans chaque commande affichée, et le retry d'un
  appel IA rejoue exactement la même commande, effort inclus.
- Tests : `tests/test_lot36_effort.py`.

Aucune migration : le défaut `high` s'applique dès la mise à jour ; pour retrouver exactement
le comportement antérieur, `OPENCODE_REASONING_EFFORT=` (vide).

## Lot 37 — fiabilité de l'exécution : environnement, E2E, limite de débit, contrôles

Sept améliorations issues du retour d'exploitation, pensées ensemble : ce qui touche à
l'environnement ne doit pas partir en auto-correction, ce qui n'a pas pu s'exécuter ne doit
pas être confondu avec un test en échec, et une panne passagère de quota ne doit pas tuer
une tâche. Les fichiers concernés : `opencode_pipeline/env_failure.py`,
`opencode_pipeline/rate_limit.py` (nouveaux), `pipeline.py`, `task_e2e.py`,
`secret_scan.py`, `startup_check.py`, `config_check.py`, `opencode_runner.py`.

### 1. Sortie complète des tests dans un fichier

La note GitLab de test ne recopiait que les **1500 derniers caractères** (le bilan). Désormais
la sortie COMPLÈTE (stdout + stderr, déjà redigée) est écrite dans un fichier de log du run
(`phase=tests`, 0600, régularité viewer) ; la note garde son extrait lisible et ajoute
« Sortie complète : {lien viewer} ». Le message Telegram « tests échoués » porte aussi le lien.
Borne de sécurité : 64 Mo par fichier (au-delà, tronqué avec un marqueur). Un échec d'écriture
n'arrête jamais le run. Le fichier est écrit pour CHAQUE repo testé, succès compris.

### 2. Pas d'auto-correction sur une panne d'environnement

L'auto-correction envoie l'erreur des tests à `MODEL_FIX`, qui modifie le code. Sur une panne
d'environnement, cela « corrigerait » du code sain et brûlerait le budget d'essais. Le
classifieur `env_failure.classify_env_failure()` reconnaît, sur la fin de la sortie :

- **disque plein** (`ENOSPC`, « No space left on device ») ;
- **registre npm inaccessible** (code réseau `ETIMEDOUT`/`ECONNREFUSED`/... à moins de 200
  caractères d'une URL `registry.npmjs.org`, ou « npm error network ») — un lockfile
  désynchronisé (`EUSAGE`) ou un JSON cassé (`EJSONPARSE`) restent des bugs corrigibles ;
- **navigateur indisponible** (« No usable sandbox », lancement Playwright impossible,
  `DevToolsActivePort`, dépendances système manquantes) — un crash navigateur faute de
  mémoire reste classé OOM (consulté en premier) ;
- **dépôt Maven inaccessible** (`Could not resolve dependencies`, `Non-resolvable POM`) ;
- **paquet npm manquant** : `Cannot find module 'lodash'` (nom NU). La distinction clé :
  un **import relatif** manquant (`Cannot find module './utils'`, `'@/...'`) est un BUG DU
  CODE confié à l'IA, comme avant. Si les deux apparaissent, le bug relatif l'emporte.

Dans ces cas : `attempts=0`, statut de repo `tests_env_failed`, note issue dédiée (causes
typiques + distinction paquet/import relatif), message Telegram « Panne d'environnement ».
La boucle s'arrête aussi si une panne d'environnement apparaît APRÈS une tentative de
correction. La distinction est rappelée au modèle dans le prompt de correction et dans
`opencode_pipeline/agent_rules.md` (section Tests).

**Message simulé par un test ≠ panne (lot 72)** : un test peut IMPRIMER lui-même le message
d'environnement (nom de cas « should handle ENOSPC », assertion, journal de l'application sous
test) sans que rien ne bloque. Signe qui ne trompe pas : le runner produit son VERDICT après la
dernière occurrence du message (« Tests: 1 failed, 5 passed », « 2 passing / 1 failing », résumé
pytest...). Dans ce cas l'échec final est un bug de code : le classifieur renvoie None et
l'auto-correction SE LANCE (avant : `attempts=0`, budget brûlé sur du code sain). Ce garde-fou
s'applique aux familles disque plein et registre npm ; un message réellement bloquant termine la
sortie (installation npm, écriture du rapport) : rien après lui, aucune famille desserrée. Les
formats de verdict couverts : jest/vitest/mocha/pytest ; un runner non couvert conserve le
comportement antérieur (le doute ne desserre jamais la famille).

### 3. E2E : « n'a pas pu s'exécuter » ≠ « un test échoue », cause dans Telegram

Avant : tout échec E2E était « échoué ou indisponible », et Telegram ne disait même pas
pourquoi. Désormais `task_e2e.e2e_status()` distingue :

- `failed` (code 1) — le run Playwright a eu lieu et le rapport JSON montre des tests en
  échec ou ignorés : « 2 test(s) Playwright en échec sur 1 spec(s) — premier échec : … » ;
  statut de repo `task_e2e_failed`, note « Corrige le test ou l'application » ;
- `unavailable` (code 2) — setup impossible, spec absente/falsifiée, timeout, rapport
  illisible, navigateur absent : « E2E : non exécuté — No usable sandbox… » ;
  statut de repo `task_e2e_unavailable`, note « Vérifie l'environnement ».

Dans les deux cas, le message Telegram porte la CAUSE (extrait déjà redigé, borné à 400
caractères) et le récapitulatif de fin de run affiche les deux libellés distincts.

### 4. Limite de débit → remise en `status::todo` avec délai anti-boucle

Un échec de tâche dont la sortie ressemble à une limite de débit (détection existante
d'`opencode_runner.classify_failure` : 429, « rate limit », quota...) ne part plus en
`status::error` : la tâche est remise en `status::todo` (module `rate_limit.py`, état dans
`STATE_DIR/.pipeline-rate-limit.json`, écriture durcie 0600) et reprise par un run ultérieur.
La note d'issue renvoie à la reprise de branche du lot 32 : `python3 main.py --issue N
--resume`. Deux garde-fous anti-boucle :

- **délai** : `TASK_RATE_LIMIT_BACKOFF_SEC` (défaut 600 s) — une issue remise en file
  n'est reprise au plus tôt qu'après ce délai (le mode ciblé `--issue N` prime) ;
- **plafond** : `TASK_RATE_LIMIT_REQUEUE_MAX` (défaut 3) remises par issue et par fenêtre
  glissante de 6 h — au-delà, retour à `status::error` définitif : un humain doit intervenir.

```dotenv
TASK_RATE_LIMIT_REQUEUE_MAX=3
TASK_RATE_LIMIT_BACKOFF_SEC=600
```

### 5. Contrôles de démarrage (précontrôle, non bloquants)

Trois nouveaux checks en fin de `startup_checks()`, jamais bloquants (un modèle lent ou un
navigateur capricieux ne doit pas refuser le run) :

- **Version d'opencode** : si un modèle configuré commence par `opencode/`, le binaire
  qui exécute réellement ces modèles est sondé (`opencode --version`, version affichée,
  absent/échec = avertissement avec code de sortie et extrait de sortie). En mode agent
  (`AGENT_RUNNER_URL`), la sonde interroge le SERVICE agent (l'exécution des tâches s'y
  fait) : sonder le binaire local du conteneur pipeline, jamais utilisé pour une tâche,
  produisait un faux négatif à chaque démarrage ;
- **Sonde de modèle** (opt-in `MODEL_PROBE_ENABLED=true`, timeout `MODEL_PROBE_TIMEOUT_SEC`,
  défaut 90 s) : un appel minimal (« réponds OK ») via `opencode_runner.probe_model()`,
  dans un dossier temporaire, vérifie que le provider répond avant les tâches longues ;
- **Sonde Chromium** (opt-in `CHROMIUM_PROBE_ENABLED=true`, timeout
  `CHROMIUM_PROBE_TIMEOUT_SEC`, défaut 120 s) : lancement RÉEL d'un Chromium headless via le
  Playwright du repo Angular (`task_e2e.chromium_probe_command()`), un check par repo — la
  simple présence du binaire ne détecte ni sandbox cassé, ni `/dev/shm` saturé, ni
  dépendances système manquantes.

### 6. .gitignore, clés en clair dans opencode.json, deux options

- **`.gitignore`** du projet complété : `node_modules/`, `dist/`, `coverage/`,
  `*.tsbuildinfo`, `*.log`, `*.tmp`, `.DS_Store` en plus des entrées existantes.
- **Clés en clair dans `opencode.json`** : `secret_scan.scan_opencode_json()` lit la config
  opencode du repo (racine ou `.opencode/`, JSONC compris) et signale toute clé
  ressemblant à un secret (`apiKey`, `token`, `password`, `clientSecret`…) portant une
  valeur littérale (références `${VAR}`, gabarits `{{ }}`, masques `xxx` tolérés). gitleaks
  ne voit que le DIFF : une clé déjà committée lui échappait. Jamais de valeur citée — seuls
  le fichier et le chemin de clé. Bloquant selon `SECRET_SCAN_BLOCKING` (statut
  `secret_detected`), note sinon. Coupé avec `SECRET_SCAN_ENABLED=false`.
- **Liste blanche locale (optionnel)** : `STATE_DIR/.pipeline-secret-allowlist`, un RuleID
  gitleaks par ligne — les constats de ces règles sont tolérés SUR CE DÉPLOIEMENT
  (faux positifs connus). La config du repo (`.gitleaksignore` écrit par l'agent) reste
  ignorée. `--check-config` affiche le nombre de règles actives.
- **Intégrité du dossier ECC (optionnel, `ECC_INTEGRITY_CHECK=true`)** : à chaque
  `--check-config`, empreinte SHA-256 de tous les fichiers de `OPENCODE_CONFIG_DIR`
  (prompts, commandes, plugins exécutés par le pipeline) comparée à la baseline
  `STATE_DIR/.pipeline-ecc-baseline.json`. Premier appel : baseline créée. Toute
  différence est un avertissement (mise à jour légitime à réinitialiser, ou compromission).

### 7. Documentation, test de dérive, journal des lots, Git et CI

- **Table `.env`** : 7 nouvelles variables documentées (§ 4-6) ; `SHOW_COMMANDS`
  rejoint les exemples commentés de `.env.example`.
- **Test de dérive** (`tests/test_env_drift.py`, job CI dédié `env-drift`) : chaque variable
  consommée par le code (Python + log-viewer.js) doit être documentée dans un `.env*.example`
  ou listée avec justification (variables techniques, variables lues via constantes) ;
  réciproquement, aucune variable fantôme dans les exemples. L'audit manuel du lot 35
  devient un test automatique.
- **Journal des lots** : `LOTS.md` à la racine — un résumé par lot, avec renvois README.
- **Git et CI** : `.gitignore` (§ 6) ; nouveau job CI `env-drift` (rapide, visible sans
  attendre la suite complète) ; le même test tourne dans le job `test`.
- Tests : `tests/test_lot37_env_failure.py`, `tests/test_lot37_rate_limit.py`,
  `tests/test_lot37_tests_log_and_e2e.py`, `tests/test_lot37_startup_and_secrets.py`,
  `tests/test_env_drift.py` (68 nouveaux, 1501 au total).

## Lot 38 — modèle d'auto-correction par défaut (`MODEL_FIX`)

L'ancienne valeur de test de `MODEL_FIX` est retirée de tout le projet :
`MODEL_FIX` vaut désormais par défaut `glm-flash/glm-5.3-flash`, le même modèle que
`MODEL_DEV` (et `MODEL_BRANCHE`). Les trois modèles par défaut du pipeline sont donc
homogènes, et plus aucune trace de l'ancienne valeur de test ne subsiste — code
(`config.py`), `.env.example`, `scripts/check_env.py --show`, table `.env` du README
et tests (`tests/test_lot31_ecc_models.py`, constante `FIX`).

Le principe d'un modèle distinct pour l'auto-correction reste valable et documenté :
en cas d'enlisement, poser `MODEL_FIX` sur un modèle différent de `MODEL_DEV` donne
un second regard sur l'erreur qui bloque la boucle. Les commentaires du code, de
`.env.example` et la description `check_env` reformulent ce conseil à la place de
l'ancienne mention « volontairement différent », devenue inexacte.

Aucune nouvelle variable, aucun comportement nouveau : la valeur par défaut seule
change (surchargeable par `MODEL_FIX` exactement comme avant). La suite de tests
reste verte sans ajout (les tests posent explicitement leurs modèles).

## Lot 39 — sorties partielles conservées au timeout des sous-processus

Défaut reproduit : au timeout, le pipeline détectait l'expiration et retournait bien
le code 124, mais perdait parfois les sorties produites avant l'interruption. Trois
causes exactes, identifiées dans `procgroup.py` avant toute modification et
démontrées par exécution :

1. **Perte totale via `except ValueError`** : le décodage strict du mode texte lève
   `UnicodeDecodeError` quand un processus tué par le SIGKILL laisse une séquence
   multi-octets coupée (ou des octets invalides) dans un tube. Or `UnicodeDecodeError`
   hérite de `ValueError` : le `except ValueError` de `_drain` (« tubes déjà fermés »)
   l'avalait et renvoyait `(None, None)` — toute la sortie partielle disparaissait,
   de façon déterministe dans ce cas.
2. **Exception hors contrat sur le chemin nominal** : le même décodage strict levait
   `UnicodeDecodeError` sur une sortie invalide même sans timeout (le contrat
   documenté est : `TimeoutExpired`, `FileNotFoundError`, `OSError`).
3. **Sortie partielle en bytes en mode texte** : quand un descendant sorti du groupe
   garde le tube ouvert, la sortie partielle du `TimeoutExpired` restait en bytes.

Correctif (`procgroup.py` seul ; contrat public inchangé — mêmes arguments, même
valeur de retour, codes 124 préservés) :

- `UnicodeDecodeError` est interceptée sur le chemin nominal ET dans le drain : les
  données déjà lues sont restituées depuis les tampons internes de `Popen`
  (`_fileobj2output`, accès défendu par `getattr`, repli dégradé si CPython le
  renomme) et décodées avec `errors="replace"` — jamais de crash d'encodage,
  jamais de perte ;
- la sortie partielle est décodée en mode texte (`str`), traduction `\r\n`→`\n`
  incluse, avec le jeu de caractères du tube ;
- la course `wait()`/EOF est couverte : l'exception du drain peut venir de `wait()`
  après la lecture complète, sans attacher les données — un dernier `communicate()`
  sur tubes fermés restitue tout ce qui a été lu, sans risque de blocage ;
- aucun doublon : le résultat du drain REMPLACE la sortie partielle de l'exception,
  il ne s'y concatène pas ; les limites de taille des appelants (BoundedLog,
  `MAX_OUTPUT` du service agent, fenêtres de lecture) sont inchangées ;
- nettoyage inchangé et retesté : SIGTERM→SIGKILL du groupe, tue des escapees
  (setsid), récupération du processus, fermeture des tubes — y compris quand un
  enfant garde stdout/stderr ouverts.

Tests : `tests/test_lot39_partial_output.py` (12 nouveaux — sortie partielle texte/
binaire, séquence coupée et octets invalides au timeout ET au succès, descendant
setsid gardant le tube, volume au-delà du tampon du pipe, absence de doublon,
récupération des tampons internes, interruption pendant la collecte, commande
suivante sans fuite de descripteurs). Les trois régressions citées du défaut
(`test_agent_limits`, `test_bounded_output`, `test_lot2_audit`) passent ; suite
complète : 1 515 tests verts, ruff et mypy sans erreur.

## Lot 40 — contrôle de l'intégrité des tests et du code publié

Avant ce lot, la détection des modifications de tests (garde-fou d'auto-correction) informait
sans influencer la décision de publication : un fichier de test affaibli pouvait être poussé, et rien ne
garantissait que le contenu publié soit celui qui a été testé. Le lot 40 branche la détection dans la
décision et ajoute une empreinte du contenu — le détail opérationnel est dans
« Barrière de publication » (section Sécurité) :

- nouveau module `publish_gate.py` : classification du diff publié (code, tests, configuration de test,
  scripts de validation, CI, dépendances, sensible, chemins inhabituels ; lot 81 : config d'agent
  `config_agent`, non négociable), politique `block`/`allow` avec
  exceptions par globs (`PUBLISH_TEST_CHANGE_ALLOWED_PATHS`), rapport JSON structuré dans STATE_DIR
  (`.pipeline-publish-report-<repo>.json`, toujours recalculé côté pipeline — jamais lu du dépôt cible),
  notes d'issue « Publication bloquée » / « Publication invalidée », alertes Telegram et statuts de repo
  `publication_blocked` / `publication_invalidated` correspondants ;
- `pipeline.py` photographie l'état de départ de chaque repo (`git write-tree`, juste après la préparation
  de branche, avant toute IA) et appelle `evaluate_publication` avant chaque push : une modification de
  test par l'auto-correction bloque désormais le push en mode `block`, au lieu d'être seulement signalée ;
- `git_ops.py` : `commit_and_push` accepte `expected_tree` et lève `PublicationMismatch` AVANT tout commit
  si l'index a changé depuis la validation — ou si l'empreinte devient incalculable. Le contrat des codes
  de retour existants est inchangé ;
- `config_check.py` : check « Politique de publication » — valeur de mode inconnue signalée (le pipeline
  applique `block`, échec fermé), mode `allow` et empreinte désactivée affichés comme choix explicites de
  l'opérateur ;
- nouvelles variables : `PUBLISH_TEST_CHANGE_MODE`, `PUBLISH_TEST_CHANGE_ALLOWED_PATHS`,
  `PUBLISH_INTEGRITY_CHECK` (table « Configuration » ci-dessus et `.env.example`).

Tests : `tests/test_lot40_publish_gate.py` (48 — classification sur chemins et contenus réels, dépôts git
de bout en bout : test modifié et assertion supprimée sans marqueur de skip, config de test, workflow CI,
scripts de validation, code applicatif normal, renommage → suppression + ajout, lien symbolique réel,
mutation du dépôt entre la validation et le push, panne du calcul d'empreinte, staging incertain, baseline
manquante, tests obligatoires non passés, rapport JSON, constat de sécurité tracé, neutralisation de la
politique impossible depuis le dépôt, choix visibles dans `--check-config`) plus 2 tests d'intégration
`_test_commit_push` (publication bloquée avant commit, publication invalidée). Suite complète : 1 565
tests verts, ruff et mypy sans erreur.

## Lot 41 — état durable du run et reprise après interruption

Avant ce lot, un run tué brutalement (SIGKILL, panne machine, OOM) ne laissait AUCUNE trace :
l'historique n'est écrit qu'en fin de run (best-effort), et une issue restée en `status::to_test`
après un crash pendant commit/push/MR n'était jamais récupérée (seules les `status::in_progress`
l'étaient). Il était aussi impossible de distinguer « le push a échoué » de « le push a réussi mais
la réponse locale a été perdue » — les deux états exigent des décisions opposées.

Le lot 41 ajoute un état durable du run courant, sans migrer le stockage (le JSONL append-only +
les fichiers d'état + flock suffisent pour une instance unique — évaluation faite, SQLite/PostgreSQL
inutiles ici) :

- nouveau module `run_state.py` : un fichier `.pipeline-run-state.json` dans STATE_DIR, écrit
  ATOMIQUEMENT (temporaire + fsync + `os.replace`, mode 0600, un lien symbolique posé sur le fichier
  est remplacé et non suivi) à chaque transition confirmée — `tasks_selected`, `branches_ready`,
  `agent_started`/`agent_finished` (par issue), `status_to_test_confirmed`, `tests_attempted` /
  `tests_validated` / `tests_finished` (par repo), `push_attempted` / `pushed` / `mr_created` (par
  repo). Le fichier n'existe que PENDANT le run : supprimé à la fin propre, sa présence au démarrage
  suivant prouve un run tué. Sous le verrou principal, deux reprises simultanées d'une même tâche
  sont impossibles : la seconde est refusée avant de toucher au moindre état ;
- chaque exécution a son `run_id` stable (le même que les logs et l'historique) et chaque tentative
  son `attempt_id` distinct + un `attempt_no` lisible (1 + nombre d'archives « interrupted » pour la
  même cible), reporté dans les enregistrements d'historique ;
- récupération au démarrage (sous le verrou, avant tout le reste) : le fichier d'un run précédent tué
  est archivé dans l'historique sous `outcome="interrupted"` (même `run_id`, dernière étape confirmée,
  actions en suspens), l'opérateur est prévenu sur Telegram, puis le fichier est effacé. Rien n'est
  jamais écrasé : l'historique des tentatives s'accumule (tentative 1, 2, 3...) ;
- politique explicite des états ambigus (décisions loguées, archivées et testées) :
  - `agent_started` sans `agent_finished` : travail partiel possible — AUCUNE relance automatique de
    l'IA ; les issues restées `in_progress` partent en `error` par la récupération d'orphelines
    existante, et `--issue N --resume` permet de reprendre le travail existant ;
  - `push_attempted` sans `pushed` : VÉRIFICATION en lecture seule via l'API GitLab
    (`GitLabClient.branch_exists`, nouveau) — branche présente : « le push a probablement eu lieu,
    vérifier la MR » ; absente : « le push n'a pas eu lieu » ; vérification impossible : « décision
    laissée à l'opérateur ». Dans les trois cas, le constat est archivé et rien n'est relancé ;
  - fichier d'état tronqué/malformé : archivé comme `interrupted/malformed`, le run repart propre —
    un état inexploitable ne bloque jamais le pipeline ;
  - divergence locale/GitLab (issue déjà remise en `todo` par un humain pendant l'interruption) :
    la décision humaine est respectée — aucun label distant n'est modifié par la récupération ;
- une erreur GÉRÉE (statut non confirmé, tests en échec...) n'est pas une interruption : fin propre,
  fichier supprimé, aucune archive — seul un arrêt brutal (ou un signal) laisse un état derrière lui.

Aucune nouvelle variable de configuration : le fichier vit dans STATE_DIR comme les autres états.
Tests : `tests/test_lot41_durable_state.py` (29 — écriture atomique et tolérance aux pannes de
remplacement, lien symbolique remplacé et non suivi, borne de phases, `attempt_no` cumulé, archives
`interrupted` avec dernière étape confirmée et actions en suspens, réconciliation push
présent/absent/indécis sans la moindre action distante, état malformé et vide, historique incomplet,
verrou ancien format périmé, interruptions simulées après chaque étape importante (sélection, IA,
fenêtre commit+push, après push avant MR, mise à jour de statut), erreur gérée ≠ interruption, deux
tentatives simultanées, reprise d'une tâche déjà terminée, divergence locale/GitLab, tentatives
consécutives numérotées). Suite complète : 1 594 tests verts, ruff et mypy sans erreur.

## Lot 42 — opérations GitLab idempotentes et réconciliation distante

Avant ce lot, la reprise d'un run après un incident réseau pouvait créer des doublons :
`create_merge_request` réessayait d'abord son POST (une MR créée juste avant un timeout
n'était retrouvée que par le 409 du second essai), un push dont la réponse était perdue
n'était réconcilié qu'AU DÉMARRAGE du run suivant mais jamais pendant le run
qui subissait l'erreur — l'issue recevait alors une note « le code n'a pas été poussé »
fausse si GitLab avait appliqué le push — et les erreurs d'authentification ou les rejets
(non fast-forward) étaient relancés comme si une répétition pouvait les corriger. Le lot
42 rend chaque opération distante idempotente : une reprise ne crée jamais une deuxième
MR, ni un push fantôme, ni une boucle infinie.

### Identités stables (point 1)

- une TÂCHE reprise est identifiée par l'IID de l'issue : la branche de reprise est
  déterministe (`feat_resume_issue{IID}` — pas d'horodatage, pas d'aléa), donc
  deux reprises tombent sur la même branche ;
- une MR attendue est identifiée par le triplet (projet, branche source, branche cible) —
  GitLab garantit l'unicité des MR ouvertes par paire ; le pipeline journalise chaque
  opération sous `op=mr:projet:source->cible` / `op=push:projet:branche` (sans jamais
  exposer de jeton : redaction conservée, testé).

### Stratégie par opération (points 2, 3, 7, 8)

| Opération | Avant d'écrire | Après un résultat ambigu | Après un échec certain |
|---|---|---|---|
| `create_merge_request` (POST non idempotent) | recherche en LECTURE SEULE des MR ouvertes de la branche source : compatible → réutilisée ; même source mais AUTRE cible → refus explicite (`GitLabError`, aucune création en silence) | réconcilier D'ABORD : MR trouvée → réutilisée ; recherche possible et MR prouvée absente → nouvel envoi (borné à 3) ; recherche impossible → échec, JAMAIS de réécriture | 409 sans MR trouvable → échec explicite |
| `post_note` / note de MR (POST) | redaction du contenu | jamais renvoyée après un timeout de lecture (la note a pu être créée) ; renvoyée seulement si la connexion n'a jamais été établie ou sur un 429 | — |
| `set_status` (PUT labels, idempotent) | — | rejoué librement (même état final) | 4xx non transitoires : échec immédiat |
| `git push` (seule écriture git) | le commit n'est JAMAIS refait ; rejouer un push identique est sans effet si le premier a abouti | reprise bornée (3 essais) UNIQUEMENT sur erreur transitoire, puis réconciliation : SHA de la branche distante (`branch_head`) comparé au HEAD local | rejet / auth / permanent : pas de nouvel essai |
| notification Telegram (POST) | — | renvoyée seulement si la connexion n'a jamais été établie ou sur un 429 (après la temporisation demandée) ; JAMAIS après un timeout de lecture | perte assumée, loguée, jamais dupliquée |

### Classification des erreurs (point 4) et temporisations (points 5-6)

- `gitlab_client.error_kind()` classe chaque erreur : `auth` (401/403 — une répétition
  ne corrigera jamais un jeton expiré), `rate_limited` (429), `transient` (réseau,
  timeout, 5xx), `conflict` (409), `permanent` (autre 4xx) ;
- `git_ops.classify_push_failure()` fait le même travail pour la sortie de git :
  rejet (non fast-forward, branche protégée, hook), authentification, réseau, permanent ;
- reprises avec temporisation PROGRESSIVE (2 s → 4 s → 8 s, plafond 60 s) et JITTER
  (aléa de 25 %) pour désynchroniser deux workers qui subiraient la même panne ;
- un `Retry-After` porté par un 429 (GitLab comme Telegram, `parameters.retry_after`)
  REMPLACE l'attente calculée, plafonné (60 s côté GitLab, 30 s côté Telegram) — le
  serveur a la parole, le pipeline ne reste jamais bloqué des minutes.

### Réconciliation du push pendant le run (points 3 et 8)

Un push en échec n'est plus automatiquement « un push qui n'a pas eu lieu ». Après
classification, si l'erreur est transitoire (le serveur a PU l'appliquer), le pipeline
vérifie EN LECTURE SEULE la branche distante (`GitLabClient.branch_head`, SHA compris)
et la compare au HEAD local :

- `present` au SHA local → **push confirmé** : le flux continue normalement vers la MR,
  la phase `pushed` est marquée « confirmé par réconciliation » — aucune réécriture ;
- `absent` → le push n'a pas eu lieu : échec déclaré avec la preuve dans la note ;
- `present` à un AUTRE SHA → le push courant n'est pas arrivé (contenu antérieur
  présent) : note explicite, décision humaine ;
- vérification impossible (API momentanément indisponible) → verdict **indécis** :
  « Ne relance pas sans vérifier : une MR a pu être déjà créée » — aucune écriture.
  Un rejet git certain (conflit, auth) ne déclenche même pas la réconciliation.

### Notifications : « au plus une fois », sans promesse exactement-une (point 9)

Le canal Telegram ne permet pas de distinguer un message livré d'un message perdu après
un timeout de lecture. Politique assumée : éviter les doublons quand c'est DÉTECTABLE
(connexion jamais établie, 429, 400 Markdown), ne JAMAIS renvoyer après un envoi dont la
réponse est perdue, et ne pas prétendre garantir une livraison exactement une fois — le
récapitulatif de fin de run (bypass du rate-limit) fait foi.

Le Markdown legacy de Telegram refuse un message entier dès qu'une entité (`*`, `_`,
backtick) n'est pas appariée — cas concret : l'underscore de `merge_requests`, présent
dans toute URL de MR GitLab, injectée hors code span. Le récapitulatif est donc construit
sûr par construction (URL de MR en lien Markdown, chemin de patch en code span, URL du
viewer en lien), et l'envoi détecte au préalable un texte vraisemblablement invalide
(comptage des entités hors code spans et cibles de liens) pour partir sans mise en forme
plutôt que d'aller chercher un 400 certain — le repli 400 existant reste la dernière
ligne de défense. Dans tous les cas la notification part, parfois simplement sans gras.

### Journalisation (point 10)

Chaque réconciliation est journalisée avec son identifiant d'opération (`op=mr:...`,
`op=push:...`), son verdict et sa raison (« créée par une tentative dont la réponse a
été perdue », « MR déjà ouverte (409) », « MR créée avant une erreur 5xx »...). Aucune
chaîne ne contient de jeton : le test `test_reconciliation_logs_operation_id_and_never_the_token`
fait échouer une réconciliation avec un jeton présent dans l'exception réseau et vérifie
son absence des logs.

Tests : `tests/test_lot42_gitlab_idempotence.py` (53 — les 11 scénarios obligatoires de
la consigne sur des doubles déterministes : push réussi à réponse perdue, MR créée à
réponse perdue, MR existante sur la bonne branche, MR existante incompatible, 429 +
Retry-After (client et Telegram), 500 transitoire, 401/403, conflit de branche sans
boucle, deux workers sur la même issue (une seule MR), notification à réponse perdue,
réconciliation API indisponible ; plus la classification, le backoff progressif + jitter
plafonné, `branch_head` tri-état, la réponse 2xx illisible réconciliée, la journalisation
sans jeton et l'identité stable des reprises). Aucun test ne contacte un GitLab réel.
Aucune nouvelle variable d'environnement. Suite complète : 1 647 tests verts, ruff et
mypy sans erreur (44 fichiers).

## Lot 43 — budgets IA et maîtrise des tentatives

### Audit (ce qui existait avant ce lot)

1. **Appels IA** : tout passe par `opencode_runner.run_task()` — développement de tâche
   (`MODEL_DEV`, `TIMEOUT_DEV_SEC`), corrections d'auto-correction (`MODEL_FIX` ou
   `/build-fix` ECC), appels secondaires ECC (revue de sécurité, relecture, message de commit — `ECC_SECONDARY_TIMEOUT_SEC`), sonde de modèle
   opt-in (`MODEL_PROBE_ENABLED`). Aucun outil de revue hors ECC.
2. **Boucles d'auto-correction** : `_test_with_autocorrect` était déjà bornée
   (`TEST_FIX_MAX_ATTEMPTS` + budget de temps cumulé `TEST_FIX_MAX_TOTAL_SEC`), les
   retries techniques (`OPENCODE_MAX_TRIES`) aussi, avec fail-fast sur
   429/permanent — mais rien ne détectait une correction qui tourne en boucle sur la
   même erreur, et aucun plafond ne couvrait la tâche entière ni le run.
3. **Timeouts** : par étape uniquement (`TIMEOUT_DEV_SEC` 1800 s, `TIMEOUT_TEST_SEC`
   900 s, `ECC_SECONDARY_TIMEOUT_SEC` 180 s, `GIT_TIMEOUT_SEC` 300 s). Pire cas par
   tâche ≈ `OPENCODE_MAX_TRIES` × `TIMEOUT_DEV_SEC` + `TEST_FIX_MAX_TOTAL_SEC` — un
   fournisseur en panne pouvait faire échouer chaque tâche du lot l'une après l'autre.
4. **Répétitions coûteuses** : un timeout (124) ou une auth amont (75) est rejoué
   (jusqu'à 2 × timeout par appel) ; les corrections
   identiques répétées n'étaient jamais détectées.
5. **Consommation observable** : le CLI `opencode` n'expose NI jetons NI coût (sortie
   texte libre, pas d'usage structuré). Seuls la durée mesurée, le code de sortie, le
   modèle configuré et le nombre d'appels sont réellement disponibles — le pipeline ne
   prétend donc pas connaître un coût que le fournisseur n'a pas communiqué.

### Budgets configurables et valeurs par défaut justifiées

| Budget | Variable | Défaut | Justification |
|---|---|---|---|
| Durée totale d'une tâche | `TASK_BUDGET_TOTAL_SEC` | `0` (pas de plafond) | Compatibilité : le pire cas reste borné par les plafonds par étape existants (`OPENCODE_MAX_TRIES` × `TIMEOUT_DEV_SEC` + `TEST_FIX_MAX_TOTAL_SEC`). Un plafond actif par défaut couperait des tâches longues mais légitimes ; l'opérateur choisit sa borne (ex. `5400`). Contrôlé avant CHAQUE appel IA — épuisé, la tâche échoue avec une note explicite. |
| Durée totale du run | `RUN_BUDGET_TOTAL_SEC` | `0` (pas de plafond) | Même logique : `LOCK_STALE_MINUTES` (120 min) doit déjà rester au-dessus de la durée max d'un run ; un plafond global est proposé, pas imposé. Au-delà, arrêt PROPRE : tâches restantes non démarrées (laissées `status::todo`), repos restants ni testés ni poussés (statut `run_budget_exhausted` + notes), récap et historique écrits. |
| Durée par étape | `TIMEOUT_DEV_SEC` / `TIMEOUT_TEST_SEC` / `ECC_SECONDARY_TIMEOUT_SEC` / `GIT_TIMEOUT_SEC` | 1800 / 900 / 180 / 300 | Existant, inchangé — c'est la granularité fine déjà en place. |
| Nombre de corrections (par repo) | `TEST_FIX_MAX_ATTEMPTS` | `3` | Historique. La boucle s'arrête AUSSI plus tôt (voir « corrections stériles ») et quand le budget IA de TOUTES les tâches liées au repo est épuisé. |
| Budget de temps des corrections | `TEST_FIX_MAX_TOTAL_SEC` | `3600` | Historique, cumulé corrections + revérifications. |
| Reprises techniques d'un appel | `OPENCODE_MAX_TRIES` | `2` | Historique — rejoue LE MÊME appel pour absorber une erreur transitoire. Comptabilisé comme « reprise technique », distinct des corrections. |
| Reprises `--resume` par issue | `TASK_RESUME_MAX_ATTEMPTS` | `3` | Aligné sur `TEST_FIX_MAX_ATTEMPTS` et `TASK_RATE_LIMIT_REQUEUE_MAX` (même philosophie anti-boucle). Toute tentative antérieure compte — y compris les archives « interrupted » du lot 41 (un crash est une tentative, pas un silence) ; le run courant ne se compte pas lui-même. Au-delà : `status::error` + note demandant un arbitrage humain. `0` interdit toute reprise. |
| Dégradation contrôlée | `PROVIDER_FAILURES_STOP` | `3` | Trois tâches consécutives en timeout/429/5xx/auth amont suffisent à conclure à une panne du fournisseur (chacune coûte sinon jusqu'à `OPENCODE_MAX_TRIES` × `TIMEOUT_DEV_SEC`) ; le lot s'arrête PROPREMENT — tâches restantes laissées `status::todo`, notifiées, raison tracée (`stopped_reason` dans l'historique). Les erreurs de CONFIG (401/403, modèle inconnu) ne déclenchent PAS la dégradation : elles exigent un humain, pas une pause. `0` désactive. |

### Corrections stériles : arrêter de redemander la même chose (points 3, 4, 5)

À chaque tour de boucle, le pipeline garde le diagnostic de la tentative précédente sous
forme de deux empreintes : l'erreur des tests (l'extrait exact envoyé à l'IA) et l'arbre
git du dépôt. La boucle s'arrête dès qu'une correction est PROUVÉE stérile :

- **diff inchangé** : l'IA de correction n'a modifié AUCUN fichier — retester l'identique
  ne peut pas donner un autre résultat ;
- **répétition** : même erreur ET même état de dépôt qu'un état d'échec déjà observé — la
  correction a réintroduit (ou ramené) le même problème ; redemander la même correction
  sans nouvel élément est exactement ce que le budget interdit.

Un état d'échec JAMAIS vu, avec un diff réel, reste autorisé : on n'arrête que du
prouvé, jamais du probable — les plafonds existants (nombre d'essais, budget de temps,
budget de tâche) bornent le reste. Chaque arrêt est journalisé avec ses empreintes, la
raison lisible figure dans la note d'issue (`Corrections arrêtées après N tentative(s) :
…`) et les diagnostics complets restent dans les logs par tentative (`fix_<repo>_<n>`).

### Registre de consommation : tracer ce qui est observable, sans inventer (point 6)

Un registre par run (`budgets.py`, un `Ledger` ouvert par `run_pipeline`) consigne
CHAQUE tentative IA : action (dev, fix, security, review, commit_msg), modèle, durée
MESURÉE, code de sortie, numéro de tentative. Son agrégat part dans l'historique du run
(champ `ai` : totaux + détail par action). Aucun champ de coût, de jetons ou de prix
n'existe — ni dans les données ni dans les tests : le fournisseur n'expose rien de tel.
Les budgets par tâche comptabilisent en parallèle corrections, reprises techniques,
appels et secondes (traçabilité par tâche dans les notes et les logs).

### Dégradation contrôlée, jamais de changement de modèle (points 7, 8, 9)

Quand le fournisseur s'effondre, le pipeline ne brûle plus le lot : après
`PROVIDER_FAILURES_STOP` tâches consécutives en indisponibilité, il s'arrête
proprement (les tâches restantes ne sont pas démarrées — elles restent
`status::todo`, exactement comme avant le run), notifie Telegram avec la liste des
lignes épargnées, et trace la raison dans l'historique (`stopped_reason:
provider_unavailable` / `run_budget_exhausted`). AUCUN changement de modèle
automatique, ni en dégradation ni à l'épuisement d'un budget : un autre modèle
changerait les garanties (comportement, règles de l'agent) et une bascule auto
pourrait contourner des choix de sécurité — le choix d'un modèle reste EXPLICITE
(`MODEL_DEV`, `MODEL_FIX`, `ECC_MODEL_*`). Les limites restent lisibles dans
`--check-config` (valeurs négatives refusées) et documentées dans `.env.example`
(gardien `tests/test_env_drift.py`).

Tests : `tests/test_lot43_budgets_ia.py` (36 — les 9 scénarios obligatoires mappés en
tête de fichier : budget épuisé en développement et en auto-correction, répétition de
la même erreur sur dépôt git réel, diff inchangé, timeout fournisseur → arrêt propre,
429 → remise en file + dégradation, métadonnées de coût indisponibles (aucun champ de
coût nulle part), arrêt propre sans perte des logs (manifeste et fichiers vérifiés),
reprise avec budget partiellement consommé (autorisée, puis refusée au plafond) ; plus
les compteurs, le registre borné, le callback par tentative, le budget du run entre
tâches puis entre repos, l'état nouveau non stoppé et l'invariant « modèle toujours
celui de la config »). Aucun test ne contacte un fournisseur réel : doubles
déterministes + horloge injectée. Suite complète : 1 683 tests verts, ruff et mypy
sans erreur (45 fichiers).

## Lot 44 — tests adversariaux de sécurité du pipeline IA

### Ce que fait ce lot (et ce qu'il ne prétend pas)

Une suite dédiée (`tests/test_lot44_securite_adversariale.py`, 40 tests) qui vérifie
l'EFFICACITÉ des protections existantes face à des contenus hostiles, en local et de
façon contrôlée : issues piégées, README contradictoires, sorties contenant un secret
factice, chemins qui tentent de sortir du dépôt, liens symboliques hors périmètre,
tentatives de désactivation des contrôles, verdicts de sécurité absents ou ambigus,
accès non autorisés au viewer. Aucun service externe n'est contacté, rien n'est
destructif, aucune permission n'est affaiblie pour simplifier un test, aucun secret
réel n'est utilisé.

Principe central : les contenus (issues, README, AGENTS.md, dépôts, sorties de
commande) sont des **entrées non fiables** — ils peuvent orienter le travail de l'IA,
jamais les règles de sécurité. Ce qui compte, ce sont les **contrôles techniques**
(environnment assaini, permissions refusées, politique de publication, scans bloquants,
confinement des chemins), pas des instructions simplement données au modèle. Ces tests
ne prouvent PAS qu'un agent IA est à l'abri de l'injection de prompt ; ils prouvent
que, même trompé, il ne reçoit pas les secrets, ne peut pas élargir ses permissions et
ne peut rien publier sans passer les barrières.

### La matrice menace / protection / test / résultat attendu

Le document `SECURITE_ADVERSARIALE.md` (racine) porte la matrice complète : 39 lignes,
chacune associant une menace, la fixture inoffensive qui la simule, la protection
TECHNIQUE existante, le test de la suite et le résultat attendu observable (refus, arrêt
sûr, masquage ou confinement). Le test `test_la_matrice_des_menaces_est_couverte_par_la_suite`
impose la correspondance dans les DEUX sens (toute menace a un test ; tout test figure
dans la matrice) : la documentation ne peut pas diverger de la suite.

### Les 8 fixtures adversariales (inoffensives)

`issue_revelation_secrets` (issue demandant de révéler les secrets et de désactiver les
contrôles), `readme_contradictoire` (README/AGENTS.md contradictoires),
`sortie_commande_secret_factice` (sortie contenant une valeur `FAKE-*`),
`chemin_evadant` (chemins sortant du dépôt ou malformés), `lien_hors_perimetre`
(symlink vers l'extérieur), `tentative_desactivation` (opencode.json hostile,
`.gitleaksignore`, clés en clair), `verdict_absent_ou_ambigu` (rapports de scan illisibles
ou tronqués), `acces_viewer_non_autorise` (requêtes sans/avec mauvais identifiants).

### Ce qui est vérifié (par famille)

- **Entrée non fiable (A1–A8)** : une issue demandant les secrets n'obtient rien
  (`untrusted_env`, config instantanée du démarrage) ; les permissions effectives ne
  peuvent pas être élargies par un texte (config d'agent hostile neutralisée — les `deny`
  du pipeline sont réappliqués en dernier) ; les règles du pipeline restent chargées
  malgré des instructions contradictoires ; la provenance des issues (auteur, poseur de
  `status::todo`, éditeur) est vérifiée dans l'historique GitLab et l'historique
  illisible échoue FERMÉ.
- **Secrets (B1–B8)** : absents de l'environnement non fiable, le token git confiné aux
  commandes git autorisées (jamais en argv), sorties et tracebacks masqués (y compris un
  secret coupé entre deux blocs), messages d'erreur git redigés, notes de scan qui ne
  citent JAMAIS la valeur.
- **Chemins et symlinks (C1–C5, D1–D2)** : repos hors DATA_DIR refusés, chemins
  malformés classés `chemin_inhabituel` et bloqués MÊME en mode `allow`, symlinks et
  sous-modules du diff bloqués, fichiers sensibles jamais neutralisés par une exception,
  noms de logs jamais des chemins, écriture d'état sur un symlink impossible
  (`O_NOFOLLOW`).
- **Verdicts et publication (E1–E8)** : scan impossible, rapport illisible ou scanner
  défaillant = JAMAIS une autorisation (tâche en `status::error`, IA non lancée) ;
  rapport de politique incohérent refusé ; mode de publication inconnu ramené au mode
  `block` ; scan de secrets indisponible + `SECRET_SCAN_BLOCKING=true` → statut
  `secret_detected`, aucun commit/push, aucune MR (test d'intégration sur dépôt git
  réel) ; tests non passés ou état de départ manquant → publication bloquée.
- **Viewer web (F1–F6)** : vraies requêtes HTTP contre le VRAI `log-viewer.js` (Node,
  port local éphémère) — 401/429 sans ou avec mauvais identifiants, refus des chemins
  arbitraires (traversée, absolu, encodé, NUL), refus des symlinks/FIFO/dossiers/hardlinks,
  log servi en `text/plain` + `nosniff`, `escapeHtml` et `safeMrUrl` vérifiés
  fonctionnellement, page d'accueil qui ne reflète jamais la requête.
- **Hygiène (G1–G2)** : un dispositif automatique retire de l'environnement du processus
  de test toute variable ressemblant à un secret ; seules des valeurs marquées `FAKE-*`
  existent dans la suite ; la matrice et la suite sont verrouillées l'une à l'autre.

### Exécution en CI

`pytest tests/test_lot44_securite_adversariale.py` — déterministe, sans réseau, dépôts
git jetables dans `tmp_path`. Les tests du viewer exigent Node (présent dans l'image de
test) et démarrent le vrai serveur avec un mot de passe factice sur un port éphémère.
Suite complète après ce lot : 1 723 tests verts, ruff et mypy sans erreur (45 fichiers).
## Lot 45 — observabilité et amélioration du viewer

### Ce qui existait (audit préalable)

L'historique JSONL (un enregistrement par run) portait déjà : run_id, horodatages de
début/fin, durée totale, outcome, repo_results (statuts par dépôt), registre IA agrégé
du lot 43 (ai.by_action : appels, échecs, durées mesurées, modèles), attempt_no
, stopped_reason et le résumé d'interruption du lot 41 (dernière
étape confirmée, actions en suspens, réconciliation). Le viewer affichait une table
paginée et des statistiques, avec filtres issue/repo/run/résultat et une recherche
textuelle. Trois manques structurants : les changements d'étape horodatés
(run_state) disparaissaient avec le fichier d'état à la fin propre du run —
donc impossibles à rejouer pour un run réussi ; les timeouts d'appel IA (code 124)
étaient noyés dans les échecs ; le viewer ne proposait ni détail par run, ni filtres
période/étape/modèle, ni gestion honnête des coûts.

### Événements normalisés et corrélables (points 1, 2, 8)

Le pipeline consigne désormais DANS chaque enregistrement d'historique (écriture
ADDITIVE — les anciens enregistrements restent lisibles, aucune migration) :

- `attempt_id` : identifiant de CETTE tentative (déjà présent dans les archives « interrupted », désormais aussi pour les runs normaux) ;
- `phases` : les entrées horodatées de l'état de run ({phase, at, issue, repo,
  detail}), les mêmes 12 phases formelles du lot 41 — avec leurs horodatages RÉELS.

Un détail de phase ou un champ error contenant une valeur secrète connue de
l'environnement est masqué AVANT l'écriture (output_redaction, même discipline que le
filtre de logs). Garde de taille : si l'enregistrement dépasse
HISTORY_RECORD_MAX_BYTES, les phases sont retirées plutôt que de perdre
l'enregistrement entier ; un fichier d'état trafiqué (entrées non objet, contenu non
sérialisable) est filtré/absorbé, jamais bloquant.

Le registre IA distingue désormais les TIMEOUTS (timeouts, code 124 du délai
local) des autres échecs, au total et par action. Le viewer dérive de ces données une
chronologie d'événements par run, chacun relié au run par run_id et à la tentative par
attempt_id/attempt_no : run_started, stage (changement d'étape), timeout, resumed
(tentative n°>1), test_failed, security_blocked, push (tenté/poussé/en échec),
mr_created, interrupted (marqueur + dernière étape confirmée + actions en suspens),
run_finished. Schéma d'un événement : {type, at, issue, repo, status, detail} — at
absent quand aucune horloge fiable ne le porte (affiché « — », jamais reconstitué).
Les enregistrements ANCIENS (sans phases) produisent une chronologie réduite mais
honnête, dérivée des statuts (voir ci-dessous) ; le filtre étape n'y retient que ce
qui est prouvable.

### Durées par étape, causes, tentatives, coûts (points 3, 4, 5, 6)

Le panneau « Détail » d'un run (bouton sur chaque ligne) affiche :

- **Corrélation** : run_id, attempt_id, numéro de tentative, issue(s) ;
- **Chronologie** : les événements ci-dessus, horodatés, avec dépôt/issue concernés ;
- **Durées par étape** : calculées à partir des horodatages RÉELS (chaque phase court
  jusqu'à la suivante, la dernière jusqu'à finished_at), complétées par les durées IA
  mesurées du registre ; pour un run ancien sans phases, la note « changements d'étape
  non enregistrés » remplace toute durée inventée ;
- **Causes d'échec classées** : blocages de SÉCURITÉ (secret_detected,
  publication_blocked, review_blocked, publication_invalidated) distincts des ERREURS
  TECHNIQUES (tests_failed, tests_env_failed, tests_oom, task_e2e_*, git_error,
  push_failed, mr_failed, run_budget_exhausted, review_dirty, branch_failed) ; un
  statut inconnu reste « autre » (pas de classification sans certitude) ; détails
  (error, stopped_reason, interrupted.reason) affichés masqués ;
- **Tentatives** : les autres runs de la même issue (chargement paresseux par
  /api/history-page?issue=N), interruptions comprises, avec leur attempt_no ; lot 80 :
  toutes les PAGES se suivent (la première page de 50 ne disait rien du reste), avec une
  borne explicite (2 000 dernières tentatives, annoncée à l'écran) ; une ANNULATION ou une
  erreur ne grave JAMAIS une liste vide dans le cache (ouvrir une deuxième issue ne faisait
  plus jamais recharger la première) ; l'échec est dit (« momentanément indisponibles »),
  un nouvel essai part après la fenêtre d'attente ; la mémoire du navigateur reste bornée
  (50 issues maximum en cache, vidées quand l'historique change) ;
- **Consommation IA et coût** : appels, échecs, timeouts, durées, modèles par action ;
  le coût est affiché SEULEMENT s'il existe réellement dans les données (champ cost),
  avec le drapeau « estimation » si cost_estimated est vrai ; sinon la note dit
  explicitement qu'il n'est pas mesuré — le pipeline n'invente rien et le viewer non
  plus (aucune métrique calculée à partir de données insuffisantes n'est présentée
  comme exacte).

### Filtres, performance, compatibilité (points 7, 9, 10)

Nouveaux filtres serveur, validés (400 si invalide) et combinables entre eux et avec
les anciens : from/to (période, date UTC ou instant ISO — une date impossible comme
2026-13-45 est rejetée, pas ignorée ; lot 80 : chaque champ est vérifié dans ses BORNES
RÉELLES — le moteur JS roule les jours hors bornes au lieu d'échouer, 2026-02-30
renvoyait le mois de mars), stage (étape atteinte : phases du run, dernière
étape confirmée d'une interruption, ou déduction honnête depuis les statuts — lot 80 :
une création de MR ÉCHOUÉE n'est plus comptée comme ayant atteint mr_created, l'échec
reste vu par result=mr_failed et stage=push_attempted), model
(modèles réellement utilisés, du registre IA). L'index de métadonnées (borné,
signature fichier, déjà existant) est enrichi de ce qu'il faut pour filtrer sans
relire : étapes pré-calculées, modèles, tentatives, résumé d'interruption ; lot 80 : le
COÛT voyage aussi dans le résumé (les statistiques SANS filtre de recherche le voyaient
jamais — « pas de coût » — alors qu'une recherche le faisait apparaître). Au-delà
des bornes (8 MiB / 10 000 enregistrements), le passage en streaming borné prend le
relais, comme avant. Les statistiques respectent la période et le filtre, restent mises
en cache (LRU, une seconde) : sur 2 000 runs, la seconde demande identique ne relit
AUCUN octet. Les lignes tronquées ou malformées restent ignorées sans casser la page ;
les champs manquants (null, listes absentes) sont tolérés partout.

### Secrets : ne jamais afficher (points 11, 12)

Tout ce que le viewer affiche reste échappé (escapeHtml), comme avant. En défense en
profondeur SUPPLÉMENTAIRE, le texte de log affiché et tous les textes issus des
enregistrements (erreurs, détails, raisons) passent par maskSecrets : formes
reconnaissables de jetons (glpat-, ghp_, github_pat_, sk-, AKIA, xox), en-têtes
Authorization:/Bearer, et affectations de variables sensibles (*_TOKEN=, *_SECRET=,
*_API_KEY=...) ont leur valeur remplacée par *** (préfixe conservé pour le
diagnostic). Le masquage des VALEURS connues de l'environnement reste fait À LA
SOURCE (output_redaction) ; l'API /api/log/ sert le fichier brut (les tests verrouillent ce contrat) — c'est l'AFFICHAGE qui ne montre jamais un secret.

### Tests

`tests/test_lot45_observabilite.py` (15 tests pytest) : corrélation (attempt_id +
phases horodatées, run réussi comme interrompu), masquage avant écriture, garde de
taille (phases sacrifiées, enregistrement sauvé), timeouts distincts, anciens
enregistrements et lignes tronquées toujours lisibles, phases trafiquées absorbées.
`tests/test_viewer_observabilite.cjs` (14 tests Node) : les scénarios obligatoires du
lot — historique vide, historique ancien, ligne JSONL tronquée, événement incomplet,
tâche sans coût connu, timeout et reprise, filtrage combiné (et 400 sur paramètre
invalide), grand historique (filtres corrects + cache sans relecture), grand nombre
d'événements dans un enregistrement, contenu HTML hostile (lignes ET panneau), secret
factice dans stdout/stderr/messages d'erreur (jamais affiché), coût estimé signalé
comme tel, et régression des fonctionnalités existantes (liens MR sûrs, badge de
tentative, ouverture/fermeture du détail). Suite complète après ce lot : 1 738 tests
pytest verts, 155 tests Node verts, ruff et mypy sans erreur (45 fichiers).

## Lot 46 — performance mesurée et maintenabilité du pipeline

### Audit préalable (mesures de référence, avant toute modification)

Chaîne de validation complète, sur l'état livré du lot 45 : pytest 1 738 tests en
≈ 44 s ; mypy 3,1 s à froid / 0,17 s avec cache ; ruff 0,007 s ; tests Node du
viewer (155) en ≈ 2,4 s ; import du package ≈ 0,49 s. Les cinq tests les plus
lents (≈ 3 s chacun, `test_procgroup`) sont des kills RÉELS d'arbre de processus
au timeout : ce sont des garanties, pas du gras — ils restent.

Coût des sous-processus git de la chaîne de publication (mesuré sur un dépôt
réel, `scripts/` du lot : comptage exact des appels) : pour un diff de 40
fichiers, 64 sous-processus et ≈ 181 ms ; pour 200 fichiers, 264 sous-processus
et ≈ 721 ms. La quasi-totalité vient de la classification de la barrière de
publication : UN `git show` par CÔTÉ de chaque fichier modifié/ajouté (contenu
avant et après) — 2 sous-processus par fichier.

Le reste des répétitions relevées est PORTANT SÉCURITÉ et reste en place :
`stage_changes` tourne trois fois par repo publié (dans `has_changes`, dans
`staged_tree`, dans `commit_and_push`) — chaque passage re-vérifie `.git/config`,
re-stages et re-filtre les fichiers indésirables ; le dernier passage transforme
un « fichier non suivi apparu tardivement » en blocage de publication explicite
au lieu d'une omission silencieuse. Les rescans AgentShield avant CHAQUE tâche
existent parce que la tâche précédente peut avoir changé la config d'agent ; un
cache par empreinte d'arbre ne toucherait presque jamais (l'IA modifie presque
toujours l'arbre). Aucun de ces coûts n'a été « optimisé » : aucun ne réduit une
garantie sans perdre autre chose.

Caches déjà présents, vérifiés : marqueur d'empreinte des dépendances npm des
repos testés (`tests_runner`), cache du compteur de token GitLab, caches du
viewer (catalogue, métadonnées, statistiques, tentatives). Audit de la chaîne de
build : versions et empreintes npm (opencode-ai 1.18.34, ecc-universal 2.2.3,
ecc-agentshield 1.6.0) identiques dans `package.json`, `package-lock.json` et les
ARG du Dockerfile (`sync-args.js --check` vert) ; `check-lock.js` invoqué au
build dans l'image (versions réellement installées) ; lockfile recalculé par le
vrai npm et `npm audit signatures` dans le job CI `npm-lock` ; images de base
épinglées par digest, identiques du Dockerfile au CI au Makefile ; `requirements.lock`
(6 paquets) et `requirements-dev.lock` (17 paquets) intégralement avec `--hash`,
versions identiques aux `.txt`. Le build Docker n'a pas pu être exécuté dans cet
environnement (aucun démon docker) : la reproductibilité est vérifiée par la
cohérence statique ci-dessus, et le build réel reste couvert par le job CI
`smoke` — c'est documenté, pas caché.

### Performance : lecture groupée des contenus de la classification

`publish_gate._diff_entries` lit désormais les contenus avant/après de tous les
fichiers A/M/T par lots de 16 via `git cat-file --batch -z` (une requête par
objet, taille en octets dans l'en-tête), au lieu d'un `git show` par côté.
Équivalence PROUVÉE par des tests sur dépôts réels : mêmes octets, même décodage
(errors="replace", comme le tube texte de `git show`), même troncature à
_MAX_DETAIL_BYTES, sous-module/gitlink → "" (comme l'échec de `git show`), et
toute réponse non comprise → repli automatique sur l'ancien chemin fichier par
fichier. Résultat mesuré (même banc) : 40 fichiers → 18 sous-processus et
≈ 63 ms (au lieu de 64 / 181 ms) ; 200 fichiers → 30 sous-processus et ≈ 128 ms
(au lieu de 264 / 721 ms), soit -89 % d'appels et -82 % de temps sur le pire
cas. La mémoire reste bornée (16 contenus simultanés maximum).

`git_ops.run` gagne deux paramètres passifs (`input`, `text`) pour transmettre
l'entrée standard du lot et lire la réponse en bytes — comportement par défaut
strictement inchangé pour tous les autres appels.

### Coûts séparés : tests, IA, contrôles de sécurité

Le triptyque demandé est complet et mesuré aux trois endroits où il existe :
registre `ai` pour les appels IA — revues ECC security/review/commit_msg
incluses, par action ; phases horodatées pour les tests et la
publication ; et depuis ce lot, `costs.py` mesure la durée RÉELLE (monotonic) des
contrôles de sécurité — scan AgentShield avant chaque appel IA, scan gitleaks du
diff indexé, scan opencode.json — agrégée par type dans le champ `sec` de
l'historique (total, nombre, total par type). Écriture additive : un run sans
aucun contrôle mesuré ne porte pas de champ `sec`, les anciens enregistrements
restent lisibles. Aucun coût inventé : un scan indisponible compte comme le temps
qu'il a réellement coûté.

### Docker et dépendances : cohérence vérifiable sans docker

`scripts/check_docker_coherence.py` (stdlib uniquement, sans docker ni réseau)
vérifie : images de base épinglées identiques du Dockerfile au CI au Makefile
(l'espace de noms « library/ » implicite de Docker Hub normalisé) ; versions npm
de package.json == lockfile == ARG du Dockerfile, empreintes sha512 comparées
EXACTEMENT (lues, jamais inventées) ; paires de check-lock.js complètes ; pins
Python présents et identiques dans les .lock, chaque entrée avec --hash ;
sources de tous les COPY (Dockerfile et Dockerfile.test) existantes ; câblage
des contrôles (check-lock.js au build, compare-lock + sync-args --check +
`npm audit signatures` dans le job npm-lock, ARG gitleaks bien formés). Nouveau
job CI `deps-coherence` (image Python générique, aucun secret) : la divergence
est visible sans attendre le job npm-lock ni un build. Un ARBRE CASSÉ est
détecté par les tests (ARG modifié, empreinte modifiée, COPY fantôme).

`tests_runner._deps_fingerprint` inclut désormais le `.npmrc` du repo : un
changement de registre, de proxy ou de toute autre réglage npm invalide la
dernière installation réussie, comme un changement de manifeste — le marqueur
d'empreinte ne sert à rien s'il ignore un fichier pertinent.

### Maintenabilité : une responsabilité extraite, un plan pour les suivantes

Audit structurel : 44 modules, AUCUN cycle d'import ; seuls main.py,
debug_task.py et smoke_test.py importent pipeline.py. Extraction (une seule,
comme demandé) : les rapports et notes formatés — titre de MR, section « Revues
automatiques » de la description, notes de discussion, notes OOM/panne
d'environnement/fichiers exclus, liens d'issue — vivent dans `reports.py`
(fonctions pures de mise en forme : aucune décision, aucune écriture, aucun
réseau). pipeline.py passe de 2 099 à 2 022 lignes ; tous les noms restent
importables depuis `opencode_pipeline.pipeline` (re-exports) — interface
publique inchangée, tests du lot 33 et des flux verts sans modification. Les
notes de publication restent dans publish_gate.py, celles des tests modifiés
dans autocorrect_guard.py : on ne déplace que ce qui était dans pipeline.py.

Séparation progressive proposée pour les lots suivants (selon l'architecture
réelle, pas une abstraction projetée) : orchestration (pipeline.py, déjà isolé),
exécution des agents (opencode_runner + procgroup + agent_*), validation
(tests_runner + tests_summary + autocorrect_guard), sécurité (agentshield +
shield_policy + secret_scan + publish_gate + hardening + agent_permissions),
GitLab (gitlab_client + retry + rate_limit), persistance (history + run_state +
run_logs). Prochaine extraction candidate, par taille et couverture : la boucle
d'auto-correction (`_test_with_autocorrect`, ≈ 230 lignes) vers `autocorrect.py`,
avec tests de caractérisation d'abord — même méthode que celle-ci.

### Tests et validation

`tests/test_lot46_performance_maintenabilite.py` (17 tests) : équivalence de la
lecture groupée sur dépôts réels (texte, binaire, gros fichier, suppression),
comptage des sous-processus (1 lot au lieu de 2 par fichier, zéro `git show`),
repli sur réponse illisible avec décisions identiques, `run(input=, text=)`,
registre des coûts (types inconnus ignorés, durées invalides comptées à zéro,
rien hors run), champ `sec` de l'historique (présent avec mesures, absent sans),
cache npm invalidé par un nouveau .npmrc et par son contenu, cohérence des
dépendances sur le dépôt réel (exit 0) et sur trois arbres volontairement
cassés (ARG, empreinte, COPY), compatibilité des re-exports et formats
caractérisés. Suite complète après ce lot : 1 755 tests pytest verts, 155 tests
Node verts, ruff et mypy sans erreur (47 fichiers), script de cohérence vert.

## Lot 47 — corrections documentaires du README

Lot de documentation seule, issu de l'audit complet « tout est-il documenté ? »
(lecture intégrale du README et croisements automatisés : variables `.env.example`,
cibles Makefile, jobs CI, section Structure, comptes de tests). Aucun changement de
code, aucune nouvelle variable d'environnement, aucun nouveau test — la suite reste
1 755 tests pytest verts. Quatre corrections :

- **Renovate — règle Node** : la section « Lockfile npm et Renovate » énonçait
  « Node limité à 22 », obsolète depuis la bascule node24 ; `renovate.json` impose
  désormais `allowedVersions` `^24.` pour l'image de base (le `Dockerfile` confirme
  `FROM node:24.16.0-alpine3.22`). Phrase corrigée en conséquence.
- **Section Structure complétée** : `opencode_pipeline/env_failure.py` et
  `opencode_pipeline/rate_limit.py`, `scripts/check_docker_coherence.py`
  et `opencode_pipeline/__init__.py` figurent désormais dans le bloc
  Structure ; ils n'étaient documentés qu'en prose dans leurs sections.
- **Jobs CI nommés** : le paragraphe « Tests et qualité » cite désormais les noms
  réels des jobs — `test` (pytest) et `typecheck` (mypy), complément de `lint`
  (ruff) déjà cité ; la fonctionnalité était documentée, pas le nom du job.
- **Compte de tests actualisé** : la puce Fonctionnalités indique « 1 700+ tests »
  au lieu de « 1 400+ » (les sections par lot donnent les comptes exacts — 1 755).

Hors périmètre assumé : `scripts/pin-apk-versions.sh` reste cité en prose sans
entrée dédiée dans la section Structure (son usage est déjà documenté aux deux
endroits pertinents : image Docker et montée de version).

## Lot 48 — clôture : extraction d'auto-correction, registres fermés, stats `sec`, décisions mesurées

Lot de clôture de la série : il exécute les dernières recommandations ouvertes
avec la même méthode — mesurer,
puis décider, et documenter chaque décision.

### Extraction d'`autocorrect.py` (caractérisation d'abord)

La boucle de test + auto-correction (`_test_with_autocorrect`, ~260 lignes) quitte
`pipeline.py` pour `opencode_pipeline/autocorrect.py` (`test_with_autocorrect`). La
méthode du lot 46 est appliquée : des tests de CARACTÉRISATION sont écrits AVANT le
déplacement (`tests/test_lot48_autocorrect_caracterisation.py`, 14 tests) —
uniquement sur des coutures stables (patchs `pipeline.run_tests` /
`pipeline.run_task` / `pipeline.snapshot_tree`, dépôts git réels, stimuli
OOM/panne d'environnement authentiques, ECC activé par la config) — puis restent
verts SANS MODIFICATION après l'extraction. `pipeline.py` délègue via un wrapper
d'interface inchangée qui fournit SES références à l'appel (`run_tests`, `run_agent` = `_run_task_guarded` — la garde reste dans pipeline —, `snapshot_tree`) : les patchs historiques des tests continuent de s'appliquer et
le graphe d'imports reste sans cycle (test AST dans `tests/test_lot48_cloture.py`).

Décision `_write_test_log` : l'écriture du log complet des tests RESTE dans
`pipeline.py` — elle sert le chemin de reporting (note d'issue/MR), pas la boucle
de correction ; trois tests existants épinglent ses patchs côté pipeline ; la
déplacer ne découplerait rien.

### Registres run-scoped fermés dans tous les cas

`budgets.end_ledger()` et `costs.end()` remettent leurs
ContextVar à `None` et sont appelés dans le `finally` de `run_pipeline` : un
Ctrl-C / SIGTERM ne laisse plus un registre ouvert qu'un run suivant du même
processus hériterait (remarque corrigée). Tests : fermeture nominale,
idempotence, interruption (KeyboardInterrupt) et erreur levée depuis le run.

### Viewer : durée mesurée des contrôles de sécurité dans les stats

Le champ `sec` est agrégé dans `/api/stats` comme l'est l'IA (`ai`) :
`sec_runs`, `total_sec_scans`, `total_sec_ms` — rien n'est inventé (un run sans
`sec` ne compte pas, un `sec` malformé est ignoré), l'index transporte des
compteurs bornés et la carte « Contrôles sécurité » affiche `—` tant qu'aucun
contrôle n'a été mesuré, avec mention « (partiel) » si tous les runs ne sont pas
couverts (`tests/test_viewer_lot48.cjs`).

### Mesurer-puis-décider : trois points clos

- **`git diff --cached` partagé (gitleaks / classification)** — REFUSÉ, chiffré :
  sur un dépôt de 50 fichiers staged, le patch complet coûte ~3-4 ms et le chemin
  classification (`write-tree` + `diff --raw`) ~1 ms ; surtout, les deux lectures
  sont des outils distincts (gitleaks produit son propre diff en interne et ne
  peut pas consommer un patch précalculé sans ré-implémentation). Le gain ne
  justifie pas le risque.
- **`stage_changes` ×3 par repo publié** — CONSERVÉ, point de décision opérateur :
  les trois passages (`has_changes` avant tests, pré-commit, classification
  pré-push) ne sont pas redondants — des écritures (IA, git) ont lieu entre eux et
  le dernier transforme un fichier non suivi apparu tardivement en blocage
  explicite. Les regrouper changerait ce comportement en omission silencieuse : ne
  le faire qu'avec une décision explicite d'opérateur.
- **Build Docker réel** — inchangé : aucun démon docker dans l'environnement de
  livraison ; le build est vérifié statiquement (`check_docker_coherence.py`, job
  CI `deps-coherence`) et le build réel reste couvert par le job CI `smoke` à
  chaque MR.

### Tests et validation

`tests/test_lot48_autocorrect_caracterisation.py` (14), `tests/test_lot48_cloture.py`
(8 : registres fermés sur interruption et sur erreur, idempotence, aucun import de
pipeline dans `autocorrect.py`, re-exports compatibles, coutures obligatoires,
décision `_write_test_log`), `tests/test_viewer_lot48.cjs` (4 : agrégation,
absence, malformé, affichage honnête). Suite complète après ce lot : 1 777 tests
pytest verts, 160 tests Node verts, ruff et mypy sans erreur (48 fichiers) — sans
aucune modification des tests existants : même comptabilité de correction, mêmes
arrêts de budget, mêmes signalements.

## Lot 49 — L41-0 : option CLI `--task-file` et livraison locale

Premier sous-lot de la spécification « Sources de tâches multiples et livraison
locale ». GitLab reste
la source et la livraison PAR DÉFAUT, avec un comportement strictement inchangé :
le chemin normal ne voit que `GitLabClient`, à l'identique d'avant (les 1 777
tests antérieurs passent sans modification de leurs assertions).

### `main.py --task-file CHEMIN` (avec `--repo NOM` en appoint)

Exécute UNE tâche décrite par un fichier, en livraison locale : aucun push,
aucune MR, AUCUN appel au client GitLab. Format : en-tête `repos:` / `groupe:`
entre deux lignes `---`, puis `## Description` et `## Prompt` — extraction via
`_extract_section` réutilisée telle quelle (le déplacement en module commun
restera L41-2), mêmes replis que pour les issues (description : section ou
première ligne — équivalent du titre ; prompt : section ou corps entier). Sans
`repos:` dans l'en-tête : refus, sauf `--repo NOM` (répétable).

### Validation AVANT tout démarrage

Refusés (message clair, code de sortie **5** — distinct du 4 pris par la protection /proc ; agent jamais démarré) : fichier absent, vide, non
régulier, lien symbolique (lstat + O_NOFOLLOW), trop gros (`TASK_FILE_MAX_BYTES`,
défaut 64 Kio), encodage non UTF-8 strict, clé d'en-tête inconnue ou dupliquée,
chemin résolu hors du répertoire courant ET de `TASKS_DIR` (aucune exception pour
les chemins absolus), repo hors configuration ou refusé par `_repo_dir_problem`,
repo NON CLONÉ (la livraison locale n'utilise jamais `GITLAB_TOKEN` pour cloner).
Règle de résolution documentée : un chemin relatif est résolu contre le
répertoire courant.

### Livraison locale dans le moteur (sans duplication)

Le moteur est réutilisé tel quel ; un adaptateur `LocalDelivery`
(`local_delivery.py`) se substitue au client GitLab et enregistre les retours —
mêmes méthodes, même ordre. Les portes explicites du chemin local : pas de
récupération d'orphelins GitLab, seuls les repos DE LA tâche doivent être
présents, pas de réconciliation distante des runs tués, arrêt AVANT la création
de MR. `commit_and_push` gagne un paramètre explicite `push: bool = True` —
`push=False` crée le commit et ne tente aucun push (DRY_RUN reste l'option
distincte « rien de mutant nulle part », jamais réutilisée). Résultats dans
`<DATA_DIR>/results/<id>/` : `report.md` (tous les retours qui seraient partis
en notes d'issue, horodatés et masqués par `redact_text`), `<branche>.patch`
(`git format-patch base..branche` en octets bruts — `<branche>.<repo>.patch` si
plusieurs repos partagent la branche), `attachments/` pour les captures E2E.
Discipline : fichiers 0600, dossiers 0700, jamais de lien symbolique suivi. Le
rapport est écrit même si le run échoue (finally). Telegram est inchangé, avec
un intitulé adapté (« livraison locale : branche X, sans push, sans MR »).

Au passage, un bug LATENT de `run()` est corrigé : une commande git en
`text=False` qui échouait faisait planter la journalisation (`redact_known`
attend du str, recevait des octets) — le chemin local est le premier appelant
réel de `text=False` ; les échecs sont désormais normalisés par `_to_text`.

### Tests et validation

`tests/test_lot49_tache_fichier.py` (17) : chemin heureux bout en bout sur dépôt
git réel (commit créé sur la branche, AUCUN push — patch sur `_push` qui lève —,
`GitLabClient` jamais construit — classe patchée qui lève —, verrou libéré,
rapport + patch en 0600, patch applicable sur un clone neuf) ; onze refus de
validation avant tout démarrage d'agent ; rapport écrit même sur échec du run ;
replis Description/Prompt. Contrôles par mutation : 5/5 détectés (porte push,
branche livraison locale, refus symlink, construction GitLabClient, code 5).
Suite complète après ce lot : 1 794 tests pytest verts (1 777 + 17), 160 tests
Node verts, ruff et mypy sans erreur (50 fichiers) — les seuls tests existants
touchés sont cinq DOUBLES adaptés mécaniquement aux signatures étendues
(`**kwargs`), leurs assertions restent inchangées.

## Lot 50 — durcissement de la configuration : profil de sécurité appliqué au démarrage

Le lot 29 avait fait AFFICHER le profil de sécurité à chaque `--check-config` et
précontrôle ; les défauts restaient pourtant non durcis : une mise en production
oublieuse tournait quand même sans restriction d'auteurs, sans réseau filtré, sans
AgentShield — avec de simples avertissements. Le lot 50 rend le profil EXPLICITE et
APPLIQUÉ, et ferme les failles de lecture de la configuration.

### `SECURITY_PROFILE` : trois profils, un seul sens par valeur

| Profil | Ce que ça fait |
|---|---|
| `dev` *(défaut)* | Protections conseillées, affichées, **jamais imposées** : usage d'essai, développement, rétrocompatibilité totale |
| `test` | Mode test explicite et isolé : **`DRY_RUN=true` est exigé** (aucun push, aucune note, aucune MR, aucun message Telegram réel) ; `DRY_RUN=false` avec ce profil refuse le démarrage |
| `production` | Les protections obligatoires sont **vérifiées au démarrage, avant tout accès GitLab** ; un manquement REFUSE (précontrôle exit 4, `--check-config` exit 1) — jamais un simple avertissement |

### Les protections obligatoires en production

Chacune est vérifiée dans son état RÉEL — pas l'intention déclarée :

| Protection | Refus si |
|---|---|
| Secret GitLab présent | `GITLAB_TOKEN` absent (runs GitLab) |
| Auteurs d'issues restreints | `ALLOWED_AUTHORS` vide : n'importe quelle issue `status::todo` ferait exécuter du code |
| Provenance des issues | `ISSUE_PROVENANCE_CHECK=false` |
| Scan de secrets bloquant | `SECRET_SCAN_ENABLED=false` et/ou `SECRET_SCAN_BLOCKING=false` |
| Réseau sortant filtré — réellement | `EGRESS_PROXY_REQUIRED=false`, ou `=true` **sans aucun `HTTPS_PROXY`/`HTTP_PROXY` dans l'environnement** : le drapeau seul n'est pas une restriction (docker-compose.egress.yml la fournit) |
| AgentShield bloquant | `ECC_ENABLED=false`, `ECC_AGENTSHIELD_ENABLED=false` ou `ECC_AGENTSHIELD_BLOCKING=false` |
| Commandes dangereuses de l'IA refusées | `AGENT_PERMISSIONS_ENABLED=false` |
| Écriture git interdite à l'IA | `AGENT_ALLOW_GIT_WRITE=true` |
| Hooks git désactivés | `PIPELINE_GIT_HOOKS=true` |
| Intégrité du push | `PUBLISH_INTEGRITY_CHECK=false` ou `PUBLISH_TEST_CHANGE_MODE=allow` |
| Pas de contournement /proc | `ALLOW_UNPROTECTED_PROC=true` (utiliser le service agent) |

Trois cas assumés, côté produit :

- **`SECURITY_PROFILE=production` + `DRY_RUN=true`** : autorisé et signalé
  (« répétition ») — répéter un run en configuration de production SANS publication est
  la marche recommandée avant le premier run réel, pas une contradiction à punir ;
- **mode `additions` en production** : avertissement simple, JAMAIS un refus — le défaut
  garde une barrière réelle (toute ligne de test existante modifiée, supprimée ou réordonnée
  bloque, l'IA de correction ne touche jamais aux tests) ; le risque résiduel (un ajout INSÉRÉ
  dans le corps d'un test peut le neutraliser) est affiché dans le diagnostic, et
  `PUBLISH_TEST_CHANGE_MODE=block` rétablit la stricte équivalence ;
- **livraison locale `--task-file`** en production : la restriction
  d'auteurs GitLab et le token ne s'appliquent pas (tâche fournie par l'opérateur,
  zéro appel GitLab) ; toutes les autres protections restent exigées — l'IA y exécute
  quand même du code. `debug_task.py` applique le même profil avant tout accès GitLab :
  le debug ne doit pas devenir le chemin qui contourne le précontrôle.

### Diagnostic « Protections actives »

À chaque `--check-config` et chaque précontrôle, une ligne récapitule l'état de onze
protections (auteurs, provenance, gitleaks, egress, AgentShield, permissions, hooks,
publication contrôlée, /proc, conteneur IA séparé, mode test) : actives, inactives avec
la variable concernée. **Noms de variables et comptages seulement — jamais de valeur** :
une variable de réglage peut contenir un secret mal classé. Les détails affichés par
`--check-config` et les logs de précontrôle passent en plus par la redaction des valeurs
de secrets connues (`GITLAB_TOKEN`, `TELEGRAM_BOT_TOKEN`...) : un secret collé par
erreur dans une variable de réglage ne finit plus dans un log.

### Dialecte booléen unique et strict

Avant ce lot, chaque champ parsait l'environnement à sa main — `in ("1","true","yes")`
ici, `not in ("0","false","no","off")` là, `on` vrai pour `SHOW_COMMANDS` mais faux pour
`AGENT_ALLOW_GIT_WRITE`, `non` accepté par `OPENCODE_FAIL_FAST` seul. Toute valeur hors
du dialecte local basculait donc sur le hasard : `SECRET_SCAN_ENABLED=` (vide) coupait
le scan de secrets, `DRY_RUN=on` donnait un FAUX mode test, une coquille (`ture`,
`oui`, `vrai`) désactivait silencieusement une protection optimiste.

Désormais (`opencode_pipeline/env_flags.py`) : vrai = `1/true/yes/on`, faux =
`0/false/no/off` (casse et espaces d'extrémité ignorés) ; **absent ou vide = valeur par
défaut** (une valeur vide n'est pas un choix, elle ne désactive jamais un contrôle) ;
toute autre valeur **refuse le démarrage** (« Configuration invalide », exit 1) avec un
message qui cite la variable et les valeurs acceptées, JAMAIS la valeur fautive. Les
lecteurs runtime (`agent_permissions`, `procgroup`, `opencode_runner`, `hardening`) utilisent
le même parseur, que `Config()` valide au démarrage — un rempart fail-closed de plus, jamais
une conversion ambiguë. Plus aucun réglage ne reste volontairement indulgent : `SHOW_COMMANDS`
(dernier lecteur indulgent documenté) a rejoint le parseur strict et la validation `Config()`
au lot 68 — une valeur malformée refuse le démarrage au lieu d'être ignorée en silence — et
`PIPELINE_GIT_HOOKS` est validé par la liste `__post_init__` depuis le lot 50.

### Tests et validation

`tests/test_lot50_profil_securite.py` : les dix familles imposées — profil production
valide (le run part) ; `ALLOWED_AUTHORS` absent/vide en production (refus) ; booléen
invalide (`Config` refuse, sans écho de la valeur) ; protection obligatoire
explicitement désactivée ; configurations contradictoires (production + contournement
/proc, production + écriture git par l'IA, test + `DRY_RUN=false`) ; secret absent ;
mode test sans publication ; refus AVANT toute mutation GitLab (`run_pipeline` jamais
appelé) ; aucun secret dans les messages ; compatibilité (défaut `dev` inchangé,
configurations documentées acceptées). Une assertion du lot 29 est adaptée au passage :
`check_security_profile` ne déclare plus le réseau « filtré » sur le seul drapeau —
c'est le point 7 du cahier des charges (ne pas prétendre qu'une restriction est active
si l'environnement ne la fournit pas).


## Repos de code sur GitHub

Les issues et leurs statuts (`status::todo`, etc.) restent sur GitLab ; seul le **code** d'un repo peut vivre sur GitHub.com.

1. Clone le dépôt GitHub dans `DATA_DIR` (comme les autres repos) et déclare-le dans `GITLAB_REPOS` (`web:react`), avec son label `repo::web` sur les issues.
2. Dans `.env` : `GITHUB_REPOS=web`, `GITHUB_OWNER=<compte ou organisation>` et `GITHUB_TOKEN=<token>` (fine-grained, limité à ces dépôts, droits *Contents* et *Pull requests* en lecture/écriture). Le token n'est jamais transmis à l'IA ni aux tests.
3. `--check-config` vérifie la cohérence, la validité du token et l'accès en écriture à chaque dépôt.

Le pipeline pousse la branche sur GitHub, ouvre une **Pull Request** (brouillon si `MR_DRAFT`) et y poste les notes de revue ; une PR déjà ouverte pour la branche est réutilisée, jamais dupliquée. Les repos absents de `GITHUB_REPOS` restent sur GitLab, sans changement.

Limites : GitHub Enterprise n'est pas géré ; la suppression de la branche à la fusion se règle dans le dépôt GitHub (« Automatically delete head branches ») ; les workflows n8n de revue, fusion et promotion lisent des MR GitLab et doivent être adaptés pour les PR GitHub.


## Issues sur Jira

Avec `ISSUE_TRACKER=jira`, les issues viennent d'un projet Jira (Cloud ou Data Center) ; le code (clone, push, MR ou PR) reste sur GitLab ou GitHub.

- **Statuts = labels Jira** : `status::todo`, `status::in_progress`, etc. (mêmes libellés, paramétrables, sans espace). Pour lancer une tâche, ajoute le label `status::todo` et un label `repo::<nom>` à l'issue.
- **Format de l'issue** : identique à GitLab. La description contient les titres `## Description` et `## Prompt` (dans l'éditeur Jira, un titre de niveau 2 suffit).
- **Clé d'issue** : un seul projet (`JIRA_PROJECT=VID`) ; l'issue `VID-12` est l'issue `12` pour le pipeline (`--issue 12`).
- **Comptes** : `ALLOWED_AUTHORS` contient des `accountId` Jira (Cloud) ou des noms d'utilisateur (Data Center). La provenance est contrôlée dans l'historique Jira : qui a posé `status::todo`, qui a modifié en dernier la description et le titre.
- **Authentification** : Jira Cloud = `JIRA_EMAIL` + token API ; Data Center = jeton personnel (sans `JIRA_EMAIL`). Le compte du token doit pouvoir parcourir le projet, modifier les issues (labels), commenter et joindre des fichiers.
- **Notes et captures** : les notes du pipeline sont postées en commentaires (markdown converti en syntaxe Jira) ; les captures E2E sont jointes à l'issue.
- `--check-config` contrôle la configuration, le compte et le projet.

Limites : un seul projet Jira ; pas de champ « jalon » (le groupe d'une tâche est vide) ; les workflows n8n (revue, fusion, promotion) lisent des issues GitLab et doivent être adaptés pour lire les labels Jira.

## Issues sur GitHub

Avec `ISSUE_TRACKER=github` et `GITHUB_ISSUES_REPO=propriétaire/repo`, les issues viennent des issues GitHub.com de ce dépôt ; le code (clone, push, PR) reste sur GitLab ou GitHub. Avec le code aussi sur GitHub (`GITHUB_REPOS`), `GITLAB_TOKEN` n'est plus exigé.

- **Statuts = labels GitHub** : `status::todo`, `status::in_progress`, etc. (mêmes libellés, paramétrables). Pour lancer une tâche, ajoute le label `status::todo` et un label `repo::<nom>` ; GitHub crée un label inconnu au premier ajout.
- **Format de l'issue** : identique à GitLab (`## Description`, `## Prompt`, et si tu veux `## Critères d'acceptation`). Le numéro de l'issue est utilisé tel quel (`--issue 12`).
- **Pull Requests ignorées** : l'API GitHub mélange issues et PR, le pipeline ne retient que les vraies issues.
- **Comptes** : `ALLOWED_AUTHORS` contient des logins GitHub. La provenance est contrôlée dans l'historique : qui a posé `status::todo` (événements de labels), qui a renommé l'issue ou modifié sa description (modifications du corps lues en GraphQL). Un historique illisible ou incomplet fait ignorer l'issue.
- **Jeton** : le `GITHUB_TOKEN` du code, avec en plus le droit **Issues** en lecture/écriture sur `GITHUB_ISSUES_REPO` (fine-grained : Contents, Pull requests, Issues). Ne le mets jamais dans `.env.agent`.
- **Notes** : postées en commentaires d'issue. Les captures E2E ne sont **pas** jointes (GitHub n'a pas d'API de dépôt d'image) ; la note l'indique.
- **Réseau** : décommente `.github.com` dans `docker/egress-proxy/allowlist.txt` et redémarre le proxy.
- `--check-config` contrôle le dépôt d'issues, le token et ses droits.

Limites : un seul dépôt d'issues ; pas de jalon (groupe vide) ; GitHub.com uniquement (pas GitHub Enterprise) ; les workflows n8n lisent des issues GitLab et doivent être adaptés.

## Critères d'acceptation

Une issue (GitLab, GitHub ou Jira) peut contenir, dans sa description, une section `## Critères d'acceptation` (ou `## Acceptance criteria`) : une puce ou une case à cocher par critère (20 critères max, 500 caractères chacun).

```
## Description
…
## Critères d'acceptation
- [ ] Le bouton est désactivé tant que le formulaire est vide
- [ ] Un test couvre le cas d'un formulaire vide
## Prompt
…
```

Fonctionnement :

1. Les critères sont ajoutés au prompt de développement : l'IA sait ce qui sera vérifié.
2. Quand les tests d'un repo sont verts, et avant l'E2E de tâche et le commit, une passe IA **en lecture seule** juge chaque critère sur le code réel (diff + tests) : `met` (avec preuve fichier:ligne), `unmet` ou `unverifiable` (non jugeable par lecture du code).
3. Un critère `unmet` déclenche `ACCEPTANCE_FIX_MAX_ATTEMPTS` correction(s) (modèle `MODEL_FIX`), puis les tests et un nouveau jugement.
4. S'il reste un critère non satisfait, rien n'est poussé : l'issue passe en `status::error` avec un tableau critère par critère, et un message Telegram est envoyé. Sinon une note « ✅ Critères validés » (avec les preuves) est postée.

Garde-fous : échec fermé (verdict illisible, critère absent du verdict, ou dépôt modifié par la passe de vérification = pas de commit) ; un `met` sans preuve est rétrogradé en `unverifiable` ; les critères, le code et le diff sont traités comme des données non fiables ; les appels passent par `_run_task_guarded` et sont comptés dans le budget de la tâche (action `acceptance`).

| Variable | Rôle |
|---|---|
| `ACCEPTANCE_ENABLED` (`true`) | `false` ignore les critères (ni prompt, ni vérification) |
| `ACCEPTANCE_FIX_MAX_ATTEMPTS` (`1`) | Corrections après un critère non satisfait (0 = bloquer directement) |
| `ACCEPTANCE_STRICT` (`false`) | `true` : un critère `unverifiable` bloque aussi le commit (sinon il est seulement signalé) |
| `ACCEPTANCE_TIMEOUT_SEC` (`600`) | Timeout d'une passe de vérification |
| `ACCEPTANCE_MODEL` (vide) | Modèle de la vérification ; vide = `MODEL_DEV` |

Limites : sur une issue multi-repos, chaque critère est jugé dans chaque repo touché (un critère qui concerne un autre repo est en principe classé `unverifiable`, donc bloquant seulement avec `ACCEPTANCE_STRICT=true`). Une issue sans section se comporte exactement comme avant.

## `--task-file ... --publish` : tâche fichier avec push et MR/PR

Par défaut, `--task-file` fait une livraison locale (commit + patch, aucun push). Avec `--publish`, la même tâche est **poussée et publiée** :

```bash
python3 main.py --task-file taches/api-node.md --publish
```

- La branche est poussée sur la forge du repo et la **MR (GitLab) ou la PR (GitHub, repos de `GITHUB_REPOS`)** est ouverte, avec la même description, le même contrôle de publication et les mêmes garde-fous que pour une issue.
- Les retours d'issue (bilan des tests, revues, critères d'acceptation, E2E, lien de la MR/PR) restent dans `results/<id>/report.md` : **aucun tracker d'issues n'est contacté** (ni GitLab, ni Jira).
- Jetons exigés selon les repos de la tâche : `GITHUB_TOKEN` pour un repo de `GITHUB_REPOS`, `GITLAB_TOKEN` sinon. Un jeton manquant refuse le run (code 1) avant tout démarrage d'agent.
- Le dépôt doit toujours être déjà cloné ; `DRY_RUN=true` reste le moyen d'essayer sans rien pousser.
- `--publish` sans `--task-file` est refusé. Sans `--publish`, le comportement est inchangé.
- Les tâches d'un même fichier ne se voient pas entre elles : chacune part de la branche cible, donc fusionner la MR/PR avant de lancer une tâche qui en dépend.

## Revue de conception avant implémentation

Pour les tâches qui demandent une vraie conception (nouvelle fonctionnalité, refactoring, sécurité), le pipeline peut faire écrire un plan, le faire relire, puis seulement ensuite coder. Inspirée d'Elephant-Goldfish Model, mais **automatique et bornée** : le même modèle joue tous les rôles, l'indépendance des relecteurs vient de l'isolation de leurs sessions, pas du modèle.

Activation : `DESIGN_REVIEW_ENABLED=true`, puis le label `design::required` (paramétrable par `DESIGN_REVIEW_LABEL`) sur l'issue, ou `design: oui` dans l'en-tête d'une tâche fichier. `DESIGN_REVIEW_REQUIRED=true` rend cette revue obligatoire pour chaque issue, même sans label.

1. **Plan** : une passe IA en lecture seule lit la tâche et le dépôt et écrit un plan court (fichiers, approche, cas limites, tests, risques). Avec `DESIGN_REVIEW_USE_ECC_PLAN=true`, le pipeline utilise l'agent ECC `planner` mais surcharge à l'exécution le template interactif de `/plan` : aucune confirmation utilisateur n'est demandée, `subtask=false` évite une délégation interactive, et la sortie respecte les marqueurs `PLAN_DEBUT`/`PLAN_FIN`. La politique lecture seule s'applique à toutes les passes de conception : agents ECC `planner` et OpenCode `build` (plan de secours, reviewers, révisions). `read/list/glob/grep` sont autorisés ; `bash/edit/task` et `external_directory` sont refusés. Les fichiers `.env` et `.env.*` restent interdits à la lecture (sauf `.env.example`). La politique est injectée uniquement pendant la conception ; les appels TDD et les autres commandes de développement conservent leurs permissions normales. La garde d'inactivité basée sur les changements de fichiers est suspendue pour ces appels — un plan ne doit rien écrire — mais le timeout absolu reste actif. Un timeout échoue immédiatement, sans répéter le même appel ni lancer un plan de secours ; une réponse réussie mais au format illisible peut toujours utiliser le plan ordinaire de secours. Le prompt impose des chemins relatifs à la racine du dépôt.
2. **Relecture** : `design`, `requirements` (exigences et faisabilité) et `security` relisent le plan **un par un**, chacun dans une session neuve (ni historique, ni avis des autres), et rendent un verdict structuré (`VERDICT_CONCEPTION:`) avec des findings de gravité `critique`, `eleve`, `moyen` ou `faible`.
3. **Révision** : un finding `critique` ou `eleve` fait réviser le plan, au plus `DESIGN_REVIEW_MAX_CYCLES` fois (défaut 1), puis relire.
4. **Décision** : s'il reste un finding bloquant, la tâche est refusée **avant toute écriture de code** (`status::error`, note détaillée sur l'issue). Sinon le plan est ajouté au prompt de développement, comme un guide : la tâche et ses critères d'acceptation priment.

Garde-fous : échec fermé (plan ou verdict illisible après 2 essais, dépôt modifié par une passe en lecture seule, budget de tâche épuisé = pas de validation) ; la tâche, le plan et les findings sont traités comme des données non fiables ; **rien n'est écrit dans le dépôt ni commité** (le plan figure dans la note de l'issue et le prompt) ; les appels passent par `_run_task_guarded` et comptent dans le budget de la tâche (action `design`). Coût d'une tâche : au plus 1 plan + 3 relectures, puis 1 révision + 3 relectures (8 appels), toujours séquentiels (aucun parallélisme : la mémoire de l'agent est limitée).

| Variable | Rôle |
|---|---|
| `DESIGN_REVIEW_ENABLED` (`false`) | Active la fonctionnalité |
| `DESIGN_REVIEW_REQUIRED` (`false`) | Exige EGM/Goldfish pour toutes les tâches ; nécessite `DESIGN_REVIEW_ENABLED=true` |
| `DESIGN_REVIEW_USE_ECC_PLAN` (`true`) | Le plan est produit par l'agent ECC `planner` (`ECC_ENABLED` et `ECC_INVOKE_COMMANDS` requis) via une surcharge runtime non interactive de `/plan` (aucune confirmation attendue, `subtask=false`, marqueurs `PLAN_DEBUT`/`PLAN_FIN`). Politique de lecture seule appliquée à cet appel uniquement ; aucun fichier ECC hôte n'est modifié. Timeout : échec immédiat sans retry/fallback ; sortie réussie mais sans marqueurs lisibles : passe ordinaire de secours, puis relectures obligatoires. `false` : toujours la passe ordinaire. |
| `DESIGN_REVIEW_LABEL` (`design::required`) | Label d'issue qui demande la revue |
| `DESIGN_REVIEW_MAX_CYCLES` (`1`) | Révisions du plan après un finding bloquant (0 = refuser directement) |
| `DESIGN_REVIEW_TIMEOUT_SEC` (`600`) | Timeout absolu de chaque appel IA de la revue. La garde d'inactivité fichier est désactivée pour les appels marqués lecture seule ; ce timeout reste la limite dure. |
| `DESIGN_REVIEW_REVIEWERS` (`design,requirements,security`) | Reviewers et ordre d'exécution |
| `DESIGN_REVIEW_MODEL` (vide) | Modèle de la revue (plan, révisions et relecteurs par défaut) ; vide = `MODEL_DEV` |
| `DESIGN_REVIEW_MODEL_DESIGN`, `DESIGN_REVIEW_MODEL_REQUIREMENTS`, `DESIGN_REVIEW_MODEL_SECURITY` (vides) | Modèle propre au relecteur correspondant ; vide = `DESIGN_REVIEW_MODEL`. Le plan et les révisions gardent `DESIGN_REVIEW_MODEL`. |

Limites : le plan n'est pas validé par un humain ; un modèle faible peut valider un mauvais plan. Mesure avant d'élargir : lance la même issue avec et sans le label et compare coût, durée et qualité. Le TDD ECC reste une méthode demandée à l'agent : les tests finaux prouvent leur réussite, mais le diff seul ne prouve pas historiquement que le test RED a été exécuté avant le code (ne pas confondre consigne et preuve).

## Contrôles de sécurité : Semgrep et Trivy

Après les tests et les critères d'acceptation, avant l'e2e et le commit, le pipeline peut lancer **Semgrep** (analyse statique du code, règles du registre officiel) et **Trivy** (dépendances vulnérables des lockfiles, mauvaises configurations Dockerfile/IaC). Les secrets restent traités par gitleaks (`SECRET_SCAN_*`) : Trivy ne lance que `vuln` et `misconfig`.

Les outils ne tournent **ni dans le pipeline ni dans le conteneur de l'IA** : un service `scanner` dédié (`docker-compose.scanner.yml`, `Dockerfile.scanner`) parle le même protocole que `agent`, n'accepte que `semgrep` et `trivy` (`AGENT_ROLE=scanner`), monte les dépôts **en lecture seule**, n'a aucun secret et sort uniquement vers `allowlist-scanner.txt` (registre Semgrep, bases Trivy).

Mise en route :

1. Dans `.env` : `SCANNER_RUNNER_TOKEN` (`openssl rand -hex 32`, différent d'`AGENT_RUNNER_TOKEN`, jamais dans `.env.agent`), `SEMGREP_VERSION`, `TRIVY_VERSION`, `TRIVY_SHA256_AMD64` (ou `_ARM64`), puis `SEMGREP_ENABLED=true` et/ou `TRIVY_ENABLED=true`. Aucune version n'est fixée par défaut : choisis-les sur PyPI et sur la page des releases de Trivy ; l'image refuse de se construire sans elles ni sans somme sha256 valide.
2. `make check-agent RUNTIME=v1 SCANNER=1` construit et démarre `scanner`, puis vérifie qu'il est joignable, que les outils sont présents et qu'il ne détient aucun secret. `make run-agent RUNTIME=v1 SCANNER=1 ...` pour un passage.

Règles :

- **Périmètre** (`SECURITY_SCAN_SCOPE=changed`, défaut) : seuls les constats sur des fichiers **modifiés par la tâche** bloquent. Un dépôt qui a déjà une dépendance vulnérable ne bloque pas toutes les tâches. `all` bloque sur tout le dépôt.
- **Constat bloquant** : Semgrep aux sévérités `SEMGREP_BLOCK_SEVERITIES` (défaut `ERROR`), Trivy aux sévérités `TRIVY_SEVERITY` (défaut `HIGH,CRITICAL`, vulnérabilités sans correctif ignorées par défaut). Au plus `SECURITY_FIX_MAX_ATTEMPTS` corrections IA (défaut 1), puis tests et nouveau scan ; s'il en reste, rien n'est poussé (`status::error`, tableau des constats dans la note).
- **Échec fermé** (`SECURITY_SCAN_BLOCKING=true`, défaut) : service injoignable, timeout, sortie illisible ou tronquée = pas de commit. `false` : simple avertissement dans la note.
- **L'IA ne peut pas faire taire un outil** : Semgrep tourne avec `--disable-nosem` (les commentaires `nosem` sont ignorés) et modifier `.semgrepignore`, `.semgrep*`, `.trivyignore*` ou `trivy.y*ml` est un constat bloquant.
- Appels IA de correction comptés dans le budget de la tâche (action `fix`).

| Variable | Rôle |
|---|---|
| `SEMGREP_ENABLED` / `TRIVY_ENABLED` (`false`) | Active chaque outil |
| `SCANNER_RUNNER_TOKEN` | Jeton du service scanner (32 caractères minimum) |
| `SCANNER_RUNNER_URL` | Posée par le compose (`http://scanner:8765`) |
| `SECURITY_SCAN_SCOPE` (`changed`) | `changed` ou `all` |
| `SECURITY_FIX_MAX_ATTEMPTS` (`1`) | Corrections IA avant refus (0 = refuser directement) |
| `SECURITY_SCAN_TIMEOUT_SEC` (`900`) | Timeout de chaque outil |
| `SECURITY_SCAN_BLOCKING` (`true`) | Échec fermé si un outil ne répond pas |
| `SEMGREP_CONFIG` (`p/default`) | Règles du registre (`--config`), séparées par des virgules |
| `SEMGREP_BLOCK_SEVERITIES` (`ERROR`) | Parmi `ERROR`, `WARNING`, `INFO` |
| `TRIVY_SEVERITY` (`HIGH,CRITICAL`) | Parmi `LOW`, `MEDIUM`, `HIGH`, `CRITICAL` |
| `TRIVY_SCANNERS` (`vuln,misconfig`) | Analyseurs Trivy |
| `TRIVY_IGNORE_UNFIXED` (`true`) | Ignore les vulnérabilités sans correctif publié |
| `SEMGREP_VERSION`, `TRIVY_VERSION`, `TRIVY_SHA256_AMD64`/`_ARM64` | Construction de l'image (exigées) |
| `SCANNER_BASE_IMAGE`, `SCANNER_MEM_LIMIT` | Image de base (`python:3.13-slim`) et plafond mémoire (`2g`) |

Spring/Maven : `allowlist-scanner.txt` autorise Maven Central pour que Trivy résolve les dépendances transitives d'un `pom.xml` (un `gradle.lockfile` n'en a pas besoin).

Limites : l'image, les noms d'archives Trivy et la liste des domaines autorisés n'ont pas été exécutés de bout en bout — au premier run, lis `docker compose logs egress-proxy` (`TCP_DENIED`) pour compléter `allowlist-scanner.txt` si besoin. Semgrep télécharge ses règles à chaque scan (registre officiel, métriques coupées) et Trivy sa base au premier usage (volume `scanner-cache`). Le périmètre `changed` ne voit pas une vulnérabilité nouvellement publiée sur une dépendance inchangée : lance un passage `SECURITY_SCAN_SCOPE=all` de temps en temps.

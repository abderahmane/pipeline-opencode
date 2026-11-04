# AGENTS.md — opencode-pipeline

Consignes pour les agents IA (opencode, Codex, Claude Code…) qui modifient **ce dépôt**.
Les humains lisent `README.md`. Ce fichier ne le remplace pas : il dit comment travailler ici sans casser la sécurité.

> Ce fichier ne s'applique pas aux repos cibles traités par le pipeline. Le pipeline lance opencode
> dans d'autres dépôts (`/data/<repo>`), et ce fichier n'y est pas lu.
> Les règles imposées à l'IA dans ces repos sont dans `opencode_pipeline/agent_rules.md` (chargé par
> opencode via `instructions`). Garde-le cohérent avec `tests_runner.py`, `autocorrect_guard.py` et `git_ops.py`.
> `templates/repo-cible/AGENTS.md` n'est qu'un guide pour l'AGENTS.md propre à chaque repo.

## Le projet en bref

Pipeline Python qui transforme des issues GitLab `status::todo` en merge requests testées :
issue → branche → `opencode run` → tests avec auto-correction → scan de secrets → commit et push → MR → Telegram.
C'est la réécriture d'un workflow n8n. Il intègre ECC (`ecc-universal`) et AgentShield.

**C'est un outil de sécurité autant qu'un outil d'automatisation.** Le texte d'une issue pilote un agent
qui exécute des commandes, et la plupart du code sert à contenir cet agent. Avant de toucher à
`pipeline.py`, `git_ops.py`, `hardening.py`, `agent_*.py` ou `issue_trust.py`, lis la section « Sécurité » du README.

## Carte du code

Package `opencode_pipeline/` :

- `agent_permissions.py` — Permissions opencode de l'agent (refus des commandes dangereuses) ; lot 71 : motifs élargis — toute commande CONTENANT git push/commit/merge/rebase/tag/switch/commit-tree/update-ref est refusée (chemin absolu, wrapper shell, préfixe `env`/`xargs`, options `git -C`) ; lot 91 : la sonde `_probe` réessaie UNE fois après un timeout (le premier lancement complet de opencode dans une image fraîche sert d'échauffement — preuve : build réel où la sonde 1 expirait à 90 s et la suivante passait) ; les tentatives expirées restent « non vérifiable » (échec fermé lot 81) ; lot 105 : le réessai porte QUATRE tentatives (`_ESSAIS_SONDE` — chaque appel expiré échauffe le suivant, le dernier mesure ; constat opérateur make smoke sur machine hôte lente : 2 × 90 s expirés sur la sonde 1, la sonde suivante répondant ; un échec rapide code != 0 reste immédiat) ; stderr de la sonde en fichier (sur POSIX, subprocess.run perd le stderr d'un pipe capturé au timeout)
- `agent_rules.md` — règles imposées à l'IA dans les repos cibles (chargées par opencode)
- `agent_runner.py` — Client du service `agent` (lot 16, README « Conteneur IA séparé ») ; lot 73 : URL de proxy transmise privée de ses identifiants ; lot 97 : en mode fusion (stderr=STDOUT), le champ stderr du service — qui ne porte alors qu'une erreur de LANCEMENT (commande jamais lancée) ou de capture — est écrit dans le log de la tâche préfixé « [AGENT] » (avant : jeté → exit 126 muet, extrait console vide) ; hors fusion, stderr de l'enfant écrit tel quel
- `agent_server.py` — Service `agent` (lot 16, README « Conteneur IA séparé ») ; lot 73 : aucun secret du pipeline ne peut atteindre l'enfant, même via un appel direct ; lot 97 : contrat /health v3 — champ « cgroup » {ready, required, detail} (readiness() au démarrage et au health, avertissement des logs du conteneur quand TOUTE commande sera refusée ou quand l'opérateur a posé PIPELINE_CGROUP_REQUIRED=false) ; child_environment laisse le PATH/HOME DU SERVICE atteindre l'enfant (sans PATH, l'exec d'un nom nu ne cherche que /bin:/usr/bin et rate /usr/local/bin — opencode, npm — le 127 derrière le 126), une requête qui les porte reste ignorée, le reste du filtre (LD_*, GIT_*, BASH_ENV…) et l'exclusion des secrets des deux côtés ne changent pas ; un 127 nomme le PATH de l'enfant
- `agentshield.py` — Scan AgentShield de la config d'agent des repos, avant l'IA ; lot 73 : fail-closed — faux positif lockfile supprimé UNIQUEMENT sur preuve (valeur = empreinte integrity RÉELLE du lockfile scanné), rapport incomplet (sans résumé/constats/filesScanned) = scan impossible
- `statuses.py` — Libellés de statut des issues (`STATUS_LABEL_TODO/IN_PROGRESS/TO_TEST/ERROR`, défauts `status::*`) : constantes `TODO`, `IN_PROGRESS`, `TO_TEST`, `ERROR`, `ERROR_FROM` à utiliser à la place de chaînes en dur ; `localize()` adapte les messages (notes GitLab, Telegram) écrits avec les libellés par défaut ; libellé invalide = `StatusLabelError` au démarrage
- `shield_policy.py` — Politique du scan ECC au build : uniquement les SHA-512 npm vérifiés
- `autocorrect_guard.py` — Fichiers de test modifiés par l'auto-correction (signalés, push non bloqué) ; lot 71 : `snapshot_tree` passe par `stage_changes` — un filtre clean posé par l'agent est refusé, jamais exécuté ; lot 74 : le comptage des marqueurs est inaveuglable — chaînes `'`/`"` bornées à la ligne, chaîne non fermée = texte « incertain » → comptage sur le texte brut (aucun faux négatif derrière une apostrophe isolée) ; lot 79 : `//` et `#` ne sont plus des commentaires qu'en DÉBUT de ligne (espaces admis) — en milieu de ligne (regex JS contenant `//`, champ privé `#x`) ils ne masquent plus la fin de la ligne, les marqueurs qui suivent sont comptés (faux positif assumé : `foo(); // it.only`)
- `config.py` — Configuration centralisée (repos, modèles, timeouts, tokens...) ; lot 76 : décimaux lus strictement (`_env_float`) — `-1`, `nan`, `inf` ou non numérique refusent le démarrage avec un message citant la VARIABLE (jamais la valeur) ; lot 82 : `MODEL_FIX` hérite de la valeur EFFECTIVE de `MODEL_DEV` (absent ou vide = hériter)
- `config_check.py` — Checks de --check-config (GitLab, Telegram, outils par type de repo, dépôts git + branche) ; lot 76 : la sonde d'écriture (DATA_DIR, STATE_DIR) est à nom aléatoire O_EXCL écrite PAR DESCRIPTEUR — un lien symbolique planté sur l'ancien nom fixe n'écrase plus rien
- `ecc.py` — Intégration ECC (directives, profil de hooks, relectures en lecture seule) ; lot 74 : la photo (`git add -A`) et la restauration (`checkout -f`, `read-tree --reset -u`) des appels relecture passent par le garde git + un environnement sans secrets (un filtre posé par un appel IA est refusé, jamais exécuté) ; lot 82 : verdict fail-closed — un seul `VERDICT: FAIL` valide rend le verdict FAIL, une sortie contradictoire (FAIL puis PASS) ne débloque rien
- `egress.py` — Réseau sortant filtré (lot 15), côté pipeline
- `git_ops.py` — checkout/commit/push (sans interpolation shell, token masqué, build/secrets jamais commités) ; lot 71 : commit construit sur l'arbre VÉRIFIÉ (`commit-tree` + `update-ref` atomique), `core.autocrlf=false` forcé, `commits_beyond` pour la reprise ; lot 74 : la restauration d'état entre tentatives (`restaure_etat_initial`, `worktree_est_propre`) re-passe par `assert_safe_git_config` AVANT toute commande (`reset --hard` applique les filtres smudge, `status` peut lancer les clean) et reçoit un environnement sans secrets (`untrusted_env`) ; lot 84 : le push envoie le SHA VÉRIFIÉ par refspec explicite (`<sha>:refs/heads/<branche>`, jamais le nom de branche — un processus survivant qui l'avancerait ne publie rien de non testé) et `merge_base_tree` donne l'arbre du point de départ de la branche pour la politique de publication ; lot 85 : le lancement échoué ne lève JAMAIS d'exception — commande introuvable → CmdResult 127, commande présente mais non exécutable → 126 (PermissionError rattrapée, avant ce lot un traceback interrompait le pipeline) ; lot 86 : `GIT_NO_REPLACE_OBJECTS=1` imposé à TOUTES les commandes git (les refs `refs/replace/*` posées par l'agent ne peuvent plus substituer le contenu lu par les contrôles) et `substitution_git_detectee` liste les mécanismes de substitution/aveuglement présents (refs/replace, .git/info/grafts, .git/info/attributes) — l'existence même bloque la publication
- `gitlab_client.py` — Lecture des issues, statuts, notes, création de MR ; lot 73 : empreinte SHA-256 du texte approuvé (`issue_to_task`) revérifiée sur l'issue RELUE avant l'IA (`set_status_confirmed` → `IssueTextChangedError`) ; lot 75 : recherche de MR paginée (toutes les pages) et MR de fork ignorée (source_project_id ≠ target_project_id)
- `hardening.py` — Liste blanche d'environnement pour l'IA et les tests (lot 73 : noms sûrs + préfixes fournisseurs + `PIPELINE_AGENT_ENV_ALLOW_EXTRA`, secrets jamais), protection de /proc
- `cgroups.py` — Lot 73 : confinement cgroup v2 de chaque commande (aucun descendant setsid ne survit ; best-effort, absent sinon) ; lot 84 : OBLIGATOIRE pour les commandes de l'agent (`PIPELINE_CGROUP_REQUIRED`, refus fermé `CgroupRequiredError`, opt-out tracé) ; lot 97 : `readiness()` sonde le filet POUR DE VRAI et rend un détail ACTIONNABLE (PIPELINE_CGROUP_ROOT/CGROUP_DELEGUE/chown 1000:1000/make cgroup-setup/PIPELINE_CGROUP_REQUIRED=false nommés) ; lot 112 (constat runner GitHub : « attach cgroup impossible », EACCES — le conteneur vivait hors du sous-arbre délégué, l'ancêtre commun d'un attach était la racine root) : `attach()` journalise l'échec en WARNING (chemin, pid, errno/strerror) et mémorise la cause (`attach_error`), et `readiness()` fait un VRAI attach — enfant jetable en propre session attaché par le MÊME code qu'une exécution, puis tué/récupéré, sous-groupe supprimé, zéro résidu y compris en échec partiel (plus un simple mkdir qui donnait un faux « filet opérationnel ») ; lot 113 (deuxième run réel : EACCES malgré le sous-arbre chowné — cgroup_parent non appliqué au conteneur) : `cgroup_soi()` lit /proc/self/cgroup (ligne 0::, injectable pour les tests) et le WARNING d'attach() comme le détail d'échec de readiness() affichent la résidence LUE contre la résidence attendue (.../opencode-agent.slice/...), nomment « cgroup_parent non appliqué » et le remède d'infrastructure (cgroup-parent dans /etc/docker/daemon.json) ; lot 115 (troisième run réel : la preuve ferme toujours le run, message d'annotation STATIQUE identique pour les exits 3 et 1 — indiscernable, et le chown de préparation pouvait être perdu avant la sonde) : possession() rend la possession (uid/gid/mode) d'un chemin cgroup pour les diagnostics (« stat impossible » nommé, jamais muet) et possession_montage() REFUSE un montage qui n'appartient pas à l'UID du conteneur (faux + remède make cgroup-setup, SANS opt-out : une défaillance d'infrastructure n'est pas une décision d'opérateur ; stat_fn injectable pour les tests) ; les détails d'échec de readiness()/attach() portent la possession constatée du montage (un « attach refusé » avec mkdir OK désigne un ancêtre commun non possédé)
- `history.py` — Historique des runs (JSONL, purge auto, stats) ; lot 75 : budget de reprises = des TENTATIVES (verrou refusé exclu, tentative interrompue dédupliquée par run_id)
- `issue_trust.py` — Lot 17 : provenance des issues (README « Sécurité », point 1)
- `lock.py` — Verrou anti-exécution concurrente
- `logging_setup.py` — Config logging partagée (texte/JSON) pour main.py et watchdog.py
- `model_fallback.py` — Fallback automatique de modèles (lot 69) : classification des échecs
  récupérables (402/429/5xx/timeout/auth...) et bascule sur la chaîne de secours (`MODEL_FALLBACK_*`) ;
  lot 76 : la classification lit le message d'erreur FINAL — le contenu produit par l'IA (code citant
  « HTTP 402 … quota exceeded ») ne fait plus basculer de modèle ni remettre en todo
- `opencode_runner.py` — Appels à `opencode run` + sanitize_prompt + retry léger ; lot 70 :
  budgets vérifiés entre tentatives (`deadline_monotonic`), dépôt remis à l'état d'entrée
  entre tentatives + note au prompt, modèle réel transmis à `on_attempt` ; lot 76 :
  sanitize_prompt linéaire (commentaires HTML) et plafonné à 100 000 octets (MAX_ARG_STRLEN,
  note de troncature) ; la classification textuelle lit le message d'erreur final (`final_error_text`)
  ; lot 82 : le prompt passe EN DERNIER à `opencode run`, après « -- » (3 sites : tâche/fallback,
  sonde, nommage de branche) — un texte commençant par « - » n'est plus parseable comme option
- `pipeline.py` — Orchestration complète + auto-correction + heartbeat ; lot 71 : empreinte photographiée JUSTE AVANT les tests (chaîne d'empreintes jusqu'au commit), `status::to_test` posé APRÈS la publication (note MR, échec doux), reprise : des commits non publiés font continuer le push/MR (plus de faux no_changes) ; lot 84 : baseline de la politique de publication = arbre du point de départ de la branche (`_baselines_publication`, repli photo tracé) — un commit préexistant à une reprise est classé comme le reste
- `publish_gate.py` — Barrière de publication (lot 40, classes du diff + empreinte + politique) ; lot 81 : la config d'agent du dépôt (`AGENTS.md` à toute profondeur, `opencode.json`/`opencode.jsonc`, `.mcp.json`, `.opencode/`, `.claude/`) est une catégorie `config_agent` bloquée et NON NÉGOCIABLE — le périmètre que `agent_rules.md` interdit de modifier est appliqué techniquement ; lot 84 : `.npmrc`/`.yarnrc*` (toute profondeur) et les scripts `pretest`/`posttest` de package.json sont de la configuration de validation (bloquée — `script-shell=/bin/true` faisait réussir les tests sans les lancer) ; lot 86 : `substitution_git_detectee` est branché — refs/replace, .git/info/grafts ou .git/info/attributes présents (ou vérification impossible) = publication refusée, contrôle `substitution_git` dans le rapport
- `procgroup.py` — Lancement en groupe de processus : au timeout, tout l'arbre est tué ; lot 73 : cgroup de l'exécution quand disponible (cgroups.py) ; lot 84 : balayage des échappées jusqu'à stabilisation (plafond 32 — 8 générations fork/setsid toutes tuées) et `require_cgroup=True` imposé aux commandes de l'agent ; lot 112 : `CgroupRequiredError` d'attach impossible porte la CAUSE noyau (errno/strerror, ex. « Permission denied ») et la remédiation (le processus du pipeline doit RÉSIDER dans le sous-arbre délégué — cgroup_parent des compose, make cgroup-setup) ; lot 113 : la remédiation nomme AUSSI la vérification de résidence (cat /proc/self/cgroup doit montrer .../opencode-agent.slice/...) et le remède quand cgroup_parent n'est pas appliqué au conteneur (docker info pour le pilote, cgroup-parent dans /etc/docker/daemon.json)
- `resources.py` — Mémoire : tests tués par OOM, pic mémoire du conteneur (cgroup)
- `retry.py` — Décorateur de retry générique (appels GitLab)
- `run_state.py` — État durable du run (détection/explication des exécutions interrompues, lot 41) ; lot 75 : états inexploitables archivés en octets bruts (plafonné), fsync du dossier après chaque remplacement
- `secret_scan.py` — Recherche de secrets dans le diff indexé, juste avant le push (gitleaks, lot 15) ; lot 71 : second passage sur les OCTETS BRUTS de tout ce qui est poussé (diff indexé + commits `base...HEAD`, extraction + `gitleaks dir`) — les fichiers binaires et les commits créés pendant le run n'échappent plus au scan ; lot 84 : les blobs de CHAQUE commit de la plage base..HEAD (`git rev-list --objects`) sont extraits et scannés — un secret ajouté puis supprimé dans un commit intermédiaire ne part plus sans détection ; lot 86 : l'extraction écrit des NOMS NEUTRES sans extension (la allowlist d'extensions de la config par défaut ne peut plus faire taire un scan — correspondance vers les vrais chemins pour les notes), gitleaks reçoit `GIT_NO_REPLACE_OBJECTS=1` et un fichier publié non scanné (> 8 Mo, gitlink) REFUSE la publication, sauf exception explicite de l'opérateur (`STATE_DIR/.pipeline-scan-exceptions`)
- `startup_check.py` — Précontrôle obligatoire de main.py (aucun appel IA, aucune mutation) ; lot 76 : EGRESS_PROXY_REQUIRED=true — le proxy est réellement SONDÉ au démarrage (joignable, GitLab autorisé, hôte hors liste refusé, pas d'accès direct) au lieu d'une simple vérification de présence ; lot 97 : contrat /health v3 exigé — un service agent qui refusera TOUTE commande (cgroup délégué absent, required && !ready) REFUSE le run au précontrôle (critique, détail actionnable), avertit sans bloquer quand l'opérateur a posé PIPELINE_CGROUP_REQUIRED=false, refuse un contrat v2/mal formé
- `task_e2e.py` — E2E de tâche Angular (Playwright local/agent, scellement des specs) ; lot 76 : `seal_specs` vérifie la taille du spec (512 Kio) par fstat AVANT de lire — plus de lecture intégrale d'un fichier géant
- `telegram_client.py` — Notifications ; lot 75 : message > 4 096 caractères découpé en plusieurs messages (avant : refusé en bloc, notification perdue)
- `tests_runner.py` — Choix + exécution de la commande de test par type de projet
- `timeutil.py` — Lecture tolérante des horodatages ISO 8601 écrits par le pipeline

Autres fichiers :

- `main.py` — point d'entrée (`--issue`, `--check-config`, `--history`, `--stats`)
- `watchdog.py` — dead man's switch, lancé par son propre cron
- `debug_task.py` — debug d'une tâche isolée
- `smoke_test.py` — test de fumée sans réseau (`--permissions` : sonde des permissions opencode) ; lot 81 : « non vérifiable » est un ÉCHEC (échec fermé — un faux opencode qui ne répond qu'à `--version` ne fait plus passer la sonde ; le mode `warn` garde le rôle de signaler sans bloquer) ; lot 91 : la sonde survit à l'échauffement du premier lancement (réessai côté agent_permissions, étape Dockerfile dédiée) ; lot 105 : ce réessai porte quatre tentatives (`_ESSAIS_SONDE`) — make smoke passe sur une machine hôte lente où le premier lancement dépasse 2 × 90 s ; lot 94 : le smoke test se réchauffe lui-même quand le conteneur durci (tmpfs /home/node) a masqué l'échauffement du build — restauration de /opt/opencode-warm si ~/.local/share/opencode manque (surcharge OPENCODE_WARM_HOME), no-op au build et dans un HOME persisté, sondes strict inchangées ; garde tests/test_lot94_warm_home_tmpfs.py, repro scripts/repro_lot94_warm_home.py (3/3 AVANT lot 93, 0/3 APRÈS) ; lot 95 : le run complet échoue FERMÉ quand une config ECC (opencode.json[.c] dans $OPENCODE_CONFIG_DIR) est présente sans le .gitignore que opencode maintient — le volume hôte du compose agent (monté :ro sur /opt/ecc/opencode) masque l'image et doit le fournir (l'image le crée, Dockerfile lot 95)
- `log-viewer.js` — visualiseur de logs web ; lot 80 : le coût voyage dans le résumé interne
  (stats identiques avec ou sans recherche), une MR `mr_failed` ne porte plus l'étape
  `mr_created`, les tentatives paginent toutes les pages (borne 2000 annoncée) sans jamais
  graver une annulation/erreur comme liste vide (LRU 50 issues, vidange au changement
  d'historique), les filtres de période vérifient les bornes réelles des dates (pas de
  roulement de jour du moteur JS), une date illisible s'affiche « — » jamais « Invalid Date »
  ; lot 82 : CSP à nonce UNIQUE par page (script inline nonce, `style-src 'unsafe-inline'`
  assumé — styles dynamiques du client) + tri des événements sans NaN (horodatage illisible
  = fin de liste, ordre d'émission conservé) ; lot 83 : SIGINT/SIGTERM ferment le serveur
  proprement (server.close, connexions inactives fermées, 5 s de grâce puis fermeture
  forcée, sortie code 0) — le fichier unique SANS dépendance npm est un choix assumé et
  documenté (déploiement en un COPY, stdlib Node uniquement)
- `tests/` — suite pytest (voir `tests/README.md`)
- `Dockerfile` — image de prod, versions épinglées ; lot 91 : étape d'échauffement `opencode debug config >/dev/null 2>&1 || true` avant la sonde de permissions (aucun délai dans une couche Docker, l'initialisation du premier lancement reste dans l'image ; `|| true` : la sonde strict qui suit reste l'autorité) ; lot 92 : le téléchargement de gitleaks est délégué à `docker/install_gitleaks.sh` (réessais bornés espacés face aux pannes DNS transitoires du builder, diagnostic complet avec échappatoire `GITLEAKS_VERSION=`, garde sha256 et échec fermé inchangés) ; lot 94 : le HOME chauffé par l'échauffement est archivé hors de /home/node (/opt/opencode-warm, USER root, cp -a — contenu node:node, dossier root : l'agent le lit, ne l'altère pas) entre l'échauffement et la sonde strict — le tmpfs durci masque /home/node au runtime, l'archive reste dans l'image et smoke_test.py la restaure ; lot 95 : le Dockerfile crée le .gitignore canonique (5 entrées de ensureGitignore d'opencode, 63 octets) dans $OPENCODE_CONFIG_DIR après le déploiement ECC — opencode le maintient à CHAQUE démarrage s'il est absent et n'avale que PermissionDenied : en conteneur durci (--read-only) l'écriture EROFS le tuait au premier appel (« FileSystem.writeFile ») ; un fichier présent n'est jamais réécrit : zéro écriture quel que soit le FS ; garde tests/test_lot95_config_dir_gitignore.py, repro scripts/repro_lot95_config_dir_gitignore.py (3/3 AVANT lot 94, 0/3 APRÈS)
- `docker/install_gitleaks.sh` — téléchargement de gitleaks résilient (lot 92) : réessais bornés (`GITLEAKS_TENTATIVES`, défaut 4) espacés d'une attente croissante 3/6/9 s, chaque tentative tracée, échec final nommant la piste DNS et l'échappatoire ; garde sha256 de la release officielle fatale (rien n'est extrait sans somme exacte) ; `GITLEAKS_VERSION` vide = saut explicite ; testé par tests/test_lot92_gitleaks_reseau.py (faux wget, aucun réseau)
- `Dockerfile.test` — image de test basée sur la prod ; lot 93 : la suite pytest tournant DANS l'image (make test, WORKDIR /app), tout scripts/ y entre (garde PKG-02 : tout script cité par les cinq docs doit exister DANS L'IMAGE ; repros 84/85/87 s'y exécutent), trois racines de plus copiées en ligne dédiée (.gitignore, AGENTS.md, GUIDE_EXPLOITATION.md — catalogue lot 54 à 9 entrées, justifications « jamais lu à la racine » retirées car devenues fausses) et `apk add make` (recettes version/version-check des tests lot 85 et repro 87 complets) ; exclusions `.gitignore` et `scripts/*` levées du dockerignore de test ; l'image de PROD reste sans make et sans scripts/ (contrat lot 52) ; gardes : tests/test_lot93_image_test_completude.py, repro scripts/repro_lot93_image_test_completude.py (12/12 AVANT état lot 92, 0/12 APRÈS)
- `Makefile` — raccourcis Docker ; lot 85 : recettes `version`/`version-check` (source unique `pyproject.toml`) ; lot 87 : `make version` régénère aussi le fichier `VERSION` dérivé (jamais édité à la main) et `version-check` vérifie pyproject ↔ CHANGELOG ↔ VERSION en lecture seule (il ne régénère plus le fichier qu'il contrôle) ; lot 96 : cible `egress-reset` (purge par labels `com.docker.compose.project` de l'état compose du projet — rm -f des conteneurs puis disconnect -f/network rm des réseaux, volumes nommés et autres projets intouchés, cible tolérante) et réessai unique dans `egress-up` (premier up échoué → reset → second up, échec fermé ; SANS --remove-orphans : le WARN orphelin de l'agent est bénin — l'agent appartient à l'invocation fusionnée, même projet compose) ; cohérence `COMPOSE_PROJECT` ↔ `name:` du compose testée (tests/test_lot96_egress_reset.py)
- `docker-compose.egress.yml` — réseau interne + proxy Squid filtrant
- `docker-compose.agent.yml` — conteneur IA séparé, sans token GitLab
- `docker/egress-proxy/allowlist.txt` — domaines autorisés en sortie
- `docker/npm-tools/` — outils npm de l'image : lockfile, `check-lock.js`, `sync-args.js`, `compare-lock.js` ; lot 81 : `compare-lock.js` compare le lockfile EN ENTIER (lockfileVersion, dépendances indirectes, os/cpu, optional/dev, engines) en ignorant l'ordre des clés, et `sync-args.js` refuse un ARG géré déclaré plusieurs fois
- `.gitlab-ci.yml` — CI : test, typecheck, lint, npm-lock, smoke, renovate
- `.github/workflows/` — CI GitHub (lot 88) : `ci.yml` (miroir du .gitlab-ci.yml : pytest sur le même digest pinné + smoke, sur push/PR ; lot 107 : le job pytest tourne dans python:3.12-slim SANS make — les tests make-dépendants y sautent via la garde `_make_disponible()` pattern lot 85, le repro lot 87 l'a rejointe après le constat « job pytest rouge / smoke vert » et un balayage AST interdit la récidive, l'audit lot 87 restant fail-closed et verrouillé ; lot 111 : la suite pytest du job ne trébuche plus SANS défaut du code — la capture des sommeils du lot 69 (`sans_sommeils`) ne compte que les sommeils demandés par le paquet opencode_pipeline (time.sleep est un attribut GLOBAL : un thread tertiaire ne condamne plus le contrat, chaque sommeil ignoré est nommé avec sa pile — ligne `[lot111]` sur la sortie du test rouge) et la fenêtre du flaky test_agent_limits passe de 0.08 à 0.5 s ; lot 106 : le build du job smoke passe par le builder buildx `opencode-ci` (driver docker-container) + cache GHA `type=gha` branchés sur `BUILD_COMMAND` du Makefile — défaut local inchangé — et une étape finale `if: always()` affiche df/docker system df/buildx ls même en échec ; lot 108 : une étape AVANT le build (action OFFICIELLE `actions/github-script@v7` épinglée comme checkout — aucune action tierce) exporte ACTIONS_RUNTIME_TOKEN / ACTIONS_RESULTS_URL / ACTIONS_CACHE_URL vers GITHUB_ENV — variables que le runner n'expose qu'aux actions JavaScript, jamais aux étapes `run` — export seulement si non vide, jeton MASQUÉ (`core.setSecret`) AVANT l'export, et le « Diagnostic final » dit « présent »/« absent » pour le jeton et l'URL sans jamais leur valeur ; un re-run rejoue le COMMIT du run, pousser main pour porter les lots) et `pipeline.yml` (lancement des issues GitLab status::todo : cron chaque début d'heure + SONDE GitLab en tête de job — run sauté ~1 min sans issue à faire, lot 90 ; lot 108 : la réponse de l'API passe au filtre par un FICHIER temporaire (mktemp droits 600, retiré par trap EXIT, printf builtin) — seul le chemin `REPONSE_FICHIER` traverse la frontière exec, une réponse >131 072 octets ne tue plus l'étape ; lot 109 : le filtre d'auteurs de la sonde est le miroir EXACT d'issue_trust (minuscules, préfixe @, entrées id:<n> appariées sur author.id) — une sonde plus restrictive que le pipeline sauterait des heures entières pour toujours, la parité est exécutée en vrai par tests/test_lot109_sonde_filtre_auteurs.py ; lot 110 : les repos GitLab gérés sont clonés dans ./data PAR LE WORKFLOW AVANT le précontrôle (étape « Clone les repos » — même mécanisme que git_ops._git_auth_env : jeton dans PIPELINE_GIT_TOKEN + credential helper éphémère GIT_CONFIG_*, JAMAIS dans l'URL ni un argv ; mkdir -p data avant tout docker compose + chown -R 1000:1000 (uid du conteneur) ; déjà cloné = ignoré ; nom invalide ou clone raté = ::error:: + exit 1) — le pipeline, LUI, ne clone JAMAIS (repos absents = missing_repos, échec fermé) ; dispatch, secrets → .env généré au runtime — jamais committé ni uploadé, DRY_RUN par défaut en dispatch, concurrency sans annulation, notification Telegram de fin de run lot 89 : always() non bloquante, résultat/durée/URL, chat id passé par VARIABLE TELEGRAM_CHAT_ID ; lot 112 : l'étape « Prépare le sous-arbre cgroup » active les contrôleurs À LA RACINE ET DANS opencode-agent.slice et affiche le pilote cgroup de docker, et une étape « Preuve de l'attach cgroup réel » (après build, avant run) exécute cgroups.readiness() dans les conditions EXACTES du conteneur (même image, même service compose — cgroup_parent + montage inclus), ::error:: + exit 1 si le filet ne peut pas être posé — PIPELINE_CGROUP_REQUIRED=false jamais posé ; lot 113 (preuve lot 112 rouge malgré le sous-arbre chowné : cgroup_parent non appliqué au conteneur) : la préparation pose cgroup-parent dans /etc/docker/daemon.json (fusion JSON stdlib) + redémarre docker, matérialise la slice (systemctl start) PUIS re-chowne, et la preuve VERROUILLE trois maillons — alignement résolu par compose (docker compose config --format json, stdlib : cgroup_parent vs montage CGROUP_DELEGUE, ::error:: avec les deux valeurs), placement RÉEL du conteneur (/proc/self/cgroup doit montrer 0::/opencode-agent.slice/... + uid du montage affiché, ECHEC PLACEMENT exit 3 avec remède AVANT la sonde), puis cgroups.readiness() — diagnostics du constat conservés) ; lot 114 (preuve lot 113 morte en KeyError: 'pipeline' à 0 s AVANT tout diagnostic : docker compose config n'inclut PAS les services à profiles: [run] tant que le profil n'est pas activé — contrairement à run, qui active le profil du service ciblé, preuve par l'exécution des run --rm pipeline réels 110-112) : la preuve résout avec --profile run (--profile run config --format json, même modèle que les run d'aval) et le bloc Python embarqué nomme ses échecs sur STDERR (stdout est capturé par LUS=$(...) : JSON invalide → « n'a pas produit de JSON lisible » ; service absent → « service 'pipeline' ABSENT de la config résolue (services vus : …) » + remède --profile run, exit 2) au lieu d'un KeyError brut, le shell nomme l'interruption, et le remède du placement imprime la commande docker info EXACTE (le lot 113 rendait {.CgroupVersion} : règle d'échappement {{ → { des f-strings) ; gardes : test_lot114_preuve_profile_run.py exécute le bloc embarqué POUR DE VRAI (extrait, déséchappé bash, dédenté, ligne vide réelle) et interdit tout accès direct ['services']['pipeline']) ; lot 115 (preuve toujours rouge sur pipeline #14, annotation statique identique pour les exits 3 et 1) : la préparation matérialise la slice DURABLEMENT avec un gardien (systemd-run --unit=opencode-agent-keeper --slice, systemd ne recycle pas une slice peuplée) APRÈS le restart docker puis contrôleurs + chown + VÉRIFICATION fail-closed (stat lu en retour, ::error:: + exit 1), la preuve ré-affirme le chown (répertoire + cgroup.procs) et le re-vérifie juste avant la sonde (maillon 1 bis), la sonde appelle cgroups.possession_montage() sur PIPELINE_CGROUP_ROOT et sort en exit 4 nommé si le montage n'appartient pas à 1000, et les échecs portent leur MAILLON dans les annotations (PLACEMENT code 3 / POSSESSION code 4 / ATTACH code 1 / code inattendu = infrastructure) — le succès est aussi nommé ; lot 117 (fusion du pipeline.yml corrigé sur GitHub avec l'état lot 115 de l'opérateur — « les configs sont bons ») : slice SANS TIRET surchargée au niveau du job (CGROUP_PARENT/CGROUP_DELEGUE opencodeagent.slice — systemd lit le tiret comme une hiérarchie), chemins opencode workspace, preuve par heredocs quotés (PARENT_ATTENDU par l'environnement, diagnostics_hote sur tout échec) avec les garanties lot 115 RÉ-APPLIQUÉES (gardien --slice=opencodeagent.slice remplaçant systemctl start + vérification fail-closed, maillon 1 bis, possession_montage exit 4, annotations par maillon) et QUATRE régressions du fichier GitHub refermées (filtre sonde hors de la boucle — parité lot 109, porte != 'false', remède complet, secret hors argv via printf + RUNNER_TEMP + sudo install) ; gardes : test_lot117_fusion_possession.py (8, filtre EXÉCUTÉ) + repro_lot117 (6/6 AVANT fichier opérateur, 0/6 APRÈS) ; le lot 116 (fusion parallèle de l'atelier depuis l'état lot 114) n'est pas dans cette lignée — ses fermetures sont ré-appliquées ici
- `renovate.json` — mises à jour automatiques des dépendances

## Commandes

```bash
pip install -r requirements-dev.txt   # dépendances de dev
pytest                                # suite complète, sans réseau
mypy                                  # typage (fichiers listés dans mypy.ini)
ruff check .                          # lint (ruff.toml)

make build          # image de prod
make test           # pytest && mypy dans l'image réelle (Dockerfile.test)
make lint           # ruff dans l'image de test
make smoke          # smoke_test.py dans l'image durcie
make check-config   # main.py --check-config (voir README pour les volumes des repos)
make check-egress   # idem derrière le proxy filtrant
make check-agent    # idem avec le conteneur IA séparé
make cgroup-setup   # sous-arbre cgroup v2 délégué côté hôte (une fois, sudo) — lot 98 : honore PIPELINE_CGROUP_ROOT et nomme un hôte sans cgroup v2 (cas v1) avec la sortie de secours ; lot 112 : défaut opencode-agent.slice (aligné cgroup_parent des compose — le conteneur doit y RÉSIDER, le chown seul ne suffit pas) et contrôleurs activés À LA RACINE ET DANS le sous-arbre ; lot 113 : matérialisation de la slice (systemctl start) PUIS re-chown et echo placement (cat /proc/self/cgroup dans le conteneur ; cgroup-parent dans daemon.json si le moteur n'applique pas cgroup_parent) ; lot 115 : matérialisation DURABLE par un gardien (systemd-run --unit=opencode-agent-keeper --slice — systemd ne recycle pas une slice peuplée, l'ancienne matérialisation systemctl start est remplacée) PUIS chown PUIS vérification fail-closed de la possession (stat lu en retour, refus nommé) — systemctl stop opencode-agent-keeper retire le gardien
make npm-lock-check # lockfile recalculé par le vrai npm, comme le job CI npm-lock
```

**Avant de rendre la main :** `pytest`, `mypy` et `ruff check .` doivent passer.
Le job CI `lint` est bloquant depuis le lot 26.

## Règles de code

- **Jamais `shell=True` ni d'interpolation shell.** Les commandes sont des listes d'arguments.
- **Code non fiable** (opencode, npm, mvn, tests des repos) : lance-le via `run_in_process_group`
  (`procgroup.py`), avec `env=untrusted_env(...)` (`hardening.py`). Ne lui passe jamais l'environnement complet.
- **Git** : passe par `git_ops.py`. Les hooks y sont désactivés, et `assert_safe_git_config` est appelé
  avant pull, stage, push et merge. Le token ne va jamais dans une URL, un argument ou un log.
- **Nouvelle option** : il faut quatre choses.
  - un champ dans `config.py` (variable d'environnement, valeur par défaut sûre) ;
  - une ligne dans `.env.example` ;
  - une ligne dans le tableau « Configuration » du README ;
  - un contrôle dans `config_check.py`, ajouté à `run_all_checks`, si une mauvaise valeur est dangereuse.
- **Langue** : logs, notes GitLab, messages Telegram et docs en français. Noms de code en anglais.
- **Typage** : code annoté, `mypy` propre — depuis le lot 83, toute fonction du périmètre
  mypy est annotée (`disallow_untyped_defs`) ; ruff couvre B/UP/I/W (les écartements
  ARG/PLR/SIM/RET/C4 sont écrits dans `ruff.toml`), et `scripts/check_docker_coherence.py`
  (six familles, CFG-06 : requirements-audit, Dockerfile.test, casse et références des ARG)
  est sous mypy.
- **Dépendances** : pas de nouvelle dépendance Python ou npm sans raison. Les versions sont épinglées.

## Tests

- Aucun appel réseau, aucun vrai GitLab, Telegram ou opencode. Utilise la fixture `config`
  (`tests/conftest.py`) et les faux clients `FakeGitLab` et `FakeTelegram` (`tests/test_pipeline_flow.py`).
- Les tests remplacent des noms précis : `opencode_runner.run_in_process_group` et `tests_runner.run`.
  Ne les renomme pas et ne change pas leur import.
- Toute correction de sécurité vient avec un test qui montre l'attaque refusée.
- Les tests ajoutés par chaque lot sont dans `tests/test_lotN_*.py`.

## Invariants de sécurité — ne pas affaiblir

Ne retire, ne contourne et ne désactive par défaut aucune de ces protections. Une option qui en désactive
une doit rester opt-in et être signalée par `--check-config`.

1. **Issues de confiance** : `ALLOWED_AUTHORS`, plus la provenance (`issue_trust.py`) : qui a posé
   `status::todo`, qui a modifié la description et le titre. Historique illisible = issue ignorée.
2. **Permissions de l'agent** (`agent_permissions.py`) : `git commit`, `git push` et toute écriture d'historique sont refusés à l'IA, ainsi que :
   force push, `--delete`, `--mirror`, `git config --global`, `remote set-url`, `sudo`, `| sh`, `rm -rf` dangereux.
3. **Environnement sans secrets** (`hardening.py`) : `GITLAB_TOKEN`, `TELEGRAM_BOT_TOKEN` et
   `LOG_VIEWER_PASSWORD` ne sont jamais transmis à l'IA ni aux tests.
4. **Git** : hooks désactivés ; un réglage dangereux dans `.git/config` bloque le run.
5. **Staging** : `stage_changes` n'ajoute jamais `node_modules`, `dist`, `.env*`, les clés ni les logs.
6. **Secrets** : scan gitleaks bloquant avant le push. La config gitleaks du repo cible est ignorée, et
   le secret n'est jamais recopié dans une note ou un log.
7. **Garde-fou des tests** : les tests désactivés ou modifiés par l'auto-correction sont signalés.
8. **Conteneurs** : image durcie (`--read-only`, `--cap-drop=ALL`, `no-new-privileges`), `USER node`,
   sortie réseau par le proxy à liste blanche, conteneur IA sans token GitLab.
9. **Chaîne d'approvisionnement** : versions et sha512 épinglés dans le Dockerfile, lockfile npm vérifié.

## Dépendances npm de l'image

- Les outils (opencode-ai, ecc-universal, ecc-agentshield) sont dans `docker/npm-tools/`.
- N'édite pas `package-lock.json` à la main. Régénère-le avec
  `cd docker/npm-tools && npm install --package-lock-only --ignore-scripts`.
- Ensuite, réaligne les `ARG *_VERSION` et `*_SHA512` du Dockerfile avec `sync-args.js` (sans `--check`).
- `make npm-lock-check` doit passer.

## Documentation

- Une fonctionnalité se documente dans le README dans la même modification : section concernée,
  plus la section « Structure » pour un nouveau module.
- Les labels `status::` sont décrits dans « Que devient une issue ? ». Ne les renomme pas sans mettre
  à jour cette section et les tests.
- Ne recopie pas le README ici : complète ce fichier seulement pour une règle de travail.

## Points non vérifiés

- opencode 1.18.34 : on suppose que `OPENCODE_CONFIG_CONTENT` passe avant l'`opencode.json` du repo,
  et que la dernière règle qui correspond l'emporte.
- GateGuard (ECC) n'existe que sous forme de hooks Claude Code : il est inactif sous opencode.

## E2E de tâche (lot 27)
- TASK_E2E_ENABLED=false par défaut ; ne jamais transformer un E2E absent/ignoré en succès.
- Pour Angular activé : e2e/tasks/issue-<IID>.spec.ts, @playwright/test local, vraie sortie JSON.
- Ne pas changer les specs de tâche pendant l'auto-correction des tests unitaires.
- Ne pas ajouter de socket Docker, de --no-sandbox global, de NO_PROXY pour les services externes
  ou de tokens du pipeline aux commandes E2E. La v27 n'installe ni MCP ni navigateur.


## Captures E2E (lot 28)
- TASK_E2E_SCREENSHOTS_ENABLED est opt-in ; publication par le pipeline, jamais depuis le navigateur.
- Uniquement PNG attribués par le rapport Playwright à une spec de l'issue et un résultat échoué.
- Refuser symlinks, liens durs et chemins hors de l'output de l'exécution courante ; bornes quantité/taille.
- DRY_RUN interdit les uploads et notes. Un échec d'upload ne transforme pas un échec test en succès.
- Les pixels ne sont pas expurgés automatiquement ; aucune donnée de production dans les tests.

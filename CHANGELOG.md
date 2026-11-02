# Changelog

Toutes les évolutions notables du pipeline sont listées ici, de la plus récente
à la plus ancienne. Le format suit [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/)
et le versionnement suit [SemVer 2.0.0](https://semver.org/lang/fr/).

La source unique du numéro de version est `pyproject.toml` (lue par
`make version`) ; chaque version est portée par un tag git annoté `v<version>`
posé sur le commit de publication. Le détail lot par lot (verdicts et preuves)
vit dans `LOTS.md` ; cet historique n'est pas répété ici.

## Non publié (prochaine version)

### Ajouté
- Mode développement `DEV_MODE=true` : niveau DEBUG, commandes affichées, prompts envoyés à l'IA écrits en entier
  (secrets masqués), étapes `[DEV]`, dernière sortie de l'IA à chaque battement de l'agent.
- Chemin complet des logs : ligne `[logs] Fichier de log …` (chemin conteneur, chemin hôte, lien `file://`, visionneuse)
  à chaque log réservé ; `HOST_DATA_DIR` (posé par `passage.sh`).
- Service agent : battement toutes les 30 s (durée, octets, processus), chien de garde `flutter test`
  (`AGENT_FLUTTER_TEST_MAX_SEC`), garde d'inactivité de `opencode run` (`AGENT_AI_STALL_SEC`, `AGENT_AI_QUIET_SEC`),
  cause d'un code 126 écrite dans les logs de l'agent.
- Flutter : `flutter test --concurrency=N` (`FLUTTER_TEST_CONCURRENCY`, défaut 1), y compris pour les appels de l'IA
  (enveloppe `docker/flutter-wrapper.sh` dans l'image agent) ; journaux `[tests] lancement / terminé`.
- `passage.sh` et `boucle.sh` : un passage ou une boucle par type de projet, avec verrou et rejeu automatique de
  `make cgroup-setup`.
- README : section « Déploiement : en local ou sur un VPS (node, angular, spring boot, flutter) ».

### Modifié
- Un timeout des tests (code 124) ne lance plus de correction par l'IA (`AUTOCORRECT_ON_TIMEOUT=true` rétablit l'ancien comportement).

## [1.0.0] - 2026-10-20

Première version stable. La promotion suit la règle posée à la rc : le tag
1.0.0 n'est posé qu'après une validation de bout en bout sur une vraie issue —
elle est faite : en mode agent (`AGENT_RUNNER_URL`), le run opérateur est allé
au bout du traitement tests/commit/push/MR, rendu possible par les lots 97-98
(filet cgroup vérifié AVANT le premier run, raison du service agent rendue au
log de la tâche, résolution des commandes rétablie). Douze lots supplémentaires
(87-98) sont livrés depuis la rc.1, tous détaillés avec leurs preuves dans
`LOTS.md` : fichiers de release (87), automatisation GitHub Actions et cadence
sous garde de quota avec sonde GitLab (88-90), fiabilité du build et de la
fumée — warmup opencode, téléchargement gitleaks résilient au DNS, image de
test complète (91-93), observabilité du mode agent — tmpfs du warm home,
`.gitignore` de config opencode, état Compose obsolète, message du service
agent, filet cgroup et 127 latent, hôte sans cgroup v2 nommé (94-98). Le job
CI `smoke` (build+test) dont l'échec était connu a ses trois causes corrigées
dans la lignée ; son re-run est décrit au `GUIDE_EXPLOITATION.md` § 7.

### Ajouté
- Fichiers de release : `LICENSE` (MIT, texte canonique), fichier `VERSION`
  dérivé régénéré par `make version`, `make version-check` en lecture seule
  (lot 87).
- Automatisation GitHub Actions : `.github/workflows/pipeline.yml` (cron +
  dispatch avec inputs, cadence ajustée chaque début d'heure, sonde GitLab,
  garde de quota, notifications Telegram de fin de run) (lots 88-90).
- Exploitation : `make cgroup-setup` (le geste hôte devient une commande),
  contrat `/health` v3 du service agent (état du filet cgroup),
  `PIPELINE_CGROUP_ROOT`/`CGROUP_DELEGUE` honorés par le code et la recette,
  sortie de secours `PIPELINE_CGROUP_REQUIRED=false` documentée (lots 97-98).

### Corrigé
- Build et fumée : échauffement de opencode masqué par le tmpfs `/home/node`
  (94), `.gitignore` de config maintenu par opencode en conteneur durci (95),
  état Docker Compose obsolète réseau/conteneur (96), téléchargement de
  gitleaks résilient aux pannes DNS du builder (92), image de test complète —
  `make test` vert de bout en bout (93).
- Mode agent : le message du service agent (raison d'un refus) n'est plus
  perdu — il atteint le log, l'extrait console et le viewer (97) ; le filet
  cgroup est vérifié AVANT le premier run : l'issue n'est plus brûlée sur un
  échec annoncé (97) ; le 127 latent derrière le 126 est fermé (PATH/HOME du
  service, jamais injectables) (97) ; un hôte sans cgroup v2 est NOMMÉ avec
  sa sortie de secours au lieu d'un renvoi à la doc (98).

## [1.0.0-rc.1] - 2026-10-19

Première version candidate à la publication. Les 86 lots d'améliorations
successifs sont livrés et la suite de validation est verte : pytest, ruff,
mypy sur les sources, node --test, sync-args, compare-lock et cohérence
Docker (six familles). L'audit externe réalisé sur l'état lot 84 ne relevait
aucun défaut bloquant dans le code ; les trois points de mise en publication
qu'il listait sont traités par le lot 85, et les trois contournements du scan
de secrets et de la barrière de publication qu'il a ensuite reproduits sur
l'état lot 85 sont fermés par le lot 86 (le tag `v1.0.0-rc.1` porte l'état
après ces correctifs).

### Ajouté
- Publication : source unique de version (`pyproject.toml`), `CHANGELOG.md`
  (ce fichier), recette `make version` et `GUIDE_EXPLOITATION.md` — guide
  d'exploitation court (installation, variables obligatoires, profil de
  production) séparé du README, qui reste l'historique thématique complet.
- Fichiers de release (lot 87) : `LICENSE` (MIT, texte canonique) et fichier
  `VERSION` dérivé — régénéré par `make version`, jamais édité à la main ;
  `make version-check` vérifie pyproject ↔ CHANGELOG ↔ VERSION en lecture
  seule (il ne régénère plus le fichier qu'il contrôle : une VERSION périmée,
  divergente ou absente est refusée, pas corrigée en silence).
- Reproduction opérateur commitée dans le dépôt : `scripts/repro_lot81_fumee_outils.py`,
  `scripts/repro_lot82_reliqats_audit.py`, `scripts/repro_lot82_viewer.cjs` et
  `scripts/repro_lot84_bloquants_securite.py` (cités par la documentation mais
  restés hors dépôt jusqu'ici). Une garde testée garantit désormais que tout
  `scripts/<fichier>` cité par README.md, LOTS.md, AGENTS.md,
  GUIDE_EXPLOITATION.md et SECURITE_ADVERSARIALE.md existe réellement.

### Corrigé
- `git_ops.run` renvoie un `CmdResult` avec exit_code 126 (convention Unix :
  trouvé mais non exécutable) quand le lancement échoue avec PermissionError ;
  avant ce lot, seule FileNotFoundError (127) était traitée et une
  PermissionError remontait en traceback, interrompant le pipeline.
- Sécurité (lot 86) : `GIT_NO_REPLACE_OBJECTS=1` imposé à toutes les commandes
  git du pipeline et aux passages gitleaks, et publication refusée si un
  mécanisme de substitution existe dans `.git/` (refs `refs/replace/*`,
  `info/grafts`, `info/attributes`) — les contrôles ne peuvent plus lire le
  faux pendant que le push transmet le vrai ; l'extraction du scan écrit des
  noms neutres sans extension (la allowlist d'extensions de gitleaks ne peut
  plus faire taire un scan) ; un fichier publié non scanné (> 8 Mo, gitlink)
  refuse la publication, sauf exception explicite de l'opérateur
  (`STATE_DIR/.pipeline-scan-exceptions`).

## [0.x] — lots 1 à 84

Le pipeline s'est construit par 84 lots successifs, chacun livré avec sa
preuve (reproduction du défaut avant correction, suite de validation verte,
packaging vérifié par les deux chemins opérateur). Les grandes familles :
orchestration GitLab et MR testées (lots 1-30), durcissement conteneur et
réseau (14-16, 50, 73, 84), agent opencode et outils (41-49), viewer de logs
sécurisé (27, 76, 80, 82, 83), barrières de publication et anti-évasion
(56-62, 74, 84), observabilité et tests (63-72, 77-83). Le détail complet,
avec les verdicts de l'audit externe, est dans `LOTS.md` et le README
(rubriques thématiques).

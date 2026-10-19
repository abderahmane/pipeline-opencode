# Suite de tests

## Installation

```bash
pip install --require-hashes --only-binary=:all: -r requirements-dev.lock --break-system-packages
```

## Typage statique (mypy)

```bash
mypy
```

Config dans `mypy.ini` à la racine. `files` couvre `opencode_pipeline/`,
`main.py`, `debug_task.py`, `watchdog.py`, `smoke_test.py` (couvert depuis le
lot 13, comme les scripts de vérification de `scripts/`, dont
`check_docker_coherence.py` depuis le lot 83) — pas `tests/` (scripts de test,
pas l'API du pipeline ; voir le commentaire dans `mypy.ini` pour les inclure).

Le lot 83 a durci le mode : `disallow_untyped_defs` (toute fonction du
périmètre est annotée), `strict_equality`, `no_implicit_reexport`,
`disallow_untyped_decorators`, `disallow_subclassing_any`. Les restes vers
`--strict` sont mesurés et écrits dans `mypy.ini` :
`disallow_any_generics` (90 erreurs `type-arg`), `warn_unreachable` (7 erreurs
dont 5 gardes sur l'annotation mensongère de `CmdResult.stdout` — l'annotation
véridique fait éclater 92 erreurs en aval, chantier séparé).

### Pour durcir progressivement

Une fois `mypy` propre en mode actuel, options pour aller plus loin (à activer
une par une dans `mypy.ini`, chacune peut faire remonter de nouvelles erreurs) :
- `disallow_any_generics = True` — interdit `list`/`dict` nus sans paramètres
  (90 erreurs mesurées au lot 83, annoter suppose de connaître le type réel
  des valeurs, pas mécanique)
- `warn_unreachable = True` — statements inatteignables (7 erreurs mesurées,
  dont l'annotation `CmdResult.stdout` à retyper d'abord)
- `--strict` (mode complet) une fois les précédents propres

## Lancer tous les tests

```bash
pytest
```

## Lancer un seul fichier / un seul test

```bash
pytest tests/test_pipeline.py
pytest tests/test_pipeline.py::test_autocorrect_gives_up_after_max_attempts
```

## Avec couverture (optionnel)

```bash
pip install pytest-cov --break-system-packages
pytest --cov=opencode_pipeline --cov-report=term-missing
```

## Organisation

| Fichier | Couvre |
|---|---|
| `conftest.py` | Fixtures partagées : `config` (config isolée dans un dossier temporaire), `sample_issue`, `sample_issue_grouped` |
| `test_config.py` | Valeurs par défaut, surcharge par variable d'environnement |
| `test_lock.py` | Verrou anti-doublon : acquisition, verrou actif, verrou périmé, libération |
| `test_retry.py` | Décorateur de retry générique (exceptions, `CmdResult.ok`, épuisement) |
| `test_opencode_runner.py` | `slugify`, `sanitize_prompt` (guillemets, commentaires HTML, caractères de contrôle), `generate_branch_name`, `run_task` |
| `test_gitlab_client.py` | `issue_to_task` (parsing des issues), appels API GitLab (dry-run inclus) |
| `test_telegram_client.py` | Envoi de message (dry-run, succès, échec HTTP, erreur réseau) |
| `test_git_ops.py` | **Vrais dépôts git locaux** (pas de mock) : redaction du token dans les logs, `run()`, `has_changes()`, `commit_and_push()` |
| `test_procgroup.py` | **Vrais processus** : au timeout, tout l'arbre est tué, y compris un petit-enfant qui ignore SIGTERM et garde le pipe ouvert. Teste aussi `run_task` et `git_ops.run` de bout en bout, et la séquence SIGTERM → SIGKILL (mock) |
| `test_lot39_partial_output.py` | Sorties partielles au timeout : UTF-8 coupé ou invalide (timeout et chemin nominal), mode texte/binaire, descendant setsid gardant le tube, volume au-delà du tampon du pipe, absence de doublon, récupération des tampons internes, interruption pendant la collecte, commande suivante sans fuite de descripteurs |
| `test_lot40_publish_gate.py` | Barrière de publication : classification du diff publié (tests, config de test, CI, scripts de validation, dépendances, sensible, chemins inhabituels), politique block/allow et exceptions traçables, empreinte du contenu (dérive validation→push refusée, panne d'empreinte, baseline manquante), rapport JSON STATE_DIR, constat de sécurité tracé, neutralisation impossible depuis le repo |
| `test_lot41_durable_state.py` | État durable du run : écriture atomique (replace interrompu = ancien contenu intact, lien symbolique remplacé non suivi, borne de phases), marqueur d'interruption conservé, `attempt_no` cumulé, archives `interrupted` (dernière étape confirmée, actions en suspens), réconciliation push présent/absent/indécis SANS action distante, état malformé/vide, historique incomplet, verrou ancien format, interruptions simulées après chaque étape (sélection, IA, fenêtre commit+push, après push avant MR, statut), erreur gérée ≠ interruption, deux tentatives simultanées, reprise d'une tâche terminée, divergence locale/GitLab |
| `test_lot42_gitlab_idempotence.py` | Opérations GitLab idempotentes : les 11 scénarios obligatoires (push réussi à réponse perdue confirmé par SHA, MR créée à réponse perdue réutilisée, MR existante sur la bonne branche réutilisée avant tout POST, MR incompatible refusée, 429 + Retry-After respecté (client et Telegram), 500 transitoire réconcilié puis renvoyé seulement si l'absence est prouvée, 401/403 sans boucle, conflit de branche sans nouvel essai, deux workers = une seule MR, notification à réponse perdue jamais renvoyée, réconciliation API indisponible = aucune écriture) + classification des erreurs, backoff progressif + jitter plafonné, `branch_head` tri-état, réponse 2xx illisible, journalisation `op=...` sans jeton, identité stable des reprises |
| `test_lot43_budgets_ia.py` | Budgets IA : les 9 scénarios obligatoires (budget épuisé en développement multi-repo avec note explicite, budget épuisé en auto-correction sans aucun appel, répétition de la même erreur sur dépôt git réel — correction qui réintroduit l'état initial, diff inchangé entre deux tentatives, timeout fournisseur → dégradation contrôlée avec tâches restantes intouchées et modèle inchangé, 429 → remise en file anti-boucle + arrêt du lot, métadonnées de coût indisponibles (aucun champ coût/jeton nulle part), arrêt propre sans perte des logs (manifeste + fichiers + récap Telegram + historique), reprise avec budget partiellement consommé (autorisée puis refusée au plafond, 0 = interdit)) + compteurs TaskBudget, registre borné et réinitialisé par run, callback `on_attempt` par tentative, budget du run entre tâches et entre repos, détection de stérilité unitaire, classification fournisseur (124/75/429/5xx ≠ config), comptage des tentatives antérieures, compatibilité positionnelle de `AutocorrectOutcome` |
| `test_lot44_securite_adversariale.py` | Tests adversariaux : chaque ligne de la matrice `SECURITE_ADVERSARIALE.md` (menace → protection → test → résultat attendu observable) est reliée à un test et réciproquement (correspondance bijective imposée dans les deux sens ; la table ci-dessous s'arrête au lot 61 — les suites des lots suivants suivent la même convention lot par lot, voir `LOTS.md`) — issues demandant les secrets sans effet (env assainie, config instantanée), permissions non élargissables par un texte (config d'agent hostile neutralisée, règles du pipeline toujours chargées), provenance GitLab vérifiée et échec fermé, secrets masqués dans sorties/logs/tracebacks/erreurs git et notes sans valeurs, chemins évadants refusés (`_repo_dir_problem`, `chemin_inhabituel` bloqué même en allow, `.env` jamais neutralisé, noms de logs jamais des chemins), symlinks refusés (repo, fichier d'état O_NOFOLLOW, viewer), verdicts absents/ambigus/défaillants jamais autorisants (scan bloquant → IA non lancée, politique incohérente refusée, mode inconnu → block, scan secrets indisponible → `secret_detected` sans commit/MR, tests non passés → bloqué), viewer réel en HTTP (401/429, traversée/NUL/absolu refusés, symlink/FIFO/dossier/hardlink 404, text/plain nosniff, escapeHtml/safeMrUrl vérifiés en Node, page sans réflexion), garde de marqueurs sans angle mort (lot 74/79), config d'agent du dépôt non publiable (`config_agent` bloquée et non négociable, lot 81), hygiène automatique sans secret réel ; les limites de la matrice sont énoncées dans « Limites connues de la matrice » (SECURITE_ADVERSARIALE.md, lot 81) |
| `test_lot46_performance_maintenabilite.py` | Performance mesurée et maintenabilité : lecture groupée de la classification (équivalence + comptage + repli), registre des coûts de sécurité (`sec`), cache npm invalidé par `.npmrc`, cohérence des dépendances (dépôt réel et arbres cassés), extraction `reports.py` (compat + formats) |
| `test_lot48_autocorrect_caracterisation.py` | Caractérisation de la boucle d'auto-correction : écrite AVANT l'extraction vers `autocorrect.py` et restée verte sans modification après — coutures stables (patchs `pipeline.run_tests` / `run_task` / `snapshot_tree`), dépôts git réels et stimuli authentiques (OOM 137, registre npm, ECC par config) : succès au premier coup, correction en 1 et 2 tentatives (modèle, prompt, log, timeout borné par le budget), repli ECC dans la même tentative, budgets temps/tâche épuisés avant toute correction, OOM et panne env sans correction (avant et après tentative), type de repo inconnu, stérilité diff inchangé et répétition d'état, fichiers de test signalés seulement si les tests finissent par passer |
| `test_lot48_cloture.py` | Clôture : `budgets.end_ledger()` + `costs.end()` fermés dans le finally de `run_pipeline` (interruption KeyboardInterrupt et erreur Runtime compris, idempotence), aucun import de `pipeline` dans `autocorrect.py` (AST), re-exports compatibles (`AutocorrectOutcome`, wrapper), coutures de l'extraction obligatoires (pas de repli silencieux), décision `_write_test_log` reste dans pipeline |
| `test_lot50_profil_securite.py` | Profil de sécurité : les dix familles — production valide, `ALLOWED_AUTHORS` vide refusé, booléen malformé refusé sans écho de valeur, protection obligatoire désactivée refusée, contradictions refusées (contournement /proc, écriture git par l'IA, test sans DRY_RUN, egress annoncé sans proxy), secret absent, mode test isolé (`DRY_RUN=true` exigé), refus AVANT toute mutation GitLab (pipeline et debug non appelés), aucun secret dans les refus, compatibilité `dev` et `.env.example` ; lecteurs runtime stricts (`env_flags`) |
| `test_lot60_mode_additions.py` | Mode `additions` de la barrière de publication (défaut) : `_pure_additions` (sous-séquence ligne à ligne — insertions pures acceptées, modification/suppression/réordonnancement/`\n` final retiré refusés, contenu tronqué = échec fermé), branche de politique (ajouts purs signalés avec exception tracée, marqueurs de skip toujours bloquants, `block` strict inchangé, `allow` inchangé), vrais dépôts git (4e test ajouté = signalé, assertion affaiblie/supprimée/réordonnée = bloqué, `return` inséré = risque résiduel documenté, correction IA = toujours bloquée), défaut `Config` hermétique, posture production (avertissement simple, `allow` toujours refusé, protection « publication contrôlée » active) |
| `test_lot61_filet_publication.py` | Filet de publication élargi : `_diff_entries` renvoie `None` sur diff illisible (échec sous-processus OU sortie incomprise) et `evaluate_publication` refuse (échec fermé), snapshots (`__snapshots__/`, `*.snap`), `tests.py`/`test.py`, `testing/`, `IT*.java`/`*ITCase.java`, `cypress/support|plugins`, `phpunit.xml(.dist)`/`wdio.conf.*`/`vitest.workspace.*`, `vite.config.*` au contenu (bloc Vitest `test` avant ou après, faux positifs `latest:`/URL exclus), nouvelles familles de désactivation (unittest, Go `t.Skip`, mocha `this.skip`, `.todo`/`.fixme`, TestNG `enabled=false`, RSpec `skip`, `QUnit.skip`) sans faux positif (`skipping`, pas d'écart), Cargo/deno signalés, `package.json` sous tests/ garde son détail, agent_rules.md cohérent avec le défaut additions |
| `test_tests_runner.py` | Choix de la commande de test selon le type de repo |
| `test_pipeline.py` | `select_batch`, `_safe`, boucle d'auto-correction, diagnostic de tâche ciblée, récapitulatif Telegram |
| `test_config_check.py` | Les checks de `--check-config` |
| `test_autocorrect_guard.py` | **Vrais dépôts git** : fichiers de test modifiés par l'auto-correction (photo avant/après, script `test` de `package.json`), notes d'issue et de MR |

## Ce qui n'est PAS testé (et pourquoi)

- **`create_or_checkout_branch` en conditions réelles** (avec un vrai `git pull` sur un remote) : nécessite un accès réseau à un vrai repo GitLab. Le chemin "dossier absent" est testé ; le reste est couvert par les tests manuels en dry-run dans Docker.
- **Un vrai run OpenCode** : `run_task`/`generate_branch_name` sont testés avec `run_in_process_group` mocké (le kill du groupe est testé à part dans `test_procgroup.py`) — jamais un vrai appel au CLI `opencode` (payant, lent, non déterministe).
- **L'orchestration complète de `_run_pipeline_locked`** de bout en bout : chaque brique est testée séparément ; un test d'intégration complet mock trop de choses pour rester utile — le dry-run réel dans Docker joue ce rôle.

### Correctif avant-tests
`test_avant_tests.py` couvre nommage sans IA, scans stricts et tous les repos avant l'IA,
refus/preservation des modifications locales avec Git réel, confirmations GitLab PUT+GET,
échecs multi-repos et propagation transitive. Aucun service externe réel n'est exercé.
Les anciens tests de comportement destructif et de livraison multi-repo partielle ont été
actualisés explicitement : ils vérifient désormais le refus/preservation et l'exclusion complète.

### Log-viewer intégré
`tests/test_log_viewer.cjs` : HTTP local, auth, refus des liens/traversées, sorties
bornées, rendu HTML dans un DOM minimal, chemins DATA_DIR/STATE_DIR et historique
courant. À lancer avec `make viewer-test` ou le job CI Node ; pytest seul ne les lance pas.

Point 6 : `test_gitlab_instance.py` (API simulées, helper Git réel local, URL HTTPS/port/préfixe, redirections, CA) et `test_gitlab_viewer.cjs` (rendu du lien MR auto-hébergée). Aucun GitLab réel appelé.

- `test_run_logs.py` : réservations exclusives, runs répétés, manifeste et interruptions,
  notifications multi-repos, URL configurable et conservation.
- `test_viewer_errors.cjs` : HTTP local + exécution du JS réellement servi dans un DOM
  simulé, erreurs/Réessayer, liens historiques, filtres de run et réponses tardives.

## Logs/viewer 4–6

- `test_history_limits.py` : plafonds bytes/count, migration, compactage atomique,
  symlinks, contention et écritures concurrentes.
- `test_viewer_operations.cjs` : HTTP réel curseurs/UTF8, téléchargement borné,
  confinement, pagination >16 MiB, filtres, santé et limiteur Basic.
- `test_viewer_errors.cjs` : DOM simulé du JS réellement servi, Pause/Reprendre,
  recherche échappée, métriques, pagination et requêtes tardives.

- `test_bounded_output.py` : plafonds OpenCode, rapports ECC partiels refusés,
  pipe local réel, tails bornées, retries, transport distant et fd/threads.
- `test_viewer_cache.cjs` : cache catalogue, index metadata et LRU stats,
  invalidation inode/mtime/ctime, expiration temporelle, filtrage, fallback
  streaming et confinement symlinks cache chaud.


### Précontrôle et limites du serveur
- `test_agent_limits.py` : sockets HTTP locaux, saturation/récupération, délais
  idle et deadline anti-drip, santé pendant commande, mutex global jusqu'au
  cleanup, allocation/thread échoué et déconnexion client.
- `test_startup_checks.py` : précontrôles réels locaux/Git, GET GitLab simulés,
  santé distante HTTP locale, refus avant run/verrou/heartbeat/mutations,
  sondes sûres et suppression, outils, isolement et contrats.
- Les tests historiques d'ordre de `main`/mapping d'exit utilisent explicitement
  une garde réussie ; les tests ci-dessus exercent la vraie garde.


### Régressions sorties / supply chain
`test_output_redaction.py` couvre les frontières d'octets, UTF-8, flush final,
quota brut multi-retries, transport distant, logging/tracebacks et notifications.
`test_build_hashes.py` vérifie les contrats de lock, digests et jobs CI.
Ces tests statiques ne remplacent pas Docker build/Trivy/staging.


### Rafraîchissement navigateur
`test_viewer_refresh.cjs` ajoute 21 régressions sur le script réellement servi
par HTTP, avec DOM et horloge contrôlés : timeout fetch/corps, réponses tardives,
annulations, ownership des tickets, visibilité, pageshow et backoff/Retry-After.

### Observabilité des runs
`test_lot45_observabilite.py` : corrélation `attempt_id` + phases horodatées dans
l'historique (run réussi et interrompu), masquage des secrets avant écriture, garde
de taille (phases sacrifiées avant l'enregistrement), timeouts IA distincts (code
124), compatibilité des anciens enregistrements et lignes tronquées, phases trafiquées
absorbées.
`test_viewer_observabilite.cjs` : les 11 scénarios obligatoires du lot sur serveur
réel (VM) et client réel (DOM) — historique vide, historique ancien, ligne JSONL
tronquée, événement incomplet, tâche sans coût connu, timeout et reprise, filtrage
combiné (+ 400 sur paramètre invalide), grand historique (filtres corrects, cache
stats sans relecture), grand nombre d'événements, contenu HTML hostile échappé
(lignes et panneau détail), secret factice dans stdout/stderr/messages d'erreur
jamais affiché (masquage glpat-/AKIA/Bearer/Authorization/*_TOKEN=), coût estimé
signalé, régression des fonctionnalités existantes.
Les anciennes suites de rendu reçoivent les primitives standard du navigateur,
sans désactivation des tests. `browser_check.py` (fourni dans `validation/`)
exerce en outre Chrome local headless avec sandbox sur fixtures HTTP lentes :
timeout en-têtes/corps puis récupération, et changement de sélection.
Aucun de ces tests ne constitue le parcours GitLab/OpenCode de staging.

### Clôture
`test_lot48_autocorrect_caracterisation.py` (14) et `test_lot48_cloture.py` (8) :
voir la table « Organisation » ci-dessus. `test_viewer_lot48.cjs` : agrégation du
champ `sec` dans `/api/stats` comme l'IA (un run mesuré, un sans — rien d'inventé,
index borné en compteurs), `sec` malformé (chaîne, tableau, nombre) ignoré sans
crash, et affichage honnête de la carte « Contrôles sécurité » sur la source
cliente réellement servie (`—` sans mesures, « (partiel) » si couverture incomplète).

### Tâche fichier et livraison locale
`test_lot49_tache_fichier.py` (17) : option `--task-file` (L41-0). Chemin heureux
bout en bout sur dépôt git réel — commit créé sur la branche de travail, AUCUN
push (patch sur `_push` qui lève), `GitLabClient` jamais construit (classe patchée
qui lève), verrou libéré, `results/<id>/report.md` + `<branche>.patch` en 0600,
patch applicable sur un clone neuf ; onze refus de validation (fichier absent/vide/
trop gros/lien symbolique/UTF-8, chemin hors des racines autorisées, clé d'en-tête
inconnue, repos manquant/hors périmètre/non cloné, en-tête non fermé) avant tout
démarrage d'agent ; replis `_extract_section` épinglés ; rapport écrit même si le
run échoue. Cinq contrôles par mutation (porte push, branche de livraison, refus
symlink, construction GitLabClient, code de sortie 5) : tous détectés.

### Profil de sécurité appliqué
`test_lot50_profil_securite.py` : les dix familles imposées — profil production valide
(le run démarre, diagnostic affiché) ; `ALLOWED_AUTHORS` absent ou vide en production
(refus critique) ; booléen invalide (`Config` refuse, message sans écho de la valeur,
même quand elle ressemble à un secret) ; protection obligatoire explicitement
désactivée (scan de secrets, AgentShield, permissions, hooks, intégrité du push,
contournement /proc) ; configurations contradictoires (production + contournement,
production + écriture git par l'IA, test + `DRY_RUN=false`, egress annoncé sans proxy) ;
secret `GITLAB_TOKEN` absent (refus avant tout) ; mode test sans publication
(`SECURITY_PROFILE=test` exige `DRY_RUN=true`) ; refus AVANT toute mutation GitLab
(`run_pipeline` et `debug_task` jamais appelés) ; aucun secret dans les messages de
refus ; compatibilité (défaut `dev` inchangé, config `.env.example` acceptée, lecteurs
runtime stricts alignés). Le test de dérive (`test_env_drift.py`) reconnaît le
nouveau mécanisme de consommation `env_flags.env_bool/env_choice`.

### Mode additions de la barrière de publication
`test_lot60_mode_additions.py` : `_pure_additions` en pur (sous-séquence ligne à ligne —
insertions au milieu/à la fin, fichier sans `\n` final augmenté, fichier vide rempli,
duplication ; refus : ligne modifiée/supprimée/réordonnée, `\n` final retiré, fichier
vidé, réordonnancement sous un ajout ; contenu tronqué = échec fermé) ; branche de
politique en mode `additions` (ajouts purs signalés avec exception tracée, modification
bloquée, marqueurs de skip bloquants même en ajout pur, `block` strict inchangé, `allow`
inchangé, autres catégories intouchées) ; vrais dépôts git avec la config par défaut
(4e test ajouté à un fichier existant = signalé et tracé dans le rapport, assertion
affaiblie/supprimée/réordonnée = bloqué, `return` inséré dans un test = risque résiduel
documenté et signalé, marqueur `pytest.skip` ajouté = bloqué, ajout sans `\n` final =
signalé, `block` explicite et valeur inconnue = bloqués, correction IA = toujours
bloquée) ; défaut `Config` vérifié hors environnement (`additions`, normalisation
strip/lower) ; `--check-config` (détail « additions (défaut) ») et posture production
(avertissement simple non critique, `allow` toujours refusé, protection « publication
contrôlée » active en additions/inactive en allow).

### Filet de publication élargi
`test_lot61_filet_publication.py` : classification pure (`tests.py`/`test.py`, snapshots, `testing/`,
`IT*.java`/`*ITCase.java`, `cypress/support|plugins`, nouvelles configs de test, Cargo/deno, `vite.config.*`
au contenu avec bloc Vitest, `package.json` sous tests/ avec détail préservé, et contre-exemples —
`latest.py`, `item.java`, `snapshot.json`, `vite.config` sans nom reconnu) ; marqueurs de désactivation
supplémentaires, chacun avec écart de compte (unittest skip/skipUnless, Go `t.Skip`/`t.Skipf`, mocha
`this.skip`, `.todo`/`.fixme`, TestNG `enabled=false`, RSpec `skip`, `QUnit.skip`) et absence de faux
positif (`skipping`, tests ajoutés sans désactivation, pas d'écart) ; échec fermé sur vrais dépôts git
(`git diff --raw` en échec → `None`, sortie incomprise → `None`, publication REFUSée avec raison
« non classable », diff lisible toujours passant) ; scénarios e2e (snapshot modifié = bloqué,
`@unittest.skip` ajouté purement = bloqué en défaut additions, `app/tests.py` modifié = bloqué,
`phpunit.xml` modifié = bloqué, `Cargo.toml` = signalé, `vite.config.ts` avec Vitest = bloqué / build
seul = publié, helper Cypress propre = signalé) ; règle « Tests » d'`agent_rules.md` cohérente avec le
défaut (plus de « mets à jour les tests », familles listées, instantanés cités).

# OpenCode V2 — migration lots 1 à 3 (pilote durci)

**État : préparation technique, non autorisée en production.** Les cibles historiques V1 et leur lockfile (`docker/npm-tools/`) restent inchangés. OpenCode V1 1.18.34 + ECC 2.2.3 demeure le runtime de production. Le pilote reste sur **2.3.0**, version prévue par le dépôt, afin de limiter le changement de périmètre. Ce n'est pas une affirmation qu'il s'agit de la dernière version.

## Lot 1 — sauvegarde et inventaire

Source : archive du commit `0c3bfbdbd32d68090d9eb7df20251780ec4ceb50`. Créer une branche dédiée et conserver un tag de la référence avant application du patch. Sauvegarder séparément la configuration et l'état opérationnel de votre installation (hors Git, sans copier les secrets dans les artefacts). Ce patch ne touche ni les bases de données, ni les comptes, ni l'état de production, ni le Dockerfile V1.

Inventaire des dépendances ECC à préserver au lot 4 :

| Fonction | Emplacement / contrat |
| --- | --- |
| Plan, relecture de conception, lecture seule | `ecc.py`, `design_review.py`, surcharges V1 dans `opencode_runner.py` |
| TDD | `ECC_TDD_COMMAND`, `pipeline.py` |
| Revue de code et sécurité | `ecc.py`, `review_fix.py`, verdicts consommés par `pipeline.py` |
| Build-fix et modèle de secours | `autocorrect.py`, `ecc.build_fix_command`, `ecc.ecc_model_for` |
| Hooks et commit | `ECC_HOOK_PROFILE`, messages Conventional Commits, contrôles Python de publication |

Le portage des hooks, commandes, surcharges par agent, évènements CLI et schémas d'usage n'est **pas** inclus dans les lots 1–3. Ne pas brancher le pilote dans le pipeline existant avant ce travail.

## Lot 2 — runtime séparé

L'image distincte installe `@opencode/cli` avec `npm ci` sur un manifest dédié. Le lockfile n'a pas pu être généré dans l'environnement de préparation (DNS du registre inaccessible). **Le build refuse de partir sans ce lockfile.** Il doit être généré et relu sur une machine de confiance avec accès réseau, puis commité dans la branche V2. Le validateur vérifie la structure et la présence de SHA-512 ; `npm ci` vérifie les octets téléchargés. Ne jamais créer de fausses empreintes. Cette vérification n'est pas un audit de la chaîne d'approvisionnement ; relire les paquets et scripts, réaliser `npm audit`, contrôler les plateformes et enregistrer le digest de l'image de base utilisée.

```sh
make opencode-v2-test
make opencode-v2-lock       # réseau npm nécessaire, génération uniquement
make opencode-v2-lock-check
# Examiner et versionner docker/npm-tools-v2/package-lock.json
make opencode-v2-build      # image V1 locale requise, build réseau npm
make opencode-v2-smoke      # sans réseau, secrets ou appel IA
```

L'ENTRYPOINT de l'image V2 n'exécute plus `main.py` par défaut : uniquement le préflight. Le marqueur root-owned `PILOT_ONLY` et les gardes du lanceur, du serveur et de main bloquent l'usage normal même si la variable runtime est remise à `v1` dans cette image. Ne pas contourner l'entrypoint avec Docker. Pour le pilote, ne monter ni volumes de production ni socket Docker, ne fournir aucun token et ne jamais employer `--privileged`. Les protections sont des garde-fous opérationnels, pas une frontière contre un administrateur Docker.

## Lot 3 — permissions et sondes

La génération et la vérification utilisent le même catalogue des refus obligatoires : commandes shell, écritures Git, dossiers externes, lecture/édition des fichiers de secrets, motifs additionnels configurés. Le contrôle refuse les règles manquantes, les formats invalides et les autorisations potentiellement contradictoires placées après un refus. Le second dépôt de sonde utilise le format **natif V2** et tente de réautoriser shell, lecture, édition, dossiers externes et policies. Le HOME et les dossiers XDG sont temporaires, l'environnement du processus de sonde est filtré et le binaire doit déclarer la version exacte attendue.

Les tests Python simulent la résolution de configuration : ils ne prouvent pas l'application réelle des refus par les outils. `debug config` vérifie seulement la configuration résolue ; il faut ensuite exercer les outils eux-mêmes sur des canaris synthétiques (aucun secret réel), notamment les refus de lecture, d'écriture, d'accès hors worktree, de Git, de scripts et de contournements shell. Les motifs de permissions ne sont pas un sandbox système : l'isolation Docker, l'absence de secrets, le contrôle réseau et les protections Python restent nécessaires. Les intégrations hostiles, les plugins, l'ECC natif, les sous-agents, les budgets et OmniRoute restent à valider dans les lots ultérieurs. Ne pas lancer de tâches réelles sur le pilote.

## Retour V1

Ne pas remplacer l'image ni le tag V1. Revenir à la branche historique, conserver ses configurations, volumes et lockfiles. Les commandes V1 (`make build`, `make test`, `make run-agent`) ne changent pas. Aucun changement de base de données ou migration d'état n'est requis par ce patch.

Références : https://opencode.ai/docs/migrate-v1/ ; https://opencode.ai/docs/permissions/ ; https://opencode.ai/docs/policies/ ; https://opencode.ai/docs/cli/commands/ ; https://opencode.ai/docs/build/plugins/migrate-v1/.

## Lot 4 — remplacement fonctionnel ECC (adaptateur préparatoire)

Le plugin V1 n'est pas porté bit à bit. `opencode_pipeline/ecc_v2.py` fournit les contrats natifs des neuf phases, avec deux **profils primaires temporaires** (`pipeline-review` et `pipeline-develop`), sans sous-agent ni délégation. Le lot 5 introduira la délégation native. Les fonctions `prepare_request` et `parse_response` construisent la configuration, les arguments CLI et interprètent le texte final; elles ne lancent aucun processus IA. L'ancien `run_task` reste volontairement bloqué en V2, et tous les chemins V1 sont préservés.

| Fonction historique | Remplacement | Validation restante |
|---|---|---|
| `/plan`, conception et révision | Profil lecture seule, marqueurs `PLAN_DEBUT/PLAN_FIN`, parseurs historiques | Exécution réelle non interactive |
| `/tdd` | Profil développement, consignes RED/GREEN/refactor | Preuves RED et GREEN issues des tests réels indépendants |
| `/code-review`, `/security` | Profil lecture seule, diff fourni par Python, verdict existant | Extraction du diff complet expurgé et événements finaux V2, revues réelles |
| `/build-fix`, correction de revue | Profil développement, diagnostic et tests indépendants | Branchement de la boucle de correction et budgets |
| Conventional Commits | Profil lecture seule, parseur existant, limite 72 caractères | Branchement au garde-fou de commit |
| Hooks ECC (profil, mémoire, callbacks) | Aucun hook V1 chargé par le profil pilote; protections Python existantes conservées | Inventaire/comparaison des effets réels des hooks, décision de portage explicite avant production |
| AgentShield et Publish Gate | Conservés côté V1/Python, pas de substitution par un avis IA | Validation de la chaîne V2 complète |

La requête V2 passe le prompt comme argument positionnel après `--`, sans `--command` : les commandes V2 peuvent être surchargées par le dépôt et leurs blocs shell s'exécutent hors du flux de permissions des outils. Le diff doit être complet, expurgé et fourni par le futur appelant de confiance, et n'est jamais tronqué silencieusement. Un diff non vide n'est pas en lui-même une preuve de complétude ou d'expurgation. Le cadrage JSON n'est pas une barrière contre l'injection de prompt.

Le profil lecture seule interdit shell et édition, même dans les politiques globales; les deux profils refusent la délégation, Code Mode, les intégrations MCP, les plugins et les skills. Les politiques de base du lot 3 restent exigées. L'image pilote lance maintenant aussi des sondes `debug config` pour les deux profils, chacun avec et sans une surcharge hostile synthétique. Ce contrôle est conservateur : une résolution différente des règles attendues est refusée, y compris si elle devait être sémantiquement équivalente. Il ne démontre pas l'enforcement réel des outils. Le profil développeur autorise le shell sous les limites du lot 3 : il ne constitue pas un sandbox.

Exécuter `make opencode-v2-test`, puis les étapes lock/build/smoke du lot 2. Aucun lancement de tâche de production n'est permis par ce patch; le futur raccordement V2 devra conserver les snapshots, restauration, log borné, deadlines, budgets, contrôle des verdicts et Publish Gate. Les événements CLI V2 et le comptage effectif des appels internes restent à valider. La parité ECC complète n'est pas certifiée.

Références : https://opencode.ai/docs/commands/ ; https://opencode.ai/docs/agents/ ; https://opencode.ai/docs/permissions/ ; https://opencode.ai/docs/policies/ ; https://opencode.ai/docs/cli/commands/ .

## Lots 5–6 — délégation native et admission des requêtes (pilote)

**Non déployable en production.** Le verrou `PILOT_ONLY` et le runner V1 restent intacts. `native_v2.prepare_native` conserve les neuf contrats ECC du lot 4 et génère un agent principal `pipeline-orchestrator` et deux véritables définitions `mode: subagent` (`pipeline-developer`, `pipeline-auditor`). Le parent ne dispose ni de shell ni d'édition et ne peut déléguer qu'au rôle correspondant à la phase. Les enfants ne peuvent pas déléguer à leur tour. La phase de revue ajoute les refus globaux shell/édition; ne jamais faire travailler le développeur et l'auditeur simultanément sur le même arbre mutable. La profondeur est fixée à un et les étapes par agent sont bornées, mais ces dernières ne sont **pas** un plafond global d'appels. Les sous-agents V2.3.0 s'exécutent en arrière-plan; `verified_child` exige des preuves normalisées de succès du parent ET de son unique enfant attendu. La sortie du parent ne vaut jamais verdict du relecteur. La collecte effective des événements V2 et la quiescence réelle des processus restent à raccorder. Aucun parallélisme de worktrees, lancement effectif, orchestration de correction ou publication n'est activé dans ce patch.

Le préflight ajoute quatre sondes de résolution de configuration (écriture et revue, dépôt propre et hostile). Les checks sont stricts sur les agents, les modèles, la profondeur, le fournisseur et la fin des policies. Des différences légitimes de normalisation de la CLI réelle peuvent donc déclencher un refus; ne pas assouplir ces contrôles sans preuve d'équivalence. Le développeur garde les restrictions shell du lot 3, qui ne constituent pas une isolation système.

### Gateway et comptage

Le fournisseur natif `pipeline-budget` pointe uniquement vers `http://pipeline-budget:8080/v1`. Ses trois alias sont `orchestrator`, `developer`, `auditor`; les IDs OmniRoute réels sont configurés explicitement côté service de confiance (`Routes`), et non inventés. Les policies refusent les autres fournisseurs. Les agents ne doivent avoir aucun accès réseau direct à OmniRoute, aux autres fournisseurs, aux secrets du service ou à sa base SQLite. Le service de confiance doit résider dans un conteneur distinct, avec son propre volume privé et sa clé OmniRoute. Aucune modification des fichiers Compose V1 ni ouverture de port n'est réalisée.

`v2_gateway.Gateway` est un callable WSGI expérimental authentifié par bearer token, limité à `POST /v1/chat/completions`, alias de la phase courante et champs JSON explicitement admis. Il transfère vers l'endpoint OmniRoute fixe `http://omniroute:20128/v1/chat/completions` (HTTP interne isolé), sans redirection ni proxy ambiant. Le chemin de streaming est préparé mais non testé avec un vrai serveur SSE. Le service HTTP, son déploiement séparé et son démarrage par phase sont à intégrer au runner pilote; ne pas lancer ce callable dans le conteneur agent. L'agent ne reçoit qu'un jeton du gateway (`PIPELINE_V2_GATEWAY_TOKEN`), jamais la clé OmniRoute. Un token distinct et une fermeture effective du service par phase seront nécessaires; le nom d'alias n'est pas une preuve cryptographique de l'identité de la session.

Exemple **hors ligne**, aucune requête envoyée :

```python
from pathlib import Path
from opencode_pipeline.v2_budget import Budget, Limits, Routes
from opencode_pipeline.v2_gateway import Gateway
# IDs fictifs: remplacer par des IDs effectivement disponibles sur OmniRoute.
routes = Routes(("example/orchestrator",), ("example/developer", "example/backup"), ("example/auditor",))
budget = Budget(Path("/private/trusted/ledger.sqlite"), "run-unique", Limits(calls=40, seconds=900, concurrent=2))
# Instancier Gateway(budget, routes, token=..., upstream_key=..., child_role="developer")
# uniquement côté service de confiance, avec un serveur WSGI adapté et secrets externes.
```

Chaque tentative HTTP vers OmniRoute est réservée dans une transaction SQLite AVANT transfert. Un run persistant ne peut pas voir ses limites modifiées au redémarrage; une tentative consommée n'est jamais remboursée; une tentative incertaine bloque un slot de concurrence jusqu'à confirmation externe. Les bascules explicites sur 402/404/429/503 consomment une nouvelle tentative; pas de bascule sur timeout, erreur d'authentification, réponse partielle ou texte du modèle. Les budgets sont agrégés par alias et modèle, pas en euros. Une annulation interdit de nouvelles admissions et le gateway vérifie annulation/deadline pendant la lecture; elle ne garantit pas l'interruption instantanée d'une socket bloquée ni d'un calcul déjà lancé chez le fournisseur. La limite de durée exige en plus un superviseur et des délais réseau absolus. Les retries/fallbacks **internes** à OmniRoute ou au fournisseur peuvent engendrer des appels supplémentaires invisibles au gateway: les désactiver ou instrumenter au niveau amont et vérifier sur traces réelles avant de revendiquer un budget fournisseur strict. Les tokens et coûts ne sont pas mesurés. Le gateway ne limite pas encore la consommation monétaire ni la taille maximale des sorties; le nombre de requêtes ne constitue pas un plafond de coût.

### Validation restante avant le lot 7

1. Générer/revoir le lockfile npm et réussir build/smoke avec OpenCode 2.3.0.
2. Raccorder le collecteur d'événements authentifiés (sessions, enfants, annulation, état terminal, sortie finale), le runner isolé et le service gateway; vérifier les refus d'outils et la fin réelle des enfants.
3. Isoler le réseau et les volumes, désactiver le fallback opaque d'OmniRoute et tester les admissions réelles, les flux SSE, les retries et les requêtes de maintenance; mesurer appels, tokens et coûts réels.
4. Raccorder snapshots/rollback, diff expurgé lié à l'arbre testé, tests indépendants, boucles de correction, reprises et Publish Gate. Les deux agents sont définis, pas certifiés opérationnels.

Références : https://opencode.ai/changelog/v2.3.0 ; https://opencode.ai/docs/agents/ ; https://opencode.ai/docs/tools/ ; https://opencode.ai/docs/providers/ ; https://opencode.ai/docs/policies/ . Documentation actuelle, compatibilité exacte avec 2.3.0 à tester.

## Lots 7–8 — validation pilote et recette opérationnelle

**Statut : pilote bloqué, pas de version stable.** `PILOT_ONLY`, `require_v1`, le runner historique et le Publish Gate de production restent inchangés. Aucun fichier de rapport, variable d'environnement ou résultat de test ne peut lever le verrou. Les sous-agents réels, le raccordement au runner et OmniRoute restent à valider. Il n'existe pas de commande de promotion V2 dans ce lot.

### Tests locaux et protections nouvelles

- `validation_v2.validate_candidate` : cycle préparatoire sur un candidat existant. Tests indépendants avant revue, revues de code et sécurité successives, deux corrections maximum, revalidation complète sur nouvel arbre. Une mutation pendant une phase de lecture ou un test, une session non terminée, un verdict manquant, une tentative incertaine, un budget expiré ou l'absence d'appels réussis parent/enfant invalident le candidat. Le run est scellé par annulation à la sortie. Les callbacks **doivent** appartenir à un superviseur isolé de confiance : ils ne sont pas des preuves en soi. Le collecteur d'événements réel, l'isolation des snapshots et le Publish Gate V1 ne sont pas raccordés. Le snapshot doit couvrir tous les octets (y compris nouveaux fichiers et exclusions vérifiées); le test Git synthétique ne couvre qu'un fichier. Aucun push/commit de production.
- Gateway : plafond de 8 Mo par réponse, JSON valide avec choix, flux SSE OpenAI-compatible avec `[DONE]` et au moins un choix. EOF prématurée, événement erreur, dépassement ou annulation marquent l'appel incertain et interdisent une bascule automatique. Ce contrôle conservateur peut refuser un fournisseur n'émettant pas ce marqueur. Pas de validation sémantique des tokens, ni de plafond monétaire. Les limites de lecture de `requests` ne sont pas une échéance absolue de socket; conserver un superviseur externe.
- Tests HTTP via loopback réel, `requests` et WSGI; serveur amont synthétique, pas OmniRoute. Git et processus Python de test réels; agents et preuves de session simulés. Pas de crédits IA.

```sh
make opencode-v2-test
pytest -q                      # comparer à la référence V1 dans le même environnement
```

### Recette de l'image, sans réseau

Sur un hôte de recette dédié (Docker, npm, dépôt propre, aucun secret de production), générer et revoir le lockfile. Vérifier la chaîne d'approvisionnement et sauvegarder les données V1 séparément. Commiter **uniquement** le lockfile et les changements de migration relus, jamais les secrets. Les labels de build lient la révision déclarée et le SHA-256 du lockfile; ce ne sont pas des attestations de provenance. Construire depuis un checkout propre contrôlé, sans fichiers ignorés qui remplacent du code, avec une base V1 locale connue. Conserver le digest et le tag V1 indépendamment.

```sh
make opencode-v2-lock
make opencode-v2-lock-check
# Relire et commiter le lockfile puis vérifier git status.
make opencode-v2-build
make opencode-v2-recipe V2_REPORT=/tmp/opencode-v2-recipe-unique.json
```

La recette vérifie l'identité distincte des images, les labels, la propreté du checkout, l'entrypoint pilote et le lock. Elle lance **uniquement** la sonde de configuration sur l'ID exact de l'image, sans réseau, sans montage, sans secret et avec ressources limitées. Timeout hôte 600 s et tentative de nettoyage forcé, suivi d'une vérification du nom du conteneur. Le rapport neuf (hors dépôt) contient les identités, l'empreinte du log, le code de sortie et `production_ready: false`, même en cas de réussite. Ne pas le considérer comme preuve d'exécution IA. Si le daemon devient inaccessible, vérifier manuellement l'absence de conteneur orphelin avant toute suite. Ne pas exécuter une image non vérifiée, y compris avec cette recette.

### Matrice de validation réelle (non effectuée)

| Contrôle bloquant | Méthode de recette et preuve attendue |
|---|---|
| Runtime épinglé | `opencode --version`, lock réel, build et recette sans réseau réussis |
| Sessions natives | Collecteur authentifié des événements 2.3.0 (contrat exact vérifié via CLI/API), identifiants parent/enfants, transitions terminales, aucune activité résiduelle après annulation; vérifier qu'un parent terminé seul ne suffit pas |
| Sécurité | Conteneur jetable sans secrets, canaris de lecture/écriture/shell/Git, accès hors worktree, tentative de surcharge par dépôt et egress; preuve indépendante de fichiers inchangés et absence de trafic non autorisé |
| Routage et budget | Gateway isolé, token différent par phase, ledger hors accès agent; tester SSE réel, erreur 429, retry de transport, annulation, fournisseur et OmniRoute sans retries cachés; comparer traces du fournisseur, tokens, coût réel et ledger |
| Intégration runner | Raccorder exécution V2, snapshots complets et rollback, arrêt des enfants, tests indépendants, Publish Gate et reprise sur incident; refuser toute dérive entre tests, revue et commit |
| ECC | Comparer plan/TDD/review/security/build-fix/hooks; démontrer les preuves RED/GREEN et identifier les fonctions V1 non remplacées |
| Benchmarks V1/V2 | Même commit initial, mêmes tâches, mêmes modèles et limites quand possible, mêmes tests de référence hors agent; au moins trois répétitions par tâche; séparer démarrage froid/chaud, mesurer taux de réussite, durée, appels fournisseur, tokens, coût, régressions et corrections; conserver logs expurgés, SHA des arbres et rapports de tests. Ne pas substituer des métriques simulées. |
| Production | Tous les contrôles précédents réussis, aucune régression critique, budget monétaire et plafonds effectifs vérifiés, validation humaine explicite; nouveau patch de promotion distinct requis. |

Documentation d'interface à confirmer contre le binaire exact : https://opencode.ai/docs/cli/commands/ ; https://opencode.ai/docs/api ; https://opencode.ai/changelog/v2.3.0 . La CLI documente `--format json`, mais cela ne suffit pas à établir que toutes les sessions enfants figurent dans le flux. Ne pas écrire un collecteur en supposant des propriétés d'événement non observées.

### Retour arrière et exploitation

- V1 continue seule en production. V2 ne doit jamais monter les répertoires d'état, credentials, socket Docker ou clones actifs de V1. Garder son tag/digest, fichiers compose, état et sauvegardes séparés. Tester la restauration V1 dans un environnement isolé, avant toute future promotion.
- En cas d'incident de recette : arrêter les conteneurs V2 de recette, vérifier absence d'enfants/flux amont, conserver les ledgers et traces expurgées, révoquer uniquement les tokens de recette; ne pas supprimer l'état V1 ni faire de `docker system prune`.
- Pour annuler le patch local, sans modifications concurrentes : `git apply -R --check /chemin/vers/opencode-v2-lots-7-8.patch` puis `git apply -R ...`, ou revenir sur un commit de référence par une nouvelle branche. Ne pas réécrire une branche partagée. Après une future promotion, prévoir un test de restauration réel et une procédure de reprise des tâches incomplètes; pas de rejeu automatique d'une requête incertaine.


## Outils de recette hors ligne

L'index [benchmarks/README.md](benchmarks/README.md) distingue les répétitions
synthétiques, les inventaires statiques et les étapes V2-L qui restent à
implémenter. Ces outils n'exécutent pas de modèle et ne constituent aucune
preuve de parité, de sécurité du runtime ou de qualification. Le chemin V2
reste non raccordé à `pipeline.py`. Les sources PA 0.6.4 et n8n V14 du pack
sont des entrées de revue, pas un contrat vérifié. La V1 reste seule en
production ; aucun rapport de recette n'autorise sa promotion vers V2.

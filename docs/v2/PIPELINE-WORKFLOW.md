# Workflow complet V2 — phases, agents et configuration

Référence du moteur qui traite une issue GitLab. Chaque règle décrite ici vient du
code (`scripts/v2_actions.py`, `opencode_pipeline/v2_*.py`).

**Il n'y a qu'un seul moteur opérationnel : OpenCode V2.** Des modules d'extension
candidats existent sous `scripts/v2_ext_*.py` ; le seul branché sur ce parcours est
un contrôle facultatif du modèle actif (voir [§5](#5-modèles-ia)). V1 reste un
parcours distinct et conservé (`RUNTIME=v1`).

Sommaire : [1. Vue d'ensemble](#1-vue-densemble) · [2. Lancer](#2-lancer-et-préparer-une-issue) ·
[3. Phases](#3-phases) · [4. ECC](#4-commandes-et-agents-ecc) · [5. Modèles](#5-modèles-ia) ·
[6. Tests](#6-profils-de-tests) · [7. Publication](#7-branche-commit-bundle-et-merge-request) ·
[8. Résilience](#8-correction-reprise-résilience-et-confinement) · [9. Budgets](#9-budgets-délais-et-limites) ·
[10. V1 et V2](#10-réglages-v1-et-v2) · [11. Profils](#11-profils-de-configuration) ·
[12. Hôtes](#12-backends-hôtes-et-cgroup) · [13. Cas réel](#13-cas-réel--issue-159) ·
[14. Erreurs](#14-erreurs-fréquentes)

## 1. Vue d'ensemble

```mermaid
flowchart TD
  S([make run-agent ISSUE=n]) --> A[Admission de l'issue et clone épinglé]
  A -->|DRY_RUN=true| D([PASS dry-run, aucune IA])
  A -->|LIVE| P[Préparation Docker]
  P -->|cgroup v1| K[Sonde noyau]
  P -->|cgroup v2| C
  K --> C[Issue en cours si PUBLISH=true]
  C --> I[ISSUE_ADMISSION puis ADMISSION]
  I --> DP{Plan ou revue de conception ?}
  DP -->|plan| PL[DESIGN_PLAN]
  DP -->|conception| DR[DESIGN_PLAN puis DESIGN_REVIEW]
  DP -->|aucun| T
  DR -->|finding bloquant, cycle restant| DR
  DR -->|non résolu| X([BLOCKED])
  PL --> T{TDD ?}
  DR --> T
  T -->|non| DEV[DEVELOPMENT]
  T -->|oui| W[TDD_WRITE_TESTS puis TDD_BASELINE]
  W -->|red-green| R[TDD_RED]
  W -->|characterization| CH[CHARACTERIZATION_TESTS]
  R -->|RED non observé| X
  R --> DEV
  CH -->|échec| X
  CH --> TS
  DEV --> TS[TESTS / RETEST]
  TS -->|code 1, correction restante| CO[CORRECTION]
  CO --> TS
  TS -->|échec| X
  TS -->|vert| G[TDD_GREEN puis TDD_REFACTOR, red-green]
  G -->|code modifié| TS
  G --> REV[ECC_REVIEW + ECC_SECURITY]
  REV --> SH[AGENTSHIELD]
  SH -->|échec| X
  SH --> AC[ACCEPTANCE]
  REV -.->|bloquant non corrigeable| X
  AC -->|correction restante| RC[REVIEW_CORRECTION]
  RC --> TS
  AC -->|non satisfait| X
  AC --> SC[SEMANTIC_SCOPE]
  SC -->|FAIL ou non vérifiable| X
  SC --> EX[ECC_COMMAND facultatives]
  EX --> M[ECC_COMMIT_MESSAGE facultatif]
  M -->|message invalide| X
  M --> CM[COMMIT puis BUNDLE]
  CM -->|PUBLISH=true| PB[DRAFT_PUBLICATION]
  CM -->|PUBLISH=false| L([LOCAL_PASS])
  PB -->|vérifiée| OK([DRAFT_PASS])
  PB -->|écart GitLab| F([FAIL])
```

Les phases désactivées sont simplement sautées. États terminaux : `LOCAL_PASS`,
`DRAFT_PASS`, `FAIL`, `INTERRUPTED`. Un résultat `BLOCKED` indique un motif fixe
dans le rapport. Aucune phase bloquante n'est transformée en succès.

| Catégorie | Phases |
| --- | --- |
| Obligatoires (LIVE) | admission, préparation, `ISSUE_ADMISSION`, `ADMISSION`, `TESTS`, `COMMIT`, `BUNDLE` |
| Activées par défaut | plan, TDD, revues, AgentShield, acceptation, périmètre |
| Facultatives | revue de conception, commandes ECC supplémentaires, message de commit ECC, publication |
| Conditionnelles | sonde cgroup v1, refactorisation, acceptation (critères présents) |
| Correction | `CORRECTION`, `REVIEW_CORRECTION`, révision du plan |
| Reprise | `RETEST`, `ACCEPTANCE_RESUME` (points de contrôle CI), republication sans IA |

## 2. Lancer et préparer une issue

```sh
make run-agent ISSUE=123                               # dry-run
make run-agent ISSUE=123 DRY_RUN=false PUBLISH=true    # MR brouillon
```

`DRY_RUN=true` (défaut) avec `PUBLISH=true` est refusé. `PUBLISH=false` en LIVE
s'arrête après le bundle local. `V2_PREFLIGHT_LIVE_CONFIG=true` fait vérifier en
dry-run les budgets, les modèles et la présence des identifiants, sans appel IA.

L'issue doit :

- être ouverte, d'un auteur listé dans `ALLOWED_AUTHORS`, avec la provenance des
  labels vérifiée (`ISSUE_PROVENANCE_CHECK`, défaut `true`) ;
- porter exactement un label de statut (`status::todo` ; `status::error` et
  `status::in_progress` sont admis quand le numéro est donné explicitement) ;
- porter un seul `repo::<nom>` déclaré dans `REPOS` (`nom:type[:branche]`) ;
- décrire la demande, de préférence sous `## Prompt` (sinon tout le corps) ;
- lister ses critères sous `## Critères d'acceptation` pour activer l'acceptation.

Périmètre des fichiers : les entrées CI `ALLOW_INPUT` / `NEW_INPUT`, sinon
`V2_ALLOWED_PATHS` / `V2_NEW_PATHS` (JSON par dépôt), sinon dérivé de l'arbre
épinglé. Les tests existants, fichiers de build et manifestes sont protégés. En
transport natif, l'agent peut créer d'autres fichiers ordinaires : le contrôle
sémantique de périmètre les évalue. La ligne `V2_SCOPE_POLICY: ADDITIVE_ONLY`
dans la description interdit de modifier les lignes existantes.

## 3. Phases

Notations : « modèle » renvoie aux variables du [§5](#5-modèles-ia). Une
« session de revue » est limitée par `V2_REVIEW_CALLS` (20) et `V2_REVIEW_SECONDS`
(180 s). L'agent ne dispose que de `read`, `edit`, `write`, `glob`, `grep`.

### 3.1 Admission de l'issue et clone (contrôleur, sans IA)

- **Objectif / entrées :** issue GitLab, configuration, commit de la branche cible.
- **Sorties :** dépôt nu épinglé, profil de tests, périmètre ; arrêt ici en dry-run.
- **Paramètres :** `GITLAB_*`, `REPOS`, `ALLOWED_AUTHORS`, `GIT_DEFAULT_BRANCH` (`main`), `V2_TEST_PROFILES`.
- **Délais / tentatives :** clone `v2_actions.clone_timeout` 180 s ; API 25 s ; GET rejoués (3 essais).
- **Échec :** arrêt avant tout appel IA et toute écriture GitLab.

### 3.2 Préparation Docker (contrôleur, sans IA)

Étapes journalisées : `restore-pinned-images`, `extract-pinned-scanner-and-ecc`,
`native-opencode-client` (ou `build-gateway`), `build-node-test-toolchain` et
`prepare-locked-node-dependencies` (profils Node), `build-proxy`,
`runtime-resources-prepared`.

- **Entrées :** images épinglées de `config/v2-direct/registry-r1221.json`, lockfile cible.
- **Sorties :** images locales, proxy de sortie limité aux hôtes admis, catalogue ECC vérifié.
- **Paramètres :** `V2_AUTO_PREPARE` (`true` en local), `V2_REQUIRE_QUALIFIED_IMAGES` (`false`), `V2_NPM_METADATA_QUARANTINE` et `V2_PUBLIC_FINGERPRINT_REVIEW` (`true`), `V2_PROVIDER_BASE_URL`.
- **Délais :** tirage 1800 s, construction 1800 s, Compose 90 s (`v2_actions_prepare.*`, `v2_actions.*`).
- **Échec :** image, empreinte ou hôte fournisseur non admis : arrêt.

En cgroup v1, une sonde hors ligne lit ensuite les limites mémoire, swap, PID et
CPU dans le noyau. Si elles ne sont pas appliquées : `cgroup-v1-enforcement-unproven`.
Avec `PUBLISH=true`, l'issue passe alors à `status::in_progress`.

### 3.3 `STARTING`, `ISSUE_ADMISSION` et `ADMISSION`

`STARTING` est la première phase journalisée du parcours LIVE ; aucun agent.
Puis : relecture de l'issue (inchangée depuis la sélection), de la branche cible, des
images et de la clé, puis création du checkout candidat et de l'archive de
référence. Aucun agent. Une tâche de plus de `v2_real_flow.max_task_bytes`
(32 000 octets) est refusée.

### 3.4 `DESIGN_PLAN` (plan simple)

- **Activation :** revue de conception inactive et `ECC_USE_PLAN_SKILL` différent de `false`.
- **Agent / modèle :** `planner` (`/plan`) ; `ECC_MODEL_PLAN`.
- **Sortie :** plan consultatif terminé par `PLAN_READY` ou `DECISION_REQUIRED`.
- **Tentatives :** une relance si seul le format manque.
- **Échec :** `design-decision-required`, `design-plan-invalid` ou `design-plan-unavailable`.

### 3.5 Revue de conception

- **Activation :** `DESIGN_REVIEW_ENABLED=true` (défaut `false`) **et** soit `DESIGN_REVIEW_REQUIRED=true`, soit le label `DESIGN_REVIEW_LABEL` (`design::required`).
- **Phases journalisées :** `DESIGN_PLAN`, puis `DESIGN_REVIEW` à chaque cycle, puis une phase par relecteur : `DESIGN_REVIEW_DESIGN`, `DESIGN_REVIEW_REQUIREMENTS` et `DESIGN_REVIEW_SECURITY` en `strict` ; `DESIGN_REVIEW_FUNCTIONAL` et `DESIGN_REVIEW_SECURITY` en `fast`.
- **Plan :** la commande `/plan` est toujours exécutée ici, quelle que soit la valeur de `ECC_USE_PLAN_SKILL`.
- **Modes (`DESIGN_REVIEW_MODE`) :**

| Mode | Relecteurs | Révisions du plan |
| --- | --- | --- |
| `strict` (défaut) | `design`, `requirements`, `security` | `DESIGN_REVIEW_MAX_CYCLES` (1) |
| `fast` | `functional`, `security` | au plus 1 |

`fast` exige TDD, revue de code, sécurité, AgentShield, `ECC_REVIEWS_FAIL_CLOSED`,
acceptation, et `ECC_TDD_REFACTOR` en red-green ; les modèles `design` et
`requirements` doivent être identiques. Sinon le LIVE est refusé.

- **Agents / modèles :** `planner` (`DESIGN_REVIEW_MODEL`) ; `code-reviewer` ou `security-reviewer` (`DESIGN_REVIEW_MODEL_DESIGN`, `_REQUIREMENTS`, `_SECURITY`).
- **Entrées / sorties :** tâche et critères ; plan (≤ `design_review.max_plan_chars`, 8000) et verdict JSON `VERDICT_CONCEPTION`, registre cumulatif des constats.
- **Tentatives :** `DESIGN_REVIEW_FORMAT_RETRY` (`true`) permet **une** relecture par exécution si la réponse est un `VERDICT: PASS` sans JSON.
- **Échec :** `design-review-invalid` / `-unavailable`, `design-findings-unresolved`, `design-evidence-budget` (prompt > 96 000 octets).

### 3.6 Cycle TDD

- **Activation :** `ECC_ENABLED` et `ECC_USE_TDD_WORKFLOW` (défaut `true`), transport natif. `ECC_TDD_REQUIRED` vaut `true` par défaut quand `V2_AUTO_PREPARE=true`.
- **Modes (`ECC_TDD_MODE`) :** `red-green` (défaut) ou `characterization`.
- **Agent ECC :** commandes `/tdd` (`tdd-guide`) et `/refactor-clean` (`refactor-cleaner`), exécutées sous le profil restreint `pipeline-edit`.
- **Modèle :** `ECC_MODEL_TDD`. **Budget :** celui d'une session de revue.

| Phase | Rôle | Sortie attendue |
| --- | --- | --- |
| `TDD_WRITE_TESTS` | n'ajoute que de nouveaux tests | candidat « tests seuls » |
| `TDD_BASELINE` | suite d'origine, sans IA | code 0 |
| `TDD_RED` | suite avec les nouveaux tests | code 1 imputable à un nouveau test |
| `CHARACTERIZATION_TESTS` | tests d'un comportement existant | code 0 ; aucun code de production |
| `TDD_GREEN` | constat après `TESTS` verts | tests figés inchangés |
| `TDD_REFACTOR` | `ECC_TDD_REFACTOR` (`true`) | retest si le code change |

Une erreur de syntaxe, une dépendance absente ou un timeout ne comptent pas comme
RED. Échec : `tdd-required-red-not-observed`, `characterization-not-green`,
`tdd-required-cycle-incomplete`. Avec `ECC_TDD_REQUIRED=true`, `red-green` exige
la refactorisation active.

### 3.7 `DEVELOPMENT`

- **Agent :** `pipeline-edit`. **Modèle :** `MODEL_DEV`.
- **Entrées :** tâche, plan, périmètre, tests figés. **Sortie :** archive candidate, vérifiée (chemins, modes, secrets) avant tout test.
- **Budget :** `V2_MAX_CALLS` (12) partagé entre le développement et les corrections de tests (parts égales, reste au développement) ; `V2_SECONDS` (180 s).
- **Échec :** `FAIL`, rien n'est publié. Absente en `characterization`.

### 3.8 `TESTS`, `RETEST` et `CORRECTION`

- **Sans IA.** Suite du [profil](#6-profils-de-tests) dans un conteneur isolé sans réseau ; `V2_TEST_TIMEOUT` (120 s, maximum 300). Si des tests sont ajoutés, la suite d'origine est d'abord exécutée seule.
- **Correction :** seulement si le code de sortie vaut 1, au plus `V2_MAX_CORRECTIONS` (1, inférieur à `V2_MAX_CALLS`). Modèle `MODEL_FIX`, ou `ECC_MODEL_BUILD_FIX` avec la commande `/build-fix` (`build-error-resolver`) si `ECC_BUILD_FIX_ENABLED=true` et profil `node`, `node-native` ou `angular`.
- **Échec :** pas de commit. Une erreur d'infrastructure (autre code) n'appelle pas l'IA.

### 3.9 `ECC_REVIEW` et `ECC_SECURITY`

- **Activation :** `ECC_CODE_REVIEW_ENABLED`, `ECC_SECURITY_REVIEW_ENABLED` (`true`).
- **Agents / modèles :** `code-reviewer` (`ECC_MODEL_REVIEW`), `security-reviewer` (`ECC_MODEL_SECURITY`).
- **Parallélisme :** `ECC_PARALLEL_AUDITS` (`true` en V2) si les deux revues sont actives.
- **Entrées / sorties :** candidat testé et diff ; `VERDICT: PASS|FAIL` et constats. Une relance si seul le format manque.
- **Politique :** un constat critique ou élevé bloque ; ceux marqués `[IN_SCOPE]` sont corrigeables. Un constat moyen ne bloque que s'il est marqué `[BLOCKING]`.
- **Échec :** `ecc-review-inconclusive` (verdict absent et `ECC_REVIEWS_FAIL_CLOSED=true`, défaut), `ecc-review-findings-unresolved`, `ecc-review-correction-unavailable`.

### 3.10 `AGENTSHIELD`

Scan sans modèle IA du candidat. `ECC_AGENTSHIELD_ENABLED` (défaut V2 `true`) ;
délai `V2_REVIEW_SECONDS`. Actif, tout résultat autre que `PASS` bloque :
`agentshield-findings-or-unavailable`.

### 3.11 `ACCEPTANCE`

- **Activation :** `ACCEPTANCE_ENABLED` (`true`) et critères présents (20 au maximum, 500 caractères chacun).
- **Agent / modèle :** `code-reviewer`, lecture seule ; `ACCEPTANCE_MODEL` (ne suit pas `ECC_MODEL`).
- **Fonctionnement :** les critères de processus reconnus (cycle TDD, tests, revues) sont jugés par le contrôleur sur preuves ; les autres par lots de 4. Verdicts `met`, `unmet`, `unverifiable`.
- **Blocage :** `unmet` toujours ; `unverifiable` seulement si `ACCEPTANCE_STRICT=true` (défaut du code `false`).
- **Corrections :** `ACCEPTANCE_FIX_MAX_ATTEMPTS` (1).
- **Échec :** `acceptance-verdict-incomplete`, `acceptance-findings-unresolved`, `acceptance-process-not-proven`, `acceptance-scope-decision-required`.

### 3.12 `REVIEW_CORRECTION`

Une génération regroupe les constats corrigeables des revues
(`ECC_REVIEW_FIX_MAX_ATTEMPTS`, 1) et de l'acceptation. Modèle `MODEL_FIX`.
La correction ne peut toucher que les lignes du candidat ou ajouter des tests
autonomes ; elle est ensuite retestée et revue à nouveau.

### 3.13 `SEMANTIC_SCOPE`

- **Activation :** liée à `ECC_ENABLED` (pas d'interrupteur séparé).
- **Agent / modèle :** `code-reviewer` ; `ECC_MODEL_REVIEW`.
- **Entrées :** contrat (titre, description, critères ≤ 32 000 octets) et segments avant/après (≤ 8 segments de 24 000 octets), puis synthèse s'il y en a plusieurs.
- **Sortie :** `SCOPE_RESULT` (`PASS`, `FAIL`, `UNVERIFIABLE`) avec citations exactes vérifiées ; une relance de format par exécution.
- **Échec :** `semantic-scope-out-of-scope`, `-inconclusive`, `-evidence-unavailable`.

### 3.14 `ECC_COMMAND` (facultatif)

`ECC_NATIVE_COMMANDS` (vide ; liste séparée par des virgules, ou `all`). Chaque
commande examine le candidat en lecture seule avec `ECC_MODEL_COMMAND`. Le
résultat est **consultatif** : il ne bloque pas et ne modifie rien. Les commandes
déjà exécutées par une phase ne sont pas répétées.

### 3.15 `ECC_COMMIT_MESSAGE`, `COMMIT`, `BUNDLE`

- **Message IA :** `ECC_COMMIT_MESSAGE_ENABLED` (`false`) ; agent `planner` avec un prompt du contrôleur ; `ECC_MODEL_COMMIT_MESSAGE`. Format Conventional Commits, 72 caractères au plus, scan de secrets. Invalide : `ecc-commit-message-invalid-or-unavailable`.
- **Sinon :** `chore: <titre de l'issue>` tronqué à 72 caractères.
- **`COMMIT` :** seuls les fichiers testés sont indexés, contenu revérifié.
- **`BUNDLE` :** `review.bundle` vérifié, sans push.

### 3.16 `DRAFT_PUBLICATION` puis `DRAFT_PASS`

Voir [§7](#7-branche-commit-bundle-et-merge-request). Après vérification, l'issue
passe à `status::to_test`, reçoit le lien de la MR et les rapports.

## 4. Commandes et agents ECC

Catalogue épinglé `ecc-universal@2.2.3` (empreintes dans
`scripts/ecc_v2_port/catalog-sha256.json`). Les commandes n'accordent aucun
outil supplémentaire. Une commande sans agent utilise `planner` pour le choix du
modèle.

| Commande | Agent |
| --- | --- |
| `build-fix` | `build-error-resolver` |
| `checkpoint` | — (`planner`) |
| `code-review` | `code-reviewer` |
| `e2e` | `e2e-runner` |
| `eval` | — (`planner`) |
| `evolve` | — (`planner`) |
| `go-build` | `go-build-resolver` |
| `go-review` | `go-reviewer` |
| `go-test` | `tdd-guide` |
| `instinct-export` | — (`planner`) |
| `instinct-import` | — (`planner`) |
| `instinct-status` | — (`planner`) |
| `learn` | — (`planner`) |
| `orchestrate` | `planner` |
| `plan` | `planner` |
| `projects` | — (`planner`) |
| `promote` | — (`planner`) |
| `refactor-clean` | `refactor-cleaner` |
| `security` | `security-reviewer` |
| `setup-pm` | — (`planner`) |
| `skill-create` | — (`planner`) |
| `tdd` | `tdd-guide` |
| `test-coverage` | `tdd-guide` |
| `update-codemaps` | `doc-updater` |
| `update-docs` | `doc-updater` |
| `verify` | — (`planner`) |

Agents disponibles pour `ECC_AGENT_MODELS` :

`architect`, `build-error-resolver`, `code-reviewer`, `cpp-build-resolver`, `cpp-reviewer`, `database-reviewer`, `doc-updater`, `docs-lookup`, `e2e-runner`, `go-build-resolver`, `go-reviewer`, `harness-optimizer`, `java-build-resolver`, `java-reviewer`, `kotlin-build-resolver`, `kotlin-reviewer`, `loop-operator`, `php-reviewer`, `planner`, `python-reviewer`, `refactor-cleaner`, `rust-build-resolver`, `rust-reviewer`, `security-reviewer`, `tdd-guide`.

`ECC_HOOK_PROFILE` : `minimal`, `standard` ou `strict` (défaut) ;
`ECC_DISABLED_HOOKS` désactive des hooks ECC par nom. Le garde natif du pipeline
reste actif dans tous les cas. `ECC_ENABLED=false` coupe plan, TDD, revues,
AgentShield, périmètre, commandes et message IA ; la conception et l'acceptation
ont leurs propres interrupteurs mais nécessitent le catalogue ECC.

## 5. Modèles IA

Format `fournisseur/modèle`. `MODEL_DEV` vaut `opencode/big-pickle` par défaut.

| Usage | Ordre de priorité (premier non vide) |
| --- | --- |
| Développement | `MODEL_DEV` |
| Correction de tests et de revue | `MODEL_FIX` → `MODEL_DEV` |
| Correction avec `/build-fix` | `ECC_MODEL_BUILD_FIX` → `ECC_MODEL` → `MODEL_FIX` → `MODEL_DEV` |
| TDD | `ECC_MODEL_TDD` → `ECC_MODEL` → `MODEL_DEV` |
| Plan simple | `ECC_MODEL_PLAN` → `ECC_MODEL` → `MODEL_DEV` |
| Revue de code et périmètre | `ECC_MODEL_REVIEW` → `ECC_MODEL` → `MODEL_DEV` |
| Sécurité | `ECC_MODEL_SECURITY` → `ECC_MODEL` → `MODEL_DEV` |
| Commandes facultatives | `ECC_MODEL_COMMAND` → `ECC_MODEL` → `MODEL_DEV` |
| Message de commit | `ECC_MODEL_COMMIT_MESSAGE` → `ECC_MODEL` → `MODEL_DEV` |
| Acceptation | `ACCEPTANCE_MODEL` → `MODEL_DEV` |
| Conception (plan) | `DESIGN_REVIEW_MODEL` → `MODEL_DEV` |
| Conception (relecteur) | `DESIGN_REVIEW_MODEL_<RÔLE>` → modèle de conception |

`ECC_AGENT_MODELS` (JSON `{"agent": "fournisseur/modèle"}`) est **prioritaire**
pour toute session exécutant une commande de cet agent. Le relecteur
`functional` du mode `fast` utilise `DESIGN_REVIEW_MODEL_DESIGN`.

Contraintes :

- Transport natif (nécessaire aux phases ECC) : fournisseurs `opencode` et `openrouter` avec leur URL officielle.
- Le garde natif refuse un modèle dont le prix publié n'est pas nul (`native-price-unverified`).
- Les passerelles externes sont refusées sur ce parcours (`external-gateway-not-qualified`).
- **Aucun repli automatique de modèle en V2** (`MODEL_FALLBACK_*` est V1).
- Clés : `OPENCODE_API_KEY`, `OPENROUTER_API_KEY`, ou `OPENCODE_AUTH_JSON` (entrée de type `api`).
- V2 : `V2_CENTRAL_CONFIG_JSON` non vide impose un modèle actif unique à tous les rôles. Il n'active aucun autre module V2.

## 6. Profils de tests

Le type déclaré dans `REPOS` choisit le profil ; `V2_TEST_PROFILES`
(`{"depot":"profil"}`) n'autorise que les variantes du même type. Les commandes
sont fixes et ne viennent jamais du dépôt ni de l'issue.

| Type | Profil | Commande | Toolchain préparée en LIVE |
| --- | --- | --- | --- |
| `node` | `node` (défaut) | `npm test` | oui, dépendances verrouillées |
| `node` | `node-native` | `node --test` | oui |
| `python` | `python-unittest` (défaut) | lanceur unittest | oui (image Python) |
| `python` | `python-pytest` | pytest | non : `pytest` doit être dans l'image |
| `angular` | `angular` | `npm test` Chrome headless | Node seulement, pas de navigateur |
| `docs` | `docs` | contrôle UTF-8 et conflits | oui |
| `spring` | `spring` | `mvn -o test` | non |
| `gradle` | `gradle` | `gradle --offline test` | non |
| `flutter` | `flutter` | `flutter analyze`, `flutter test` | non |
| `php` | `php` | artisan ou PHPUnit | non |
| `dotnet` | `dotnet` | `dotnet test --no-restore` | non |
| `go` | `go` | `go test ./...` | non |
| `rust` | `rust` | `cargo test --offline --locked` | non |
| `ruby` | `ruby` | rails test, rspec | non |

« Non » : le profil existe dans le code, mais la préparation automatique n'ajoute
pas son outillage ; le parcours s'arrête avec `v2-test-toolchain-unavailable-or-unqualified`.
Seul `node` a été observé en LIVE réel ([§13](#13-cas-réel--issue-159)).

## 7. Branche, commit, bundle et Merge Request

- **Branche :** `opencode-v2/issue-<n>-<16 premiers caractères du commit>`. Une reprise réutilise la branche existante.
- **Commit :** un seul commit par exécution ; identité `GIT_AUTHOR_NAME` + `GIT_AUTHOR_EMAIL` (les deux ou aucun), sinon identité du pilote.
- **Push :** un essai avec `--force-with-lease` sur l'état attendu ; jamais de push sur la branche cible.
- **MR :** `Draft: OpenCode V2 issue <n>`, `Closes <projet>#<n>`, sans squash ni suppression de branche. Relue et comparée au commit testé. La fusion reste humaine.
- **Arrêt de sûreté :** issue ou branche cible modifiée, écart à la relecture : pas de succès. Une intention de publication est écrite avant le push pour interdire un rejeu aveugle.

## 8. Correction, reprise, résilience et confinement

| Mécanisme | Règle |
| --- | --- |
| Corrections | tests (`V2_MAX_CORRECTIONS`), revues, acceptation, plan : toutes bornées et retestées |
| Relance avec la même issue | une MR ou branche existante est retrouvée ; publication reprise sans nouvel agent développeur |
| Retravail volontaire | `V2_REWORK_EXISTING=true` avec une issue explicite |
| Conflit avec la cible | `V2_RESOLUTION_COMMIT` sur `opencode-v2-resolution/issue-<n>` |
| Point de contrôle acceptation | CI seulement (`CHECKPOINT_INPUT`, `V2_CHECKPOINT_KEY`) |
| GitLab | seul GET est rejoué (429, 502, 503, 504, coupures) ; POST et PUT jamais |
| Téléchargements npm | `download_attempts` 3, intégrité revérifiée |
| Démarrage natif | `preflight_attempts` 3, délai 2 s ; serveur prêt en 60 s |
| Échec après réclamation | issue en `status::error`, ou remise en `todo` après HTTP 429 (`TASK_RATE_LIMIT_REQUEUE_MAX` 3, `TASK_RATE_LIMIT_BACKOFF_SEC` 600) |
| Exécution orpheline | `LOCK_STALE_MINUTES` (120), lors d'une publication sans numéro d'issue (lots CI) |

Confinement des agents et des tests : conteneur non-root, racine en lecture seule,
aucune capability, `no-new-privileges`, seccomp, réseau interne avec proxy à liste
d'hôtes, limites mémoire 1 Gio, 128 PID, 2 CPU (`v2_confinement.*`). Secrets
scannés avant application et publication. `.env`, clés et `.git` ne sont pas
accessibles aux agents.

## 9. Budgets, délais et limites

| Variable | Défaut | Bornes et effet |
| --- | --- | --- |
| `V2_MAX_CALLS` | 12 | ≥ 1, ≤ `v2_budget.max_calls` ; développement et corrections de tests |
| `V2_SECONDS` | 180 | ≥ 1, ≤ 86 400 ; par session de développement |
| `V2_MAX_CORRECTIONS` | 1 | 0 à `V2_MAX_CALLS - 1` |
| `V2_REVIEW_CALLS` | 20 | ≥ 1 ; par session de revue, plan ou TDD |
| `V2_REVIEW_SECONDS` | 180 | ≥ 1 ; idem |
| `V2_TEST_TIMEOUT` | 120 | 1 à 300 |

Le superviseur calcule une enveloppe globale à partir de ces valeurs, avec un
minimum de 900 s. `OPENCODE_LIMITS_JSON` surcharge les limites de l'opérateur :
objet JSON, mêmes types que les défauts, valeurs strictement positives, clé
inconnue ou dépassement de plafond refusés. Exemple :
`OPENCODE_LIMITS_JSON={"v2_confinement.cpus":1}`.

Clés du moteur V2 (générées depuis `opencode_pipeline/operational_limits.py`) :

<details><summary>Afficher les clés, défauts et plafonds</summary>

| Clé | Défaut | Plafond |
| --- | --- | --- |
| `acceptance.max_diff_chars` | 40000 | — |
| `acceptance.max_evidence_chars` | 400 | — |
| `acceptance.verify_tries` | 2 | — |
| `design_review.max_finding_chars` | 400 | — |
| `design_review.max_findings` | 15 | — |
| `design_review.max_plan_chars` | 8000 | — |
| `design_review.max_task_chars` | 6000 | — |
| `design_review.report_plan_chars` | 3000 | — |
| `design_review.tries` | 2 | — |
| `v2_actions.clone_timeout` | 180 | — |
| `v2_actions_prepare.pull_timeout` | 1800 | — |
| `v2_actions_prepare.copy_timeout` | 120 | — |
| `v2_actions_prepare.catalog_timeout` | 120 | — |
| `v2_actions_prepare.build_timeout` | 1800 | — |
| `v2_actions_prepare.save_timeout` | 900 | — |
| `v2_actions_prepare.smoke_timeout` | 30 | — |
| `v2_actions_node_deps.download_timeout` | 30 | 600 |
| `v2_actions_node_deps.download_attempts` | 3 | 10 |
| `v2_actions_node_deps.retry_delay` | 5 | 60 |
| `v2_native_provider.command_startup_mode` | 2 | 2 |
| `v2_native_provider.command_ready_seconds` | 60 | 120 |
| `v2_native_provider.preflight_attempts` | 3 | 5 |
| `v2_native_provider.preflight_retry_delay` | 2 | 30 |
| `v2_real_publish.retry_after_max_sec` | 60 | 300 |
| `v2_actions_node_deps.max_manifest_bytes` | 8388608 | — |
| `v2_actions.compose_timeout` | 90 | — |
| `v2_actions.pull_timeout` | 600 | — |
| `v2_actions.supervisor_min_seconds` | 900 | — |
| `v2_actions_node_deps.max_tarball` | 134217728 | — |
| `v2_actions_node_deps.max_total` | 536870912 | — |
| `v2_auto_scope.max_scope_bytes` | 16000 | — |
| `v2_budget.max_calls` | 10000 | 10000 |
| `v2_budget.max_fallback_models` | 5 | 5 |
| `v2_budget.max_seconds` | 86400 | 86400 |
| `v2_confinement.cpus` | 2 | 8 |
| `v2_confinement.fsize` | 67108864 | 134217728 |
| `v2_confinement.home_tmp_bytes` | 268435456 | 1073741824 |
| `v2_confinement.max_cpus` | 8 | 8 |
| `v2_confinement.max_fsize` | 134217728 | 134217728 |
| `v2_confinement.max_memory` | 8589934592 | 8589934592 |
| `v2_confinement.max_pids` | 512 | 512 |
| `v2_confinement.memory` | 1073741824 | 8589934592 |
| `v2_confinement.nofile` | 1024 | 8192 |
| `v2_confinement.pids` | 128 | 512 |
| `v2_confinement.tmp_bytes` | 134217728 | 1073741824 |
| `v2_contract.max_json` | 8388608 | — |
| `v2_ecc_local.max_native_seconds` | 7200 | — |
| `v2_external_gateway.daily_calls` | 3 | — |
| `v2_external_gateway.max_output` | 256 | — |
| `v2_external_gateway.max_response` | 2097152 | — |
| `v2_external_gateway.native_daily_calls` | 1000 | — |
| `v2_external_gateway.native_reservation` | 32768 | — |
| `v2_external_gateway.other_native_daily_calls` | 6 | — |
| `v2_external_gateway.reservation` | 2048 | — |
| `v2_external_gateway.timeout` | 45 | — |
| `v2_external_live.groq_local_rpm` | 8 | — |
| `v2_external_live.groq_local_tpm` | 7000 | — |
| `v2_external_live.groq_min_gap` | 8 | — |
| `v2_external_live.groq_native_output` | 4096 | — |
| `v2_external_live.groq_preflight_seconds` | 180 | — |
| `v2_external_live.groq_relay_seconds` | 180 | — |
| `v2_external_live.groq_stage_seconds` | 600 | — |
| `v2_external_live.groq_window` | 62 | — |
| `v2_external_live.max_input_bytes` | 65536 | — |
| `v2_external_live.native_output` | 1024 | — |
| `v2_gateway.max_body` | 2000000 | — |
| `v2_gateway.max_response` | 8000000 | — |
| `v2_output_guard.max_archive` | 83886080 | 83886080 |
| `v2_output_guard.max_entries` | 20000 | 20000 |
| `v2_output_guard.max_file` | 16777216 | 16777216 |
| `v2_output_guard.max_total` | 67108864 | 67108864 |
| `v2_r13_issue_controller.max_calls` | 25 | — |
| `v2_r13_issue_gateway.max_issue_paths` | 128 | — |
| `v2_r13_issue_gateway.max_path_enum_bytes` | 16384 | — |
| `v2_r13_private_transport.call_cap` | 50 | — |
| `v2_real_flow.max_task_bytes` | 32000 | — |
| `v2_real_git.max_diagnostics_bytes` | 6144 | — |
| `v2_real_publish.http_timeout` | 25 | — |
| `v2_real_publish.max_issue_bytes` | 24000 | — |
| `v2_response_protocol.max_response` | 131072 | — |
| `v2_run_state.volume_margin` | 67108864 | — |
| `v2_run_state.volume_max` | 268435456 | — |
| `v2_semantic_scope.max_contract_bytes` | 32000 | — |
| `v2_semantic_scope.max_scope_segments` | 8 | — |
| `v2_semantic_scope.max_segment_bytes` | 24000 | — |
| `v2_session_audit.max_pages` | 128 | — |
| `v2_session_audit.max_rows` | 4096 | — |
| `v2_staging.max_scan_file` | 8388608 | — |
| `v2_test_sandbox.max_log` | 262144 | — |
| `v2_test_sandbox.max_test_timeout` | 300 | — |
| `v2_worktree_guard.max_depth` | 64 | — |
| `v2_worktree_guard.max_entries` | 200000 | — |
| `v2_real_publish.http_attempts` | 3 | 10 |
| `v2_real_publish.retry_delay` | 5 | 60 |

</details>

Les clés `design_review.*` et `acceptance.*` s'appliquent aussi à V1.

## 10. Réglages V1 et V2

| Sujet | V1 | V2 |
| --- | --- | --- |
| Lancement | `RUNTIME=v1`, Compose | `make run-agent ISSUE=n` |
| AgentShield dans `.env.example` | `false` | le défaut du code est `true`, mais la ligne copiée s'applique |
| `ECC_PARALLEL_AUDITS` | `true` refusé | défaut `true` |
| Critères stricts | selon `.env` | défaut du code `false` |
| Repli de modèles | `MODEL_FALLBACK_*` | inexistant |
| Délais de revue | `*_TIMEOUT_SEC` | `V2_REVIEW_SECONDS` |
| `DESIGN_REVIEW_REVIEWERS`, `_USE_ECC_PLAN`, `_TIMEOUT_SEC` | utilisés | ignorés |
| `ECC_INVOKE_COMMANDS`, `ECC_*_BLOCKING` | utilisés | ignorés |
| Semgrep, Trivy, E2E | disponibles | non exécutés |
| `MODEL_BRANCHE` | utilisé | ignoré |

**Attention si vous partez de `.env.example` :** ses lignes actives changent les
défauts V2, notamment `DESIGN_REVIEW_ENABLED=true`, `DESIGN_REVIEW_REQUIRED=true`,
`ACCEPTANCE_STRICT=true` et `ECC_AGENTSHIELD_ENABLED=false`. Priorité des
sources : ligne `make` / environnement, puis fichier `.env`, puis défaut du code.

### Migration depuis les anciens noms (V3)

V3 a été consolidée dans V2. Un ancien réglage est appliqué avec un avertissement
ou refusé, jamais ignoré. Aucun fichier, journal ni preuve n'est réécrit.

| Ancien réglage | Nouveau | Emplacements lus |
| --- | --- | --- |
| `V3_V2_CENTRAL_CONFIG_JSON` | `V2_CENTRAL_CONFIG_JSON` | `.env`, shell, variables GitHub Actions |
| `V3_GITHUB_READ_TOKEN` | `V2_GITHUB_READ_TOKEN` | environnement du module d'admission publique |
| `V3_TELEGRAM_TOKEN` | `V2_TELEGRAM_TOKEN` | environnement du superviseur (retiré après lecture) |
| `V3_TEST_TYPESCRIPT` | `V2_TEST_TYPESCRIPT` | tests |
| `V3_ECC_STATE_CANDIDATE`, `V3_ECC_STATE_CONFIG` | `V2_ECC_STATE_CANDIDATE`, `V2_ECC_STATE_CONFIG` | plugin d'état candidat |
| clés `v3_<module>.<limite>` | `v2_ext_<module>.<limite>` | `OPENCODE_LIMITS_JSON` |

- `V2_LEGACY_CONFIG=accept` (défaut) ou `reject`. En CI : variable de dépôt du même nom.
- Ancien et nouveau nom identiques : admis. Différents : `legacy-setting-conflict`, quel que soit le mode. Une valeur vide compte comme absente.
- Les valeurs invalides restent refusées avec les mêmes motifs qu'avant.
- **Migrer :** copier la valeur sous le nouveau nom, vérifier avec `V2_LEGACY_CONFIG=reject`, puis retirer l'ancien.
- **Revenir en arrière :** remettre l'ancien nom et revenir à la version précédente ; les données sont inchangées.

**Variables GitHub Actions de qualification à migrer manuellement.**
Le workflow `qualification-v2-extensions.yml` utilise directement les nouveaux
noms pour ses délais et la rétention des artefacts ; ils ne passent pas par
`V2_LEGACY_CONFIG`. Un ancien nom seul n'est donc pas lu par ce workflow.

| Ancienne variable de dépôt | Nouvelle variable de dépôt | Défaut si absente ou vide |
| --- | --- | --- |
| `QUALIFICATION_V3_OFFLINE_REGRESSION_TIMEOUT_MINUTES` | `QUALIFICATION_V2_OFFLINE_REGRESSION_TIMEOUT_MINUTES` | 30 min |
| `QUALIFICATION_V3_NATIVE_ECC_TIMEOUT_MINUTES` | `QUALIFICATION_V2_NATIVE_ECC_TIMEOUT_MINUTES` | 240 min |
| `QUALIFICATION_V3_CONSOLIDATED_EVIDENCE_TIMEOUT_MINUTES` | `QUALIFICATION_V2_CONSOLIDATED_EVIDENCE_TIMEOUT_MINUTES` | 10 min |
| `QUALIFICATION_V3_ARTIFACT_RETENTION_DAYS` | `QUALIFICATION_V2_ARTIFACT_RETENTION_DAYS` | 7 jours |

Dans le dépôt GitHub : **Settings → Secrets and variables → Actions → Variables**.
Pour chaque ancien réglage existant, noter sa valeur, créer le nouveau nom avec
cette même valeur (si les deux existent et diffèrent, résoudre l'écart avant
de continuer). Vérifier les nouveaux noms et leurs valeurs dans les réglages,
puis vérifier les expressions `timeout-minutes` et `retention-days` du workflow
V2 et contrôler son exécution de qualification hors LIVE. Retirer les anciens
noms uniquement après validation et si aucun autre workflow ne les utilise.
Ne créer aucune variable si aucun réglage spécifique n'était défini : les
valeurs par défaut restent applicables. Il s’agit de variables non secrètes ;
ne pas déplacer les secrets vers cet onglet. Aucun alias de qualification
supplémentaire n'est nécessaire dans le code.

**Formats de données conservés.** Les identifiants `v3-…/1` des schémas JSON
(configuration centrale, journaux, sauvegardes, reçus, checkpoints), les domaines
de signature, les noms de preuves de campagne (`v3-ruff.txt`,
`v3-offline-evidence.json`, etc.), l'état `v3-candidate` et le verrou
`v3-gitlab-pilot.lock` désignent des **formats**, comme le contrat `/health` v3
ou le lockfile npm v3. Ils ne changent pas : anciens fichiers, signatures et
empreintes restent valides sans conversion.

**Changements visibles, qui échouent explicitement avec l'ancien nom :**
`python -m scripts.v3_<module>` devient `scripts.v2_ext_<module>`
(`v3_v2_live_policy` devient `v2_ext_central_model_policy`) ; les guides `V3_*.md`
et exemples `v3-*.example.json` deviennent `V2_*` et `v2-*` ; `docker/v3` devient
`docker/v2-extensions` ; le workflow s'appelle `qualification-v2-extensions`
(mettre à jour une protection de branche qui exigerait l'ancien). Les codes de
motif `v3-…` émis par ces modules deviennent `v2-…`.

## 11. Profils de configuration

À ajouter à la configuration obligatoire (`GITLAB_*`, `REPOS`, `ALLOWED_AUTHORS`,
clé fournisseur). Aucun profil ne désactive le confinement.

### Économique : moins d'appels

```dotenv
# profil: economique
MODEL_DEV=opencode/big-pickle
DESIGN_REVIEW_ENABLED=false
ECC_USE_PLAN_SKILL=false
ECC_TDD_REFACTOR=true
ECC_AGENTSHIELD_ENABLED=true
ACCEPTANCE_ENABLED=true
ACCEPTANCE_STRICT=false
V2_MAX_CORRECTIONS=1
ECC_NATIVE_COMMANDS=
```

Compromis : pas de plan ni de relecture de conception ; une erreur d'approche
n'apparaît qu'après le code.

### Équilibré : conception `fast`

```dotenv
# profil: equilibre
MODEL_DEV=opencode/big-pickle
DESIGN_REVIEW_ENABLED=true
DESIGN_REVIEW_REQUIRED=true
DESIGN_REVIEW_MODE=fast
ECC_USE_PLAN_SKILL=true
ECC_AGENTSHIELD_ENABLED=true
ACCEPTANCE_ENABLED=true
ACCEPTANCE_STRICT=true
ECC_COMMIT_MESSAGE_ENABLED=true
```

Compromis : une relecture fonctionnelle unique remplace conception et exigences ;
l'acceptation stricte bloque aussi les critères non vérifiables.

### Renforcé : conception `strict`

```dotenv
# profil: renforce
MODEL_DEV=opencode/big-pickle
DESIGN_REVIEW_ENABLED=true
DESIGN_REVIEW_REQUIRED=true
DESIGN_REVIEW_MODE=strict
DESIGN_REVIEW_MAX_CYCLES=2
ECC_AGENTSHIELD_ENABLED=true
ACCEPTANCE_ENABLED=true
ACCEPTANCE_STRICT=true
ECC_REVIEWS_FAIL_CLOSED=true
ECC_COMMIT_MESSAGE_ENABLED=true
V2_TEST_TIMEOUT=300
V2_REVIEW_SECONDS=300
```

Compromis : davantage d'appels, de durée et d'arrêts `BLOCKED`, en particulier sur
les critères non vérifiables.

## 12. Backends, hôtes et cgroup

| `V2_BACKEND` | Usage |
| --- | --- |
| `docker` | contrôleur Linux amd64 dans Docker ; défaut de `make` hors Linux x86_64 |
| `native` | Python sur Linux x86_64 ; défaut sur cet hôte |
| `vm` | VM locale facultative (`V2_VM_*`) |
| `auto` | `vm` si configurée en LIVE hors Linux, sinon `native` |

| Hôte | Compatibilité prévue | Qualification effectuée |
| --- | --- | --- |
| Mac Intel | contrôleur Docker | LIVE réel, Docker 20.10, cgroup v1 |
| Mac Apple Silicon | Docker avec émulation amd64 | non effectuée |
| Windows | `scripts/v2_docker_live.ps1` ou Git Bash | non effectuée sur Windows |
| Linux x86_64 | natif ou Docker | tests et Docker cgroup v1 en bac à sable, pas de LIVE réel |
| Linux ARM | Docker avec émulation | non effectuée |

`PIPELINE_CGROUP_VERSION` : `2` (défaut) ou `1`, choisi explicitement ; il doit
correspondre au démon. La v1 exige les limites mémoire, swap, PID, CPU et seccomp.
Un démon cgroup v2 réel n'a pas été qualifié avec ce contrôleur. Détails :
[LIVE Docker](LIVE-DOCKER.md).

## 13. Cas réel : issue 159

| Élément | Valeur observée |
| --- | --- |
| Hôte | Mac Intel, Docker 20.10, cgroup v1 (`VERIFIED`) |
| Modèle | `opencode/big-pickle` |
| Dépôt / type | `abdasidi/todo-backend`, `node` |
| Conception | `fast` |
| TDD | `RED_GREEN_REFACTOR_OBSERVED` ; 9 tests avant, 13 après |
| Portes finales | revue, sécurité, AgentShield, acceptation, périmètre, message : `PASS` |
| Publication | MR brouillon [!39](https://gitlab.com/abdasidi/todo-backend/-/merge_requests/39) |
| Durée des phases | environ 17 minutes après préparation |
| Incident | un HTTP 502 GitLab, résolu par relecture |

C'est une **réussite LIVE**, pas une qualification de production : le rapport
indique `production_ready: false` et `qualification: NOT_PERFORMED`. L'exécution
précède le patch de stabilisation et n'a pas été rejouée depuis.

## 14. Erreurs fréquentes

| Motif ou symptôme | Cause | Solution |
| --- | --- | --- |
| `linux-amd64-cgroup-v2-required` | démon en cgroup v1 ou hôte non admis | `PIPELINE_CGROUP_VERSION=1` si le démon est en v1 |
| `cgroup-v1-resource-limits-unavailable` | limites noyau absentes (ex. swap) | activer les limites ou passer en v2 |
| `docker-containerd-image-store-unsupported` | magasin containerd | le désactiver dans Docker Desktop |
| `pinned-image-pull-failed` | registre inaccessible | `docker login ghcr.io` |
| `controller-config-copy-failed` | copie du `.env` impossible | vérifier le fichier et Docker |
| `live-controller-already-exists` | exécution en cours ou interrompue | attendre, sinon supprimer le conteneur arrêté |
| `range of CPUs is from 0.01 to 1.00` | Docker n'a qu'un CPU | `OPENCODE_LIMITS_JSON={"v2_confinement.cpus":1}` |
| `selected-provider-api-credential-missing` | clé absente | renseigner la clé du fournisseur choisi |
| `issue-status-todo-required` | label de statut manquant ou multiple | un seul label admis |
| `issue-provenance-rejected` | label posé par un compte non autorisé | faire reposer le label |
| `tdd-required-red-not-observed` | les nouveaux tests passent déjà ou erreur d'environnement | préciser le comportement attendu, ou `characterization` |
| `design-findings-unresolved` | constat bloquant persistant | clarifier l'issue |
| `ecc-review-inconclusive` | verdict absent | relancer ; vérifier le modèle et les délais |
| `acceptance-findings-unresolved` | critère non satisfait | corriger le critère ou l'issue |
| `semantic-scope-inconclusive` | périmètre non démontrable | issue plus précise, changement plus petit |
| `design-fast-required-gates-disabled` | `fast` avec une porte coupée | réactiver ou utiliser `strict` |
| `v2-test-toolchain-unavailable-or-unqualified` | profil sans outillage | voir [§6](#6-profils-de-tests) |

Après un arrêt, conserver le rapport `v2-live-report-issue-<n>.json` et ne jamais
publier de jeton avec les journaux.

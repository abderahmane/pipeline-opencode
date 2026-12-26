# Issues V2/V3 avec Docker seul (cgroup v2 par défaut, v1 au choix)

OpenCode 2 est le moteur par défaut. V1 reste accessible avec `RUNTIME=v1`.

| Hôte | Commande | Prérequis |
| --- | --- | --- |
| macOS Intel ou Apple Silicon | `make run-agent ISSUE=…` | Docker, make |
| Linux ARM | `make run-agent ISSUE=…` | Docker, make |
| Linux x86_64 | `make run-agent ISSUE=…` | moteur natif (Python 3.11+, `requirements.lock`) ; sinon ajouter `V2_BACKEND=docker` |
| Windows PowerShell | `scripts/v2_docker_live.ps1` | Docker Desktop, conteneurs Linux |
| Windows Git Bash | `make run-agent ISSUE=…` | Docker Desktop, make |

`make build`, les essais hors ligne et `V2_CONFIG=…` gardent leurs contraintes
d'hôte antérieures ; ils ne sont pas nécessaires pour traiter une issue.

## Commande

```sh
# Démon cgroup v2 (défaut)
make run-agent-v2 ISSUE=159 DRY_RUN=false PUBLISH=true
# Démon cgroup v1, choisi explicitement
make run-agent-v2 ISSUE=159 DRY_RUN=false PUBLISH=true PIPELINE_CGROUP_VERSION=1
```

Sur un hôte autre que Linux x86_64, une issue (dry-run ou LIVE) passe par défaut
par le contrôleur Docker. Sur Linux x86_64, le moteur natif reste utilisé (`V2_BACKEND=docker` pour
forcer le contrôleur). `native`, `vm` et `auto` gardent leur comportement.

Windows sans `make` (les variables d'environnement restent prises en compte) :

```powershell
# Si les scripts locaux sont bloqués : Set-ExecutionPolicy -Scope Process RemoteSigned
$env:PIPELINE_CGROUP_VERSION = '1'   # seulement pour un démon cgroup v1
./scripts/v2_docker_live.ps1 -Issue 159 -DryRun false -Publish true
```

## Modèle de confiance

Le contrôleur reçoit `/var/run/docker.sock` : il dispose des droits du démon,
comme le moteur natif Linux qui pilote Docker directement. Un défaut dans le
contrôleur aurait donc ces droits. Aucun code du dépôt cible n'y est exécuté.
Le conteneur est en lecture seule, sans capability, avec `no-new-privileges`.
Les conteneurs d'agent et de test gardent leurs restrictions et attestations.
Le fichier `.env` est copié dans un volume Docker supprimé en fin d'exécution.

En cgroup v1, une sonde hors ligne vérifie dans le noyau les limites mémoire,
swap, PID et CPU avant toute réclamation d'issue et tout appel IA.

## Réglages

`PIPELINE_CGROUP_VERSION` et `V2_ALLOW_AMD64_EMULATION` se posent dans `.env`,
le shell ou la ligne make. Les réglages suivants sont lus avant le contrôleur :
shell ou ligne make uniquement.

| Variable | Défaut |
| --- | --- |
| `V2_BACKEND` | `docker` hors Linux x86_64, sinon `native` |
| `V2_DOCKER_SOCKET` | `/var/run/docker.sock` |
| `V2_CONTROLLER_IMAGE` | `opencode-v2-live-controller:local` |
| `V2_CONTROLLER_NAME` | `opencode-v2-live-controller` (sert aussi de verrou) |
| `V2_CONTROLLER_MEMORY` / `V2_CONTROLLER_PIDS` | `2g` / `512` |
| `V2_CONTROLLER_BASE` | image `docker:24` épinglée (miroir possible) |
| `V2_CONTROLLER_BUILD_NETWORK` | réseau Docker par défaut |
| `V2_CONTROLLER_REPORT` | `v2-live-report-issue-<n>.json` à la racine |

## Reprises techniques bornées (LIVE)

Le préflight natif relance uniquement la commande de métadonnées sans
inférence, si le processus a échoué sans refus ni preuve invalide du garde.
Chaque tentative doit produire sa propre preuve de chargement. Une erreur
de configuration identifiée ou un refus du garde reste bloquant.
La tâche IA elle-même n'est pas rejouée automatiquement. Les lectures GitLab
peuvent être reprises ; les écritures (POST/PUT) ne sont jamais rejouées.
Les téléchargements npm restent soumis à la vérification SHA-512, sans
redirection, sans proxy implicite et sans désactivation de TLS.

Réglages numériques via `OPENCODE_LIMITS_JSON` dans .env (fusionner avec les
réglages déjà présents ; voir `config/c15-limits.example.json`) :

| Clé | Défaut |
| --- | --- |
| `v2_native_provider.preflight_attempts` | 3 |
| `v2_native_provider.preflight_retry_delay` | 2 s |
| `v2_real_publish.http_attempts` (GET uniquement) | 3 |
| `v2_real_publish.retry_delay` | 5 s (progressif) |
| `v2_real_publish.retry_after_max_sec` | 60 s (au-delà, arrêt) |
| `v2_actions_node_deps.download_attempts` | 3 |

Une valeur de 1 pour le nombre de tentatives désactive la reprise concernée.
Les échecs techniques de la conception sont distingués d'une vraie demande de
décision et enregistrés avec des diagnostics bornés, sans sortie brute ni secret.
Une revue indisponible ne vaut jamais une validation.

## Démarrage de toutes les opérations natives

En mode natif, toutes les opérations utilisent par défaut un seul serveur OpenCode
privé sur loopback : le garde est installé dans ce serveur, la commande de
métadonnées doit terminer et une preuve exacte doit être présente avant
l'armement du garde. Aucune session ni inférence n'est demandée avant cette
admission. Les requêtes IA restent filtrées par modèle, prix nul, URL et budget ;
la preuve du même serveur est contrôlée après exécution. Un défaut de preuve,
de démarrage ou de catalogue ne vaut jamais autorisation. Aucun repli de modèle
ou replay de commande IA n'est ajouté.

Le proxy autorise les hôtes de catalogue publics exacts `models.dev` et
`models.opencode.ai` (OpenCode 2.x), en plus des hôtes de fournisseur déjà
configurés. Pas de wildcard ni de désactivation TLS. Seul loopback est exclu
du proxy, pas les hôtes externes.

Réglages via `OPENCODE_LIMITS_JSON` (fusionner avec les réglages existants) :

| Clé | Défaut | Valeurs |
| --- | --- | --- |
| `v2_native_provider.command_startup_mode` | 2 | 2 = serveur partagé, 1 = préflight historique séparé |
| `v2_native_provider.command_ready_seconds` | 60 | 1 à 120 secondes, dans le budget total de la session |

Le développement, les corrections, le refactoring et les revues sans commande
ECC explicite utilisent la commande locale du contrôleur `pipeline-task` dans
le même protocole de session. Ce n'est pas une commande du catalogue ECC et
elle ne change ni l'agent, ni ses permissions, ni les hooks, ni le modèle.
Seules les lectures de métadonnées avant armement sont répétées, dans le délai
prévu, jamais la commande IA. Le mode 1 rétablit le comportement historique
pour les opérations natives. V1 et le transport gateway restent inchangés.
Les erreurs de démarrage du serveur sont classées sans divulguer le contenu
des journaux ni les identifiants. Un échec définitif reste bloquant ; cette
reprise de métadonnées dans une session n'est pas une reprise d'une exécution
LIVE terminée (son espace temporaire privé est nettoyé).

## Convergence de la conception V2

`DESIGN_REVIEW_MODE=strict` (défaut) conserve les trois rôles indépendants et
respecte `DESIGN_REVIEW_MAX_CYCLES`. `fast` fusionne design/exigences dans
une seule session et garde une session sécurité indépendante. Le mode rapide
exige TDD, ECC code/sécurité, AgentShield, échec fermé des revues et acceptation
actifs ; il applique au plus une révision (0 si MAX_CYCLES=0). Les modèles
effectifs configurés pour design et requirements doivent être identiques en
mode rapide. Aucun changement à V1.

Budget nominal : 4 sessions de conception par cycle en strict (plan + 3
revues), 3 en fast (plan + fonctionnel + sécurité), donc au maximum 6 sessions
en fast avec une révision. Un seul réessai de format est autorisé par run
si `DESIGN_REVIEW_FORMAT_RETRY=true` (défaut), soit jusqu'à 7 sessions en fast :
uniquement sur un `VERDICT: PASS` générique isolé, sans JSON ou findings.
Le même reviewer relit le même plan ; les autres reviews et le registre
restent acquis. Aucun réessai d'un JSON invalide, verdict négatif, finding
ou résolution manquante. Mettre la variable à `false` pour le désactiver.
Ce n'est pas une garantie de durée : chaque session
conserve les budgets `V2_REVIEW_CALLS` et `V2_REVIEW_SECONDS`.

Tous les rôles lisent le même bloc canonique complet et le contrat des étapes
**futures** du contrôleur : RED/GREEN/REFACTOR, suite de tests, revues, AgentShield,
preuves d'acceptation et résumé. Le plan n'est pas une preuve d'exécution.
Les anciens blockers sont conservés sous des IDs stables et réexaminés par
leur reviewer à chaque révision, y compris ceux précédemment résolus. Une
résolution requiert une citation effectivement présente dans le plan courant
ou le contrat ; la pertinence sémantique reste jugée par le reviewer.
Le champ canonique est `resolutions`. L'alias observé en LIVE
`prior_findings_resolutions` est accepté seul, avec les mêmes contrôles
d'IDs, de statut et de preuve ; deux champs simultanés ou des clés inconnues
sont refusés. Aucune réinterprétation des constats ni nouvelle inférence pour
cet alias. Les erreurs de JSON, de champ, de finding ou de résolution sont
distinguées dans les rapports contrôleur.
Absence/erreur de verdict, ID omis, finding critique/élevé restant ou décision
opérateur non résolue bloquent le développement. Les remarques moyennes/faibles
restent des données consultatives, non une autorisation d'élargir le périmètre.
Toutes les gates après développement restent inchangées.

Les phases `DESIGN_REVIEW_FUNCTIONAL`, `DESIGN_REVIEW_DESIGN`,
`DESIGN_REVIEW_REQUIREMENTS` et `DESIGN_REVIEW_SECURITY` identifient le rôle
en cours. Les rapports enregistrent le cycle, l'empreinte du plan, le registre
et le nombre de blockers ouverts. Le mode rapide n'est pas un mode de
publication forcée.

## Prérequis et limites

- Les images de `config/v2-direct/registry-r1221.json` doivent être accessibles
  (`docker login ghcr.io` si elles sont privées).
- Magasin d'images classique : désactiver « Use containerd for pulling and
  storing images » sur les Docker Desktop récents.
- Moins de 2 CPU pour Docker : poser
  `OPENCODE_LIMITS_JSON={"v2_confinement.cpus":1}`.
- Démon arm64 : le contrôleur active seul l'émulation amd64
  (`V2_ALLOW_AMD64_EMULATION=false` l'interdit). Plus lent : augmenter au besoin
  `V2_TEST_TIMEOUT`.
- Issue : ouverte, auteur autorisé, un seul label de statut `status::todo`
  (ou libellé configuré) et un seul `repo::<nom>` présent dans `REPOS`.
- Après une interruption brutale, relancer avec la même `ISSUE` ; vérifier les
  conteneurs `v2-provider-proxy` et `pl2-*` restants.

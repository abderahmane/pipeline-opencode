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

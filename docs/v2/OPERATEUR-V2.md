# Guide opérateur V2 / V3

Sections détaillées déplacées depuis le [README](../../README.md). Phases, agents,
modèles et paramètres : [workflow complet V2/V3](PIPELINE-WORKFLOW.md), qui fait
référence.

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

Le traitement LIVE exige un contrôleur Linux amd64 et Docker local avec cgroup v2
(ou v1 choisi explicitement). Sur les autres hôtes, le contrôleur est lancé dans
Docker : voir [LIVE Docker](LIVE-DOCKER.md). Le mode installateur hors ligne et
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
Consulter le [guide VM locale](VM-LOCAL.md) pour l'installation et les
paramètres `V2_VM_*`.

```bash
make run-agent-v2 ISSUE=159 V2_BACKEND=vm
make run-agent-v2 ISSUE=159 V2_BACKEND=vm DRY_RUN=false PUBLISH=true
```

Un succès de publication exige un rapport de la MR effectivement vérifiée
par le moteur. Une interruption de la connexion ne provoque aucune relance
automatique ; contrôler le rapport dans la VM et GitLab avant toute reprise.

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

## Candidat V3 — extensions facultatives V3.8 à V3.29 C5

V3 est intégrée dans V2 : il n'y a pas de second moteur opérationnel. Les modules
ci-dessous sont des extensions candidates, non raccordées au parcours d'une issue
(seul le contrôle facultatif du modèle actif l'est). Les extensions sont disponibles dans les modules Python V3 du répertoire `scripts/` et leurs guides `V3_*.md`. Les exemples `v3-central-config.example.json`, `v3-orchestrator.example.json`, `v3-transaction-journal.example.json` et `v3-audit-handoff.example.json` désactivent les nouvelles interfaces par défaut. Le runner historique n'est pas automatiquement raccordé à ces interfaces ; aucun lancement, basculement, publication ou appel fournisseur n'est autorisé par leur seule configuration.

Les lots V3.8–V3.14 sont une [reconstruction locale sur notes fonctionnelles](../../V3_08_14_RECONSTRUCTION.md), non les sources historiques originales.

Voir [l'état de consolidation V3](../../V3_INTEGRATION_STATUS.md), [la configuration centrale C2](../../V3_29_C2_CENTRAL_CONFIG.md) et [l'orchestrateur C3](../../V3_29_C3_ORCHESTRATOR.md). Les tests Ed25519 utilisent `cryptography` verrouillé dans les dépendances de développement ; le compilateur TypeScript de qualification est verrouillé séparément dans le sous-répertoire `v3_qualification_tools` de `scripts/`. Ne pas confondre réussite hors ligne et qualification de production. Le [runner opérationnel C9/C10](../../V3_29_OPERATIONAL_RUNNER.md) propose six inspections locales facultatives et une interface de maintenance distincte (tableau de bord historique, mémoire, sauvegarde de contrôle, audit signé et dépendances publiques), désactivées par défaut, sans autoriser l’inférence ni la publication.

### IPC local V2 intégré : transport candidat

Le contrôleur portable `opencode_pipeline.v3_host_controller` accepte
`IpcController(..., transport="auto")` (valeur par défaut), `"seqpacket"` (pas de repli) ou `"stream"` (trames
bornées, canal Unix privé hérité). Le mode auto conserve SEQPACKET lorsque
pris en charge et ne se replie que sur une erreur de capacité du noyau.
Aucune écoute réseau, aucun changement de preuve de nettoyage et aucun
remboursement de réservation sur perte de connexion. Les descripteurs
auxiliaires, trames partielles, tailles invalides et replays restent refusés.
Ce transport ne qualifie pas un backend de confinement : les contrôles LIVE
Linux, et le bootstrap de référence Linux avec SO_PEERCRED/MSG_CMSG_CLOEXEC,
restent stricts. Windows sans recvmsg reste refusé.
Les modules V1 `host_ipc` et `host_controller` restent identiques à leur version
historique (SEQPACKET Linux uniquement).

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

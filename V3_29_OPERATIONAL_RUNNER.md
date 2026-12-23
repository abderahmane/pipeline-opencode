# V3.29 — raccordement local, Telegram et mode strict sans dépense

Candidat de stabilisation. Le nouveau point d'entrée
`python -m scripts.v3_operational_runner` exécute réellement la préparation
Git isolée V3.12 via C2/C3 et C4 avec dédoublonnage inter-lots. Il ne
lance pas d'agent IA, n'exécute pas le code des issues et ne publie rien.
Tous les interrupteurs sont OFF dans l'exemple fourni.

## Configuration et utilisation

- Créer un répertoire d'état privé (0700), externe au dépôt des sources
  et aux sorties Git. Les fichiers de configuration JSON doivent être
  privés (0600), appartenir à l'opérateur, sans lien symbolique.
- Copier `v3-operational-runner.example.json` et activer `enabled`,
  `local_git`, renseigner le SHA-256 stable du projet. `telegram_poll`
  reste indépendant (OFF par défaut). Limites de requêtes de contrôle
  et de cycles de polling configurables.
- C2 : enabled=true, models=[un seul modèle approuvé], active_model=ce
  modèle, modules.recovered.enabled=true, parallel=true. Pour le mode
  Telegram, modules.telegram_control.enabled=true, operator_id et
  allowed_actions explicitement définis. Ne pas activer le contrôle
  Telegram historique en même temps. Ce runner local n'héberge pas les
  autres adaptateurs (mémoire, audit, sélection opérationnelle, etc.).
- C3 : enabled=true, operations=["recovered"] ; ajouter "telegram_control"
  si Telegram est activé. C4 : enabled=true, operations=["recovered"],
  deduplicate_issues=true. Utiliser la même base intacte.
- Préparer les fichiers puis définir les arguments communs :
  `--root /chemin/prive --config runner.json --central central.json --orchestrator orch.json --journal journal.json`.
  Les exemples de chemins sont à adapter. Commandes : `init` une seule
  fois ; `status` ; `control start --authorize` ; `prepare --source ... --out ... --commit ... --batch ... --operation-id ... --issues issues.json --authorize`.
  Le fichier issues contient une liste d'objets {issue_id, paths}, par
  exemple [{"issue_id":"17","paths":["src/a.py"]}].
- `control pause|resume|stop --authorize` modifie l'admission des lots.
  /lancer ouvre l'admission ; il ne déclenche pas automatiquement un
  lot ni un modèle. La préparation reste une commande explicite de
  l'opérateur. Aucun processus actif n'est tué : les transitions se
  font entre lots. Une demande pendant un lot actif est refusée.
- `telegram --authorize` avec V3_TELEGRAM_TOKEN dans l'environnement
  du processus lance une session de polling finie, un seul consommateur
  par répertoire privé. Le contrôleur C3 existant filtre utilisateur,
  chat, âge et confirme les actions ; le backend persiste les
  révisions/empreintes des confirmations. Redémarrer une session
  invalide les confirmations en mémoire. Ne pas utiliser simultanément
  le même bot dans un autre consommateur. Aucun envoi automatique
  par défaut. Le transport Telegram réel reste à qualifier.
- L'identité de configuration est liée à l'état durable. Changer une
  configuration déjà utilisée exige une migration d'état explicitement
  revue ; aucun reset automatique du journal ou des confirmations.
  Arrêter tous les anciens workers avant installation. Une interruption
  durant un travail bloque l'état ; pas de reprise automatique ni
  procédure automatique pour libérer des réservations. Ne pas remplacer
  ou supprimer les bases pour débloquer.

## Réconciliation C7 (manuelle, désactivée sans autorisation)

Le runner mémorise l'identifiant d'opération avant l'admission du lot. Après
interruption, consulter `status` et vérifier les preuves locales du lot.
Arrêter tous les workers et leurs descendants avant d'attester leur absence.
Ne jamais utiliser le drapeau de quiescence si leur arrêt n'est pas établi.

Avec les mêmes options globales de configuration, utiliser :

```bash
python -m scripts.v3_operational_runner \
  --root STATE --config CONFIG --central CENTRAL \
  --orchestrator ORCHESTRATOR --journal JOURNAL \
  reconcile --operation-id ID --expected-revision REV \
  --outcome completed --evidence-sha256 SHA256 --authorize --quiescent
```

Remplacer les valeurs par les références réelles de l'état, de l'opération
et de la preuve vérifiée. Le choix `not_executed` ne libère pas les
réservations. La commande exige la correspondance entre l'identifiant
persisté, le journal et la révision ; elle termine à `stopped`, sans
rejeu ni redémarrage automatique. Une nouvelle commande start explicite
est nécessaire. Les anciens états interrompus sans identifiant, les états
sans journal ou avec journal ambigu et les opérations déjà terminées non
réconciliées restent bloqués. Une interruption entre la réconciliation
du journal et l'écriture de l'état peut être reprise avec la même preuve
et le même résultat.

## Modèle unique et zéro dépense

Le runner local exige exactement un modèle C2 actif et ne possède aucun
chemin d'inférence. Les commandes d'inférence `run` de `v3_activation`,
`run-public-candidate` et `run-routed-public-candidate` de `v3_direct`
et `run` de `v3_routed_issue` exigent désormais
`--strict-central-config` (fichier C2 privé, voir --help).
Les entrées Python utilisant les adaptateurs réels par défaut appliquent
également cette admission ; les doubles injectés dans les tests restent
des interfaces de test, pas des mécanismes de sécurité contre du Python
arbitraire exécuté dans le même processus. V1/V2 ne sont pas modifiés.
Les commandes de profil, de prévisualisation et d'inventaire restent
accessibles sans inférence.

Le garde refuse les routes à deux modèles et les routes non concordantes ;
même une route publique mono-modèle reste refusée tant qu'aucune garantie
de plafond fournisseur zéro dépense vérifiable n'est implémentée. Ce
correctif ne rend donc pas l'inférence V3 opérationnelle. Une preuve
tarifaire opérateur, un quota local ou un readback du gateway ne suffisent
pas. Aucun paramètre ne permet d'autoriser une dépense.

## C9 — inspections locales facultatives

`inspection_operations` (liste JSON du fichier runner, vide par défaut)
autorise uniquement les opérations suivantes. Chacune doit aussi apparaître
dans `operations` du fichier orchestrateur et avoir son module C2 activé.
Les paramètres métier restent ceux du module C2.

| Opération | Arguments propres à inspect-local |
|---|---|
| architecture | --source REPERTOIRE |
| architecture_advanced | --source REPERTOIRE |
| dependencies | --source REPERTOIRE [--snapshot FICHIER] |
| performance | --document JSON --now EPOCH |
| selection | --document JSON --quotas JSON --now EPOCH |
| provider_health | --document JSON --quotas JSON --now EPOCH --revision ID [--last-switch-at EPOCH] |

Le module provider_health exige aussi selection. Les instantanés de
performance et quotas sont des documents historiques privés (0600), non des
mesures LIVE. La couverture complète n'est jamais affirmée par le runner.
La source et le fichier snapshot facultatif doivent être des chemins locaux
réels, distincts du répertoire d'état (ni parent ni descendant). Le
compilateur TypeScript éventuellement configuré reste un outil local de
confiance, hors du dépôt inspecté. Ne pas fournir des sources ou outils
provenant d'un tiers non autorisé. La sortie JSON est destinée à l'opérateur,
pas à un canal public. INSPECTED signifie que le module a retourné un résultat,
pas que son diagnostic est positif ou que le système est qualifié.

Exemple avec les options globales existantes et une configuration explicite :

```bash
python -m scripts.v3_operational_runner \
  --root STATE --config CONFIG --central CENTRAL \
  --orchestrator ORCHESTRATOR --journal JOURNAL \
  inspect-local architecture --source /chemin/reel/du/depot --authorize
```

Les inspections sont synchrones, en lecture seule, sans admission
d'issue, sans transition, sans journalisation transactionnelle et sans
nouvel appel fournisseur. Verrou exclusif; opération active ou état
blocked = refus. La politique C8 vide conserve exactement son empreinte
d'état. Activer une inspection modifie cette empreinte : un état existant
est refusé, jamais réinitialisé. Tester une configuration différente
uniquement dans une qualification isolée, sans réutiliser l'identité d'un
projet opérationnel ni perdre son journal. Une migration durable devra
faire l'objet d'une procédure séparée revue et testée.

Les refus CLI conservent le code retour 2 et ajoutent un code de catégorie
fixe (busy, not-authorized, invalid-input-or-state, missing-file,
already-exists, host-io-error, unexpected-error), sans message brut
d'exception. Aucun changement de règle zéro dépense, aucun basculement
automatique, aucune publication. Le tableau de bord, la sauvegarde,
l'audit et les dépendances LIVE ne sont pas raccordés par ce correctif.

## C10 — maintenance et migration d'inspections

L'interface `python -m scripts.v3_operational_maintenance` ouvre l'état
existant avec ses quatre configurations inchangées et le même journal.
Elle exige deux JSON privés supplémentaires : `--maintenance` (exemple
v3-operational-maintenance.example.json) et `--maintenance-central`
(C2 séparé, avec le même modèle unique actif). Le SHA projet doit être
celui du runner. La liste operations est vide par défaut et le C2
de maintenance doit activer exactement les modules correspondants.

| Option | Module C2 | Commandes |
|---|---|---|
| dashboard_auto | dashboard_auto | dashboard --document HISTORIQUE |
| memory | recovered (memory=true, autres fonctions désactivées) | memory-init ; memory-record --document PREUVE ; memory-recall --category CATEGORIE |
| backup | backup | backup --quiescent ; restore-review --archive ARCHIVE --sha256 EMPREINTE --target REPERTOIRE --quiescent |
| independent_audit | independent_audit | audit-prepare --candidate SHA256 --evidence JSON ; audit-accept --request-sha256 SHA256 --candidate SHA256 --evidence JSON --report JSON --signature FICHIER |
| dependencies_live | dependencies_live | dependencies-live --source REPERTOIRE --authorize-network |

Chaque commande exige --authorize; utiliser des fichiers privés (0600)
et des répertoires privés (0700), sans jetons dans les documents.
Exemple (adapter tous les chemins) :

```bash
python -m scripts.v3_operational_maintenance \
  --root STATE --config CONFIG --central CENTRAL \
  --orchestrator ORCHESTRATOR --journal JOURNAL \
  --maintenance MAINTENANCE --maintenance-central MAINTENANCE_C2 \
  dashboard --document HISTORIQUE --authorize
```

Exemple C2 de maintenance avec tableau de bord seul :

```json
{
  "enabled": true,
  "models": ["opencode/big-pickle"],
  "active_model": "opencode/big-pickle",
  "modules": {
    "dashboard_auto": {"enabled": true, "interval_seconds": 60}
  }
}
```

Dans maintenance, enabled=true, project_sha256 identique au runner,
operations=["dashboard_auto"], backup_store=null. La cadence de
rafraîchissement et de sauvegarde persiste entre appels; déclencher
les ticks par un ordonnanceur externe (pas de daemon créé). L'historique
v3-performance-events/1 est fourni par l'opérateur : couverture
incomplète, aucune nouvelle mesure fournisseur. Un crash avant le
reçu de cadence peut provoquer une nouvelle archive ou publication
locale du rapport, jamais une nouvelle issue.

Mémoire : initialisation unique; stockage de métadonnées uniquement :
event_sha256, commit, category et optionnellement correction_sha256
avec evidence_sha256. Aucun log brut ni correction automatique.

Sauvegarde : backup_store privé, absolu, canonique, disjoint de l'état.
Les paths C2 exigent runner.json et journal.sqlite3; seuls ces fichiers
et les fichiers connus de maintenance (mémoire, dashboard, cadence,
audit nommé par empreinte SHA256) sont admissibles. Ne lister que
les fichiers déjà créés. Les WAL/SHM/journaux SQLite résiduels sont refusés.
Arrêter tout processus externe avant --quiescent; conserver le SHA256
hors de la machine. Les quatre fichiers de configuration et les
documents externes doivent être sauvegardés séparément.
restore-review ne restaure que dans un sous-répertoire de contrôle
avec le marqueur resume_authorized=false, refusé par le runner.
Ne jamais retirer ce marqueur sans procédure indépendante de restauration
opérationnelle : l'archive peut omettre des réservations récentes.

Audit : allow_dispatch=false obligatoire. audit-prepare conserve
la demande, sans token de dispatch; transmettre manuellement la demande
et les preuves à un auditeur. audit-accept vérifie la signature Ed25519
hexadécimale en fichier privé et les empreintes courantes, consomme le
reçu atomiquement. La signature prouve la possession de la clé de
confiance, pas l'exécution de Claude ni l'indépendance réelle.
La modification du C2 de maintenance invalide les demandes pendantes.

Dépendances LIVE : allow_network=true dans C2 et --authorize-network
explicite en plus de --authorize. Seuls les paquets publics de la
liste public_packages sont envoyés aux registres OSV/PyPI/npm.
Aucune installation ni inférence; résultats incomplets signalés.
Ne pas autoriser des noms de paquets privés.

### Migration C9

Préparer les trois nouveaux JSON runner/C2/C3, sauvegarder l'état vérifié,
arrêter les workers et Telegram, lire status avec la configuration
ancienne pour obtenir la révision exacte. Le projet, modèle, journal,
paramètres hors inspection_operations et modules non concernés restent
identiques.

```bash
python -m scripts.v3_operational_runner \
  --root STATE --config ANCIEN_CONFIG --central ANCIEN_CENTRAL \
  --orchestrator ANCIEN_ORCHESTRATOR --journal JOURNAL \
  migrate-inspections --new-config NOUVEAU_CONFIG \
  --new-central NOUVEAU_CENTRAL --new-orchestrator NOUVEAU_ORCHESTRATOR \
  --expected-revision REV --authorize --quiescent
```

L'état doit être idle ou stopped, inactif, avec révision exacte et
sans opération incertaine. La migration remplace atomiquement
l'empreinte et incrémente la révision, sans réécrire le journal ni
les confirmations. Utiliser ensuite les nouveaux fichiers pour status.
Aucun démarrage automatique; les changements de politique hors
activation/désactivation des inspections restent refusés.

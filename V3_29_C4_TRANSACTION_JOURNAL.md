# V3.29-C4 — Journal transactionnel et reprise contrôlée

Module facultatif SQLite : admission atomique avant exécution, interdiction de rejouer un identifiant déjà admis. C3 reste compatible ; le runner doit choisir l'adaptateur `TransactionalOrchestrator`. Aucun service autonome, retry automatique, appel IA supplémentaire ni autorisation de production.

## Configuration

`v3-transaction-journal.example.json` : enabled=false, operations=[], max_records=100000, busy_timeout_ms=5000. Le chemin de stockage est explicite. Le runner de confiance doit fournir un identifiant stable et opaque, et le SHA-256 d'une requête canonique incluant la méthode et tous ses paramètres pertinents. Aucun secret dans l'identifiant. L'empreinte C2 est liée à l'admission.

Initialiser une fois avec `Journal(root, cfg, create=True)` dans un répertoire privé existant (propriétaire courant, mode 0700). Redémarrer avec `Journal(root, cfg)`. Construire `TransactionalOrchestrator(facade, journal)` puis appeler `wrapper.execute('observe_existing', modele, appel_deja_autorise, operation_id=id_stable, request_sha256=empreinte, authorized=True)`. Les opérations autorisées doivent être un sous-ensemble de celles de C3. L'adaptateur asynchrone expose `observe_existing_async`.

## Reprise et limites

- `in_progress` est durable avant le callback. `completed` signifie retour du callback et finalisation locale, non preuve du succès métier distant. Exception/annulation : `uncertain`. Interruption brutale : `in_progress` peut subsister.
- `pending()` liste les opérations à examiner. Le runner doit établir l'arrêt réel avant `mark_interrupted(..., authorized=True, quiescent=True)`. Un délai écoulé ne prouve pas cet arrêt.
- `reconcile(..., outcome='completed'|'not_executed', evidence_sha256=..., authorized=True)` consigne une décision et une empreinte, sans vérifier la vérité externe de la preuve. Même après réconciliation, l'ancien ID ne peut pas être rejoué. Nouvelle opération : nouvel ID et nouvelle autorisation.
- Initialisation exclusive ; base manquante ou vide au redémarrage : refus. Saturation : refus sans éviction. Ne pas purger ni restaurer une ancienne base et reprendre aveuglément.
- SQLite BEGIN IMMEDIATE, synchronous=FULL, stockage local privé Linux/POSIX. Pas de partage multi-machines. Le journal ne stocke ni contenu des requêtes, ni résultats, ni exceptions, ni secrets. Ne pas copier une DB active comme un fichier ordinaire ; la sauvegarde cohérente et la prévention du rollback restent à intégrer.
- Admission au plus une fois par ID dans une même base intacte, uniquement pour les appels routés par l'adaptateur. Pas de garantie exactement une fois sur un système externe, pas de reprise automatique d'un effet ambigu, pas de restauration intégrale de l'état métier ni de persistance complète des confirmations Telegram/audit. Le journal n'authentifie pas le client. Les callbacks sont du code de confiance.
- Runner réel V1/V2/V3.14, LIVE, Claude, Ruff, mypy, Docker, Python 3.12 : non qualifiés.

## Protection inter-lots (optionnel)

`deduplicate_issues=false` par défaut ; activer avec
`enabled=true`, `operations=["recovered"]` (ou ajouter recovered aux
opérations existantes) et `max_issue_reservations=100000` (1 à 1 000 000).
C2/C3 doivent déjà autoriser la préparation parallèle. Passer
`project_sha256` à `TransactionalOrchestrator.execute("recovered_prepare_batch", ...)`
en plus de l'identifiant d'opération et de l'empreinte de la requête.
Le runner doit fournir une identité projet stable, approuvée et unique,
indépendante du chemin de checkout, et des identifiants d'issue stables
dans ce projet. Ne pas les régénérer entre lots.

Lors de l'admission, toutes les issues du lot sont réservées dans la même
transaction SQLite que l'opération C4, avant toute préparation Git.
Une seule issue déjà réservée bloque le lot entier ; aucun nouvel
identifiant d'opération ni dossier Git n'est créé par ce refus. Les
réservations restent présentes après échec, interruption ou
réconciliation, y compris "not_executed". Aucune libération automatique.
`Journal.issue_status(project_sha256, issue_id)` expose l'état local et
l'ID d'opération. Le journal garde les empreintes des issues, pas leur texte.

**Migration explicite** : arrêter tous les anciens workers et sauvegarder
la base cohérente avant activation. Le nouveau schéma 2 conserve la table
des opérations. Avec d'anciennes opérations recovered, il faut fournir
`issue_history=((project_sha256, issue_id), ...)` vérifié par l'opérateur
(dont les issues possiblement déjà traitées). Un tuple vide constitue une
attestation explicite de l'absence d'issues historiques, pas une détection
automatique. Les opérations recovered en cours ou incertaines doivent
être réconciliées avant import. Un schéma 2 incomplet n'est jamais
réinitialisé. L'ancien logiciel ne lit pas le schéma 2 : ne pas revenir
en arrière en relançant l'ancienne version sur la base migrée.

La protection peut être désactivée, mais toute admission recovered sans
protection dans la base migrée invalide conservativement la couverture.
La réactivation exige une revue historique explicite ; elle n'efface pas
les réservations déjà présentes. Utiliser la même base intacte pour tous
les lots concernés ; aucun verrou distribué, protection contre rollback,
ou authentification de l'identité projet n'est fourni. Les appels directs
à C3 ou aux API Git ne passent pas par C4 et restent hors garantie.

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

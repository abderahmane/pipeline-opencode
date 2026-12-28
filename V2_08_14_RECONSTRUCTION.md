# V2.8–V2.14 — reconstruction locale du cahier opérateur

Les notes historiques transmises décrivent les contrats fonctionnels, mais ne
contiennent pas leurs sources. Cette implémentation additive est une
reconstruction, non une restauration à l'identique. Elle ne déclenche aucun
appel IA, fournisseur, forge distante, installation de plugin ou publication.

| Lot | Interface locale dans `scripts/v2_ext_recovered_lots.py` | Limite |
|---|---|---|
| V2.8 | `correction_preview` | Ruff I001 réel en stdin, diff seulement, périmètre autorisé, contrôle structurel AST ; revue humaine nécessaire. |
| V2.9 | `catalog_preview` | Inventaire Python/Node/Rust/Go/Java/Flutter/Docker, catalogue local explicitement approuvé, permissions, version, SHA-256 ; aucune installation. |
| V2.10 | `AuditBatch` | Un auditeur par défaut, jusqu'à trois sur autorisation et budget supplémentaires, clés distinctes, reçus Ed25519 liés au même candidat ; aucune sollicitation réelle. |
| V2.11 | `diagnose` | Classification des journaux GitHub/GitLab fournis localement, commit concordant et empreintes ; ni collecte distante ni authentification du journal. |
| V2.12 | `prepare_batch` | Préparation Git locale de copies indépendantes, deux travailleurs par défaut, contrôle des périmètres et conflits, réservation par lot ; ni exécution des issues ni publication ; dédoublonnage inter-lots facultatif via C4, pas via API directe. |
| V2.13 | `ErrorMemory` | SQLite local privé, identifiants par projet, catégorie, correction et preuve référencées par empreintes, idempotence ; pas de journal brut ni réapplication automatique. |
| V2.14 | `selection_preview` | Routage V2.6 et mesures V2.21, quotas, prix déclarés nuls et coût mesuré nul, rôle compatible ; pas de validation fournisseur ni changement de modèle automatique. |

## Configuration

Copier `v2-recovered.example.json` vers un fichier de configuration local.
`load_config(Path(...))` valide la configuration JSON et refuse les clés
inconnues, dupliquées et limites incohérentes. L'interrupteur global
`enabled` et les sept interrupteurs de fonction sont **désactivés par
défaut**. Activer `ci` avec `autocorrect` pour préparer un correctif.
Les plafonds de ressources sont documentés dans l'exemple, validés par
`Config`. Les décisions de sécurité (zéro coût, pas de lancement,
autorisations explicites) ne sont pas contournables par configuration.

Les fonctions sont des API locales appelées explicitement par un opérateur
ou adaptateur de confiance. La configuration centrale C2 accepte maintenant
`modules.recovered` selon le même schéma que `v2-recovered.example.json`.
La valeur par défaut est omise de la représentation canonique C2 : les
empreintes de configurations historiques restent identiques. L'exemple
central documente tous les paramètres. Activer ensuite l'opération
`recovered` de la politique C3 et les interrupteurs nécessaires ;
l'autorisation explicite reste obligatoire pour chaque appel de façade.

- Les sept lots disposent d'une méthode nommée dans `Orchestrator`.
- La sélection V2.14 utilise exclusivement la configuration de sélection
  centrale, le modèle actif central et les mesures locales observées
  (ou un document historique fourni par le runner de confiance).
- L'audit V2.10 réutilise l'auditeur primaire épinglé par C2 ; C3 refuse
  une deuxième voie d'audit concurrente. Les auditeurs supplémentaires
  restent facultatifs, explicitement approuvés. Aucun dispatch.
- C4 accepte les trois opérations d'écriture : préparation Git,
  initialisation SQLite et enregistrement de mémoire. Le runner de
  confiance fournit un identifiant stable et une empreinte de requête ;
  un identifiant déjà réservé n'est jamais rejoué. Une exception laisse
  une opération incertaine à rapprocher manuellement. Les API directes
  restent disponibles ; seul un passage par l'adaptateur C4 bénéficie
  de cette protection. Le [registre C4](V2_29_C4_TRANSACTION_JOURNAL.md#protection-inter-lots-optionnel)
  peut en plus refuser une même issue stable entre lots dans une base intacte.

Le branchement au runner distant réel et la qualification de ses
transports, ainsi que le pilotage Telegram, restent distincts. La
présence de la façade locale ne vaut pas activation opérationnelle.


Les tests locaux utilisent des journaux, dépôts et reçus synthétiques, et
exercent le binaire Ruff et les opérations Git sur des fixtures isolées.
Une signature synthétique n'est pas un audit indépendant. Les coûts et
quotas fournis ne constituent pas une attestation LIVE.

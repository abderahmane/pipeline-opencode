# V3.8–V3.14 — reconstruction locale du cahier opérateur

Les notes historiques transmises décrivent les contrats fonctionnels, mais ne
contiennent pas leurs sources. Cette implémentation additive est une
reconstruction, non une restauration à l'identique. Elle ne déclenche aucun
appel IA, fournisseur, forge distante, installation de plugin ou publication.

| Lot | Interface locale dans `scripts/v3_recovered_lots.py` | Limite |
|---|---|---|
| V3.8 | `correction_preview` | Ruff I001 réel en stdin, diff seulement, périmètre autorisé, contrôle structurel AST ; revue humaine nécessaire. |
| V3.9 | `catalog_preview` | Inventaire Python/Node/Rust/Go/Java/Flutter/Docker, catalogue local explicitement approuvé, permissions, version, SHA-256 ; aucune installation. |
| V3.10 | `AuditBatch` | Un auditeur par défaut, jusqu'à trois sur autorisation et budget supplémentaires, clés distinctes, reçus Ed25519 liés au même candidat ; aucune sollicitation réelle. |
| V3.11 | `diagnose` | Classification des journaux GitHub/GitLab fournis localement, commit concordant et empreintes ; ni collecte distante ni authentification du journal. |
| V3.12 | `prepare_batch` | Préparation Git locale de copies indépendantes, deux travailleurs par défaut, contrôle des périmètres et conflits, réservation par lot ; ni exécution des issues ni publication ; pas de dédoublonnage inter-lots. |
| V3.13 | `ErrorMemory` | SQLite local privé, identifiants par projet, catégorie, correction et preuve référencées par empreintes, idempotence ; pas de journal brut ni réapplication automatique. |
| V3.14 | `selection_preview` | Routage V3.6 et mesures V3.21, quotas, prix déclarés nuls et coût mesuré nul, rôle compatible ; pas de validation fournisseur ni changement de modèle automatique. |

## Configuration

Copier `v3-recovered.example.json` vers un fichier de configuration local.
`load_config(Path(...))` valide la configuration JSON et refuse les clés
inconnues, dupliquées et limites incohérentes. L'interrupteur global
`enabled` et les sept interrupteurs de fonction sont **désactivés par
défaut**. Activer `ci` avec `autocorrect` pour préparer un correctif.
Les plafonds de ressources sont documentés dans l'exemple, validés par
`Config`. Les décisions de sécurité (zéro coût, pas de lancement,
autorisations explicites) ne sont pas contournables par configuration.

Les fonctions sont des API locales appelées explicitement par un opérateur
ou futur adaptateur de confiance. La configuration est séparée du schéma
C2 historique afin de ne pas modifier les empreintes des configurations
validées préexistantes. Le branchement de ces API au runner réel, leur
pilotage depuis Telegram et leur intégration au flux C3/C4 exigent un lot
d'intégration et une qualification distincts. Ne pas traiter leur présence
comme une activation opérationnelle.

Les tests locaux utilisent des journaux, dépôts et reçus synthétiques, et
exercent le binaire Ruff et les opérations Git sur des fixtures isolées.
Une signature synthétique n'est pas un audit indépendant. Les coûts et
quotas fournis ne constituent pas une attestation LIVE.

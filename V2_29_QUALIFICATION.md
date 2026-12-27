# V2.29 — Qualification isolée et contrôle du paramétrage

Ce candidat couvre V2.15–V2.29 seulement. Le dépôt V2 et le cumul V2.14 restent requis. Le préflight V2.19 reste inchangé ; utiliser V2.29 pour le nouveau périmètre. Aucune admission production ni publication.

Depuis une extraction propre et de confiance, avec Python, packaging, cryptography, Node et TypeScript déjà installés hors extraction :

```sh
python -B -m scripts.v2_ext_qualification_final . --manifest /chemin/V2.29-manifeste.json --config /chemin/V2.29-config.json > /chemin/qualification.json
```

Activer explicitement `enabled` (false par défaut), indiquer `typescript_module` (chemin vers typescript.js hors extraction). `test_timeout_seconds`, `syntax_timeout_seconds`, `max_file_bytes` configurables. Le manifeste externe contient les empreintes et groupes disjoints de tests avec leurs effectifs attendus ; vérifier sa provenance. Ce n'est pas un bac à sable. Code 3 : succès local mais livraison bloquée. Code 2 : désactivé, refus ou échec. Aucun succès production. Conserver les journaux localement.

## Contrôle du paramétrage
V2.20–V2.29 exposent une classe Config désactivée par défaut ; cela ne prouve ni l'exhaustivité des réglages métier ni leur intégration. V2.15 conserve des délais et paramètres de polling fixes ; V2.16 conserve des modèles/seuils fixes ; V2.17 expose partiellement ses limites ; V2.18 conserve des budgets de scan fixes ; V2.19 a un inventaire figé pour son archive. Ces écarts ne sont pas corrigés. Les invariants de sécurité ne doivent pas devenir contournables. V2.0–V2.14 non vérifiés intégralement.

## Qualification complète dans le vrai dépôt
1. Récupérer le checkout V2.14, son commit et la base V2 ; vérifier l'identité Git et préserver V1/V2. `git apply --check` du patch sur branche propre avant application.
2. Raccorder les modules au runner réel, centraliser les configurations en conservant la compatibilité, corriger les paramètres historiques et tester activation/désactivation, erreurs, concurrence, persistance, unicité du modèle actif.
3. Examiner les workflows et dépendances verrouillées. Exécuter Ruff, mypy, Python 3.12, Node/ECC, Docker et régressions V1/V2 selon la configuration réelle. Aucun push ni installation implicite.
4. Faire auditer indépendamment par Claude les sources, preuves et contrats réels ; corriger les écarts et rejouer les tests concernés. LIVE uniquement avec autorisation et budgets explicites.
5. Rendre les preuves et la décision de l'opérateur ; la qualification isolée ne valide aucune étape ci-dessus.

# V2-L14/V2-L16 — recette préparatoire hors ligne

Aucun chemin de production ne dépend de ces outils. Les données de prix et
consommation réelles, les contrats OmniRoute vérifiés, la recette du vrai
runtime et les benchmarks des étapes précédentes manquent toujours. Le pack
contient PA 0.6.4 et n8n V14, mais aucun contrat d'intégration validé.

## V2-L14 — Rapprochement de compteurs et estimation

`python -m benchmarks.cost_readiness --input EXPORT.json --out REPORT.json`

L'export normalisé (nouveau format **de recette**, pas une API PA/n8n existante)
contient `schema:1`, `currency` ISO alpha-3, `price_source` (référence opérateur),
`prices`, `runs`, `corrections`, `attempts`. Voir `synthetic_cost_export.json`.
Chaque racine est un quadruplet forge/instance/projet/IID ; les IDs de run
sont uniques dans l'export, ceux de tentative uniques dans le run, ceux de
correction uniques dans la racine. Plusieurs corrections internes peuvent
appartenir au même run. Les corrections externes non encore associées à un
run ne sont pas couvertes. Les durées sont des millisecondes entières ; la
somme des durées de runs n'est pas la durée murale.

Les prix, chaînes décimales non négatives de six décimales au plus, sont
exprimés dans une seule devise par million de tokens. `input` représente les
tokens d'entrée NON cachés, `cached_input` les tokens d'entrée cachés,
`output` les tokens de sortie. Aucun arrondi intermédiaire : calcul en
entiers (10^-12 unité monétaire). Les compteurs d'un export brut fournisseur
doivent être normalisés et vérifiés avant utilisation ; les remises, cache
write, taxes, frais fixes et autres postes ne sont pas modélisés.

Chaque tentative, même un fallback ou un échec, est comptée. Une tentative
incertaine/active, non tarifée ou sans usage rend l'estimation totale
indisponible ; seul le sous-total connu est affiché. Même si toutes les
lignes sont tarifées, les retries opaques et les données omises peuvent
fausser le total. La provenance, l'approbation des prix et la couverture ne
sont pas authentifiées ; le volet financier reste non concluant. Le rapport
n'est ni une facture, ni une preuve de budget, ni un mécanisme d'admission.
Aucun prix réel n'est fourni, aucune donnée brute OmniRoute n'est supposée.

Recette future : obtenir le contrat et un export usage/facture expurgé,
réconcilier chaque tentative et ses retries, faire approuver tarifs et limites
racine, puis intégrer un stockage transactionnel durable hors agents. Vérifier
l'idempotence et la réservation des corrections externes avant création de
l'issue, le crash avant/après émission, la migration sans perte de ledger et
le rapprochement réel. Les quotas run/gateway restent indépendants. Le
prototype SQLite du V2-L11 n'est pas le ledger autoritatif de production.

## V2-L15 — Étude uniquement

Voir `ADR_V2_L15.md`. Les options B/C ne sont pas implémentées. Pas de test de
faisabilité sur agents ou dépôt réel avant les benchmarks des V2-L11 et V2-L13.

## V2-L16 — Inventaire de qualification, jamais une promotion

`python -m benchmarks.qualification_readiness --repo . --runtime v2 --out INVENTORY.json`

Ajouter `--evidence KIND PATH` pour chaque pièce locale expurgée et stable
sélectionnée par l'opérateur. Le script ne lit pas les verdicts, ne vérifie
pas une signature et ne transforme pas une pièce fournie en preuve validée ;
il ne rapporte que la taille, l'empreinte, la catégorie et l'état manquant ou
non vérifié. L'identité Git est celle du dépôt local, pas une preuve de
provenance distante. Ne pas utiliser sur un dépôt hostile en cours de mutation.
Le périmètre commun est conservateur : cible complète avec audits parallèles
et parallélisme inter-dépôts. Si une fonctionnalité est abandonnée, la matrice
manuelle de qualification doit enregistrer la décision et justifier les
critères non applicables. V2 exige les pièces spécifiques du V2-L09/V2-L10 ; V1 ne
les exige pas. Même si tout est fourni, le résultat reste `no-go`.

Recette finale (à exécuter en environnement dédié, sans identifiants de
production) :

1. Figer les commits, images par digest, lockfiles, exports n8n, contrats PA,
   politique et corpus ; vérifier signatures/provenance et scans disponibles.
2. Rejouer toute la suite, documenter les échecs connus et corriger les
   régressions. Capturer les vrais résultats du V2-L09 si V2 est candidate.
3. Exécuter PA -> n8n -> Python -> OpenCode -> MR de test -> relecture ; vérifier
   toutes les transitions, quotas racine, dépendances, doubles admissions,
   429, timeouts, pannes, reprise, injection, canaris, mutations tardives,
   quiescence et isolation. Relier les preuves à l'arbre exact.
4. Mesurer parité, qualité, coût et gains selon les seuils approuvés avant les
   benchmarks. Tout critère obligatoire manquant ou non concluant = no-go.
5. Répéter le rollback : bloquer nouvelles admissions, drainer, réconcilier
   réservations incertaines, sauvegarder/restaurer état et ledger dans une
   copie de test, vérifier les compteurs, revenir aux versions précédentes des
   images/workflows, confirmer les invariants et l'absence de perte.
6. Soumettre la matrice de preuves à un auditeur indépendant et à l'humain.
   Aucune mise en production ni modification de PILOT_ONLY/require_v1 via
   ce rapport. Toute promotion éventuelle fera l'objet d'un patch séparé.

## Tests ciblés

```
python -m pytest -q tests/test_cost_readiness.py tests/test_qualification_readiness.py
```

Retirer les nouveaux fichiers du patch pour revenir à la version précédente ;
conserver les exports et rapports hors du dépôt. Aucun stockage historique
ni paramètre du pipeline de production n'est modifié.

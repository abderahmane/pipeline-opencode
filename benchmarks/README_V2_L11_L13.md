# V2-L11/V2-L13 — préparation hors ligne, non opérationnelle

Ce dossier ne contient aucun chemin d'exécution OpenCode ni de publication. Il
n'est importé ni par le pipeline, ni par le service agent. Le V2-L09 réel et le
benchmark de parité restent des prérequis de toute décision de migration.

## V2-L11 — Répétition des audits parallèles

Depuis la racine du projet et dans un répertoire de test neuf, inaccessible aux
agents (remplacer les chemins ci-dessous si nécessaire) :

```sh
python -m benchmarks.audit_parallel_dry_run --db /tmp/v2-l11-example.db \
  --batch sample-a --slots 3 --out /tmp/v2-l11-example.json
python -m pytest -q tests/test_audit_parallel_dry_run.py
```

Les trois workers exécutent des fonctions Python déterministes sur un objet
`bytes` immuable. Une barrière de test prouve le chevauchement réel de trois
workers, pas la capacité de trois sessions OpenCode. Aucun code utilisateur,
commande shell, modèle ou fournisseur n'est lancé. Le résultat est rattaché au
SHA-256 de la fixture et ne peut pas autoriser une MR.

Le registre SQLite expérimental compte des lots, corrections, opérations
synthétiques et slots réservés sous une racine fournie par le superviseur de test.
La réservation est atomique et persistante ; un lot incertain conserve sa
réservation. Les valeurs d'exemple (3 lots, 9 opérations, 2 corrections, 3 slots)
ne constituent pas une politique approuvée. Il ne mesure ni le temps cumulé,
ni les appels réellement facturables, ni les identités de forge. Il ne s'agit
pas encore du ledger partagé par PA, n8n et le pipeline.

Les threads ne sont pas une sandbox ; ne pas remplacer les fixtures par des
callbacks d'agent ou des exécutables de dépôt. Les fonctions de contrôle sont
bornées ; il n'existe pas de garantie de cancellation forcée pour un thread
bloqué. L'arrêt réel des processus, la séparation des credentials, les copies
montées en lecture seule, les cgroups, les deadlines, les journaux expurgés,
les réservations d'appels en amont et les tests d'intégrité de vrais snapshots
restent à intégrer. Le test d'échec vérifie seulement une décision synthétique.

## V2-L12 — Contrat PA/n8n : recette et vérification encore à faire

1. Le pack fournit l'archive PA 0.6.4 et l'export n8n V14 de relecture et
   correction. Vérifier leurs empreintes contre `SOURCES.md` du pack ; intégrer
   PA 0.6.5 séparément avant V2-L12. Le workflow externe de déclenchement
   mentionné dans les workflows GitHub reste à obtenir ; V15 est un brouillon
   non importé. Ne jamais déduire un contrat de la seule présence d'un fichier.
2. Produire le manifeste de provenance, par exemple :

```sh
python -m benchmarks.integration_readiness --repo . --pa /tmp/pa-source.zip \
  --workflow /tmp/workflow-v14.json --out /tmp/v2-l12-l13-readiness.json
```

   Répéter `--workflow` pour chaque export. Sans les sources, la même commande
   sans `--pa` ni `--workflow` produit un diagnostic de blocage. Le script
   n'extrait ni n'exécute les archives ; il n'affiche pas les paramètres des
   nœuds. Les entrées sont des fichiers locaux stables sélectionnés par un
   opérateur de confiance. Un manifeste complet ne valide jamais le contrat.
3. Auditer la construction du corps des issues, les dépendances PA, les labels,
   les conditions de libération et les corrections n8n. Capturer des fixtures
   actuelles expurgées ; figer les empreintes et les contrats d'API ; comparer
   les tests avant/après. Ne pas ajouter une deuxième source d'autorité.
4. Faire approuver les métadonnées additives, leur provenance et leur mapping
   (absence = legacy ; bloc invalide = refus), le modèle de dépendances entre
   dépôts, le critère de satisfaction d'une dépendance, la machine d'état, et
   les plafonds de budget racine. Le scope métier commence consultatif ; les
   restrictions de sécurité restent bloquantes. PA conserve le découpage.
5. Seulement après ces étapes : implémenter l'annotation et la garde
   d'admission V2-L12, puis tester PA → n8n → pipeline → MR fictive.
   Les réservations et la réconciliation des budgets relèvent de V2-L14A.
   Le contrôle de statut n'est pas une exclusion distribuée atomique ; le
   verrou existant demeure obligatoire. Les modes historiques et la branche
   de départ legacy doivent rester compatibles.

## V2-L13 — Isolation inter-dépôts : inventaire, pas de déverrouillage

Le manifeste répertorie les empreintes et les lignes d'ancrage du verrou local,
du service agent, des groupes CI et des fichiers d'état du pipeline. Il s'agit
uniquement d'une aide à l'inspection statique ; il ne prouve pas l'indépendance.

Avant tout changement : valider le V2-L12 et les budgets cumulés ; inventorier
les ports, volumes, caches, comptes, branches, cgroups, rate limits, watchdog,
logs, état de run et ressources partagées ; définir la partition des états
par dépôt/run (dépôts disjoints, `DATA_DIR` et `STATE_DIR` distincts).
Le `flock` existant n'est pas une coordination multi-hôtes. Ne pas modifier le groupe CI sans file durable et
réconciliation. En cas de fuite ou de processus résiduel, conserver le refus.

Sur une infrastructure isolée et après accord, tester avec faux fournisseur :
1. Deux dépôts indépendants, sur ressources distinctes, chevauchent réellement.
2. Même dépôt ou ressource exclusive : deuxième admission refusée/sérialisée.
3. Crash, rejeu, bail périmé, budget épuisé : pas de deuxième propriétaire et
   aucun push vers un mauvais dépôt. Vérifier l'absence de mélange des logs.
4. Vérifier une seule MR candidate par issue mono-dépôt et préserver les modes
   groupés historiques. Mesurer T1, T2, T3 et coût, indépendamment de V1/V2.
5. Retour arrière : bloquer les nouvelles admissions, drainer et réconcilier
   les workers, préserver le ledger, puis revenir au verrou historique.

Aucun nouveau flag de production, aucun changement de contrat, de verrou,
service, CI ou Publish Gate dans ce patch. La présence des sources ne signifie
pas que V2-L12 ou V2-L13 est implémenté ou validé.

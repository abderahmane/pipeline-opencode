# V2-L14A — Socle historique du registre des budgets racines

Document historique : CORR-E remplace le stockage JSON par SQLite. Voir `V2_L14A_EXPLOITATION.md` pour le contrat opérateur actuel.

Ce module est un composant local expérimental, pas une garde active du pipeline.
Il ne modifie ni `budgets.Ledger`, ni la V1, ni les plafonds par tâche, ni n8n.
Aucun mode de production `ORIGIN_BUDGET` n'est encore exposé. Ne pas activer
par un appel manuel en production.

## Contrat de données

- Identité `(forge, instance, projet numérique GitLab, iid racine)` ; l'appelant
  devra fournir l'URL normalisée de l'instance et vérifier l'identité du projet
  configuré. Le chemin du projet n'est pas une seconde identité.
- `resolve_origin` relit chaque maillon, vérifie la provenance via `issue_trust`
  et lit uniquement l'en-tête exact V14 ; les descriptions imbriquées ne sont
  pas des liens supplémentaires. Il refuse une chaîne de plus de deux corrections.
- Registre JSON schéma 1, fichier `.pipeline-origin-budget.json`, verrou séparé
  sous le répertoire fourni. Écriture atomique, fsync fichier et répertoire,
  verrou local, plafond 16 Mio. Le répertoire doit être privé et de confiance,
  sur un système de fichiers local. Pas de garantie distribuée ni NFS.
- Inscription explicite d'une racine à historique zéro attesté, pas de création
  automatique en cas de fichier manquant. Les racines antérieures ne doivent
  pas être inscrites à zéro. Import/reconstruction historique à réaliser.
- `reserve` vérifie et réserve sous un même verrou ; identifiant global unique
  par événement (run + ordinal), jamais réexécuter un identifiant dupliqué.
  `settle` enregistre la durée observée, idempotence si mesure identique. Après
  crash, une réservation en attente reste consommée, pas de remboursement.
- Durées en millisecondes entières, somme des durées des appels, non pas temps
  mural du run. Une durée réelle supérieure à la réservation est conservée ;
  le registre ne coupe pas le processus. Le futur lanceur doit borner le timeout.
- Les corrections externes sont dédupliquées par IID ; les catégories internes
  test/revue/acceptation partagent un plafond. La catégorie technique représente
  une tentative additionnelle, pas automatiquement une correction interne.
  Le futur raccordement doit définir cette classification précisément pour les
  retries et fallbacks, et ne pas compter deux fois un même appel.
- `log` autorise les dépassements de plafonds dans l'API de réservation, mais
  refuse l'identité ambiguë, la corruption ou les duplications. Le futur mode
  d'observation du pipeline devra enregistrer ces erreurs sans modifier le flux.
  `enforce` est testé uniquement sur fixtures ; aucun seuil approuvé.

## Propositions non approuvées

8 corrections internes, 2 externes, 6 nouvelles tentatives techniques et
3 × `TASK_BUDGET_TOTAL_SEC` en secondes IA cumulées. Observer 20 racines avant
validation humaine. Si le budget de tâche est nul, ne pas inventer de plafond :
une politique explicite est requise. Ne pas convertir en monnaie.

## Étapes restantes

1. Raccordement aux vrais points d'appel V1 (dev/retry, autocorrect, revue,
   acceptation, ECC, design et autres appels) et au registre existant ; l'écriture
   avant dépense complète le journal de fin de run, qui ne couvre pas un crash.
2. Identifiants et budgets des appels multi-issues ou multi-repos à définir sans
   les attribuer arbitrairement. Historique additif `origin`, compte des reprises
   manuelles, réconciliation de réservations et reconstitution d'un magasin perdu.
3. Déploiement du magasin commun à des workers isolés : ne pas confondre avec
   leurs `DATA_DIR`/`STATE_DIR` distincts ; architecture du stockage à valider.
4. Arrêt propre, note unique, status::error, tests d'intégration faux GitLab ;
   commande opérateur auditée de réinitialisation (aucune n'est fournie ici).
5. Observation réelle, seuils approuvés, tests complets et audit indépendant.

Retour arrière : aucun changement de comportement actuel. Revert du patch ; ne
pas supprimer un registre de production pour obtenir un budget neuf.

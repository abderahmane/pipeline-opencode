# V2-L13 — contrôleur hôte et jetons par tentative (candidat)

**NO-GO production.** Ce complément de l'option A ne change ni `MAX_PARALLEL_REPOS=1`, ni les workflows, ni le Publish Gate, ni les services agents. Aucun paramètre d'environnement ne rend le nouveau contrôleur actif. L'adaptateur qui déploierait deux véritables pipelines/agents dans des frontières indépendantes n'est pas livré ni qualifié ; les recettes de ce patch sont synthétiques. Ne pas déduire de cette livraison que le V1 de production acquiert désormais des jetons globaux.

## Contrats

- `HostController.run` valide le plan, prépare un handle inerte, acquiert l'admission et la réservation du dépôt/IID, lie un `Gate` au **contexte du superviseur hôte**, impose une échéance et appelle l'adaptateur de confiance. Après arrêt prouvé, le run ne peut être soldé que si aucune tentative n'est active/en attente. Les appels `run`, `invoke`, `stop` de l'adaptateur doivent être bornés et couvrir aussi un lancement partiel. Une absence d'exception ou un code 0 ne vaut pas preuve d'arrêt.
- `Gate.run` réserve durablement avant d'appeler la primitive, tient compte du temps d'attente FIFO dans l'échéance, ne remet jamais deux autorisations sur la même tentative et passe le délai restant. L'adaptateur ne peut appeler la primitive qu'une fois. Une erreur de preuve de nettoyage devient un `SlotError`, non un `OSError` que le runner pourrait traiter comme un simple échec de commande. Le contrôleur devient non utilisable et la réservation reste active. Pas de TTL/remboursement automatique.
- `_run_ai` passe par ce gate **uniquement s'il est lié** par un superviseur ; sinon le chemin V1 reste identique. Les appels `run_task`, les retries/fallbacks, les audits ECC séquentiels et le message de commit, la génération du slug et `probe_model` partagent ce point. Le délai absolu de tâche est aussi pris en compte dans le chemin candidat. L'étiquette « tentative » désigne une invocation OpenCode, pas chaque requête HTTP interne ni chaque tentative fournisseur cachée ; aucune mesure de tokens/coût n'en découle.
- `run_candidate_pair` réserve les deux jetons via `Slots.request_pair` dans une transaction unique : soit deux, soit zéro, jamais une réservation partielle. Pas de dépassement du FIFO existant ; si le plafond est insuffisant, la paire est refusée sans fallback automatique. Les deux handles sont arrêtés avant le règlement ; le parent libère chaque jeton selon la preuve indépendante de ce handle. La recette `benchmarks.parity.ecc_docker` réserve également deux jetons dans son registre de recette isolé et exige les compteurs finaux `[0,0,0]` pour `smoke_passed`. Ce registre synthétique n'est pas une seconde autorité de production.
- V2-L14A reste le registre de **consommation cumulée** ; V2-L13 est un registre de **concurrence**. Une réservation d'origine est actuellement faite par le runner avant la porte de concurrence ; un refus de jeton peut donc laisser une réservation d'origine non réglée. Ce choix conservateur n'invente pas une dépense réelle et ne rembourse pas une attribution incertaine. La distinction attente/annulation avant dépense doit être traitée et auditée avant activation. Slug/probe sont couverts pour la concurrence, sans prétendre ajouter une attribution historique V2-L14A.

## Recette hôte sans Docker (témoins, non OpenCode)

Sur une VM Linux dédiée, root, cgroup v2 réel accessible en écriture, deux parents frais exclusifs et bornés, préparés selon `V2_L11A_BACKEND_DOCKER.md` et `benchmarks/parity/cgroup_fixture.py`. Ne jamais pointer vers la racine des cgroups, une slice de production, ou un groupe déjà utilisé. Aucun montage/chown automatique. Utiliser une sortie neuve, distincte du code et des groupes :

```bash
python -m benchmarks.parity.host_worker \
  --out /recette/host-fixture-neuve \
  --delegate-a "$SECURITY_DELEGATE" \
  --delegate-b "$REVIEW_DELEGATE"
```

Deux superviseurs hôtes de recette, deux demandes chacun, plafond de concurrence 1 (paramètre synthétique). Ils lancent uniquement un témoin Python fixe en attente sur un pipe ; vérification de résidence avant autorisation, `setsid`, observation du PID et de sa résidence par le parent ; arrêt par `cgroup.kill`, attente de `populated 0`, suppression du sous-groupe et vérification du parent vide. Aucun code de dépôt arbitraire exécuté, aucun réseau ou secret. Le test d'attache positif et la preuve de nettoyage réelle exigent la VM ; un refus de précontrôle n'est pas un succès. Même un résultat `fixture_passed: true` ne qualifie pas le lancement de deux pipelines V1. Les tests de transport OpenCode utilisent des doubles, pas le véritable binaire.

## Recette Docker des audits

La procédure précédente `python -m benchmarks.parity.ecc_docker ...` reste applicable, avec deux groupes neufs. Le rapport ajoute `global_slots` ; une incertitude de nettoyage préserve le jeton et empêche le succès. Registre privé situé hors des volumes des agents. Garder les réservations, journaux et fichiers en cas d'incident, ne pas recréer le registre pour contourner un blocage.

## Restant avant tout lancement effectif multi-dépôts

1. Adaptateur concret de deux pipelines V1, attache avant exécution et contrôle des descendants sur la VM, avec séparation des services agents, états, caches, montages, réseaux et cgroups. Les contextes Python ne sont pas propagés entre processus ; il faut un transport hôte authentifié ou une architecture équivalente sans exposer le registre à l'agent, avec attachement de la preuve à chaque tentative. Aucun transport inter-processus de production n'est activé par ce patch.
2. Workflow n8n de dispatch, identité réelle du tracker, corrections dont le parent reste `to_test`, admission et budgets observés puis approuvés, limites fournisseur effectivement observées et décision sur les requêtes internes du fournisseur.
3. Qualification V2-L10A/L11A sur la VM, CI complète et audit indépendant. Mesures 13.3 uniquement après approbation des seuils, avec relecture n8n ; aucun gain chiffré annoncé.
4. Retour arrière par revert du commit, sans supprimer/réinitialiser les registres ou solder une réservation non vérifiée.


## CORR-G — rapprochement opérateur

Les deux contrôleurs conservent un run non qualifié même après arrêt vérifié.
`Slots.active_inventory()` et `reconciliation_log()` permettent de consulter les
réservations et le journal. `Slots.reconcile_run` exige une action opérateur
explicite (auteur, motif) et un vérificateur hôte indépendant qui révoque toutes
les capacités de lancement et prouve la fin du superviseur et de ses descendants.
Le règlement des tickets actifs et l'annulation des tickets en attente sont
atomiques et journalisés ; l'identité du run n'est jamais réutilisable. Aucun
lanceur réel ni preuve cgroup positive n'est ajouté. Ne jamais passer une lambda
`True` en exploitation ; les callbacks de tests sont uniquement des doubles.

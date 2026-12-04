# V2-L11A — Superviseur candidat et primitive worker V1

Statut : code candidat, non raccordé à `run_ecc_checks`, non qualifié. Le
réglage `ECC_PARALLEL_AUDITS=true` continue à être refusé. Aucun CLI de
lancement, aucun backend Docker/OpenCode enregistré. La recette V2-L10A et
l'approbation des seuils restent des prérequis de l'exécution qualifiante.

## Contrats

`ecc_parallel_supervisor.run_candidate_pair` reçoit le backend de confiance,
le budget de la tâche et l'échéance absolue du run. Le backend prépare deux
copies privées de la même photo Git, sans démarrer de processus. Il doit
prouver par le système d'exploitation le montage en lecture seule (incluant
le contenu, l'index Git et les montages imbriqués), l'absence d'accès au
workspace mutable, aux registres et aux secrets du parent, l'identité de la
photo, l'isolation des deux superviseurs et l'arrêt intégral des descendants.
Il ne peut pas déduire ces preuves de stdout, d'un verdict ou d'un simple
retour 0. Les méthodes `start`, `collect` et `stop` ont un contrat temporel
borné ; ce module ne garantit pas la préemption d'un backend qui ne le
respecte pas. Le backend concret reste à implémenter et à qualifier.

Le parent réserve les deux tentatives dans le registre racine existant avant
le premier lancement. Il exige une observation `log` complète et la même
issue courante que le `TaskBudget`, ainsi qu'un registre du run ouvert. Les
jobs sont distincts, avec un identifiant unique, le modèle et le prompt ECC
historiques. Une seule tentative par audit (défaut ECC historique), aucun
fallback ni retry caché. Les deux démarrent avant toute collecte. Le délai
absolu commun est le minimum de l'échéance du run, du budget de tâche et du
plafond ECC. Les arrêts sont demandés même après un lancement partiel, avec
un délai de nettoyage commun de dix secondes ; ce plafond est un choix
candidat, pas une mesure de la durée réelle de nettoyage.

Le parent seul règle les réservations à partir des observations cohérentes
et enregistre les durées dans `Ledger` et `TaskBudget`. Une tentative de
lancement incertaine ou un reçu absent conserve sa réservation. Une
réservation d'une tentative dont le lancement n'a jamais été demandé est
réglée à zéro. Le résultat qualité ignoré après FAIL sécurité reste compté.
Les sommes des durées et le temps mural ne sont pas interchangeables. Les
plafonds restent en mode observation, non appliqués en production. Pas de
second registre ni d'invention de coût ou de jetons.

La photo finale n'est prise qu'après confirmation d'arrêt par le backend.
Une différence appelle la restauration existante, et invalide les deux
verdicts même si cette restauration réussit. Sans preuve d'arrêt, aucune
restauration n'est tentée. Le réducteur ECC existant conserve D9. Plusieurs
lignes PASS sont non concluantes (code synthétique 125 pour la décision,
non pour la comptabilité). Un FAIL explicite garde sa priorité historique,
même si le texte contient aussi PASS. Il n'y a pas de fallback séquentiel
implicite, ni de génération de message de commit par ce chemin.

`ecc_parallel_worker.observe_v1_attempt` est une primitive pour le futur
backend : le vrai `run_task` V1 est appelé avec une seule tentative, le
modèle et le prompt de la requête, sans fallback, avec un timeout arrondi
vers le bas et le callback de tentative. Elle refuse un contexte comptable
hérité, le service agent distant, l'opt-out cgroup, un montage du dépôt ou
`.git` en écriture et un délai insuffisant. Ces contrôles sont seulement une
seconde barrière. Le `WorkerObservation` n'est PAS un `AuditReceipt` : aucune
preuve de confinement n'est produite par le worker. Le backend devra joindre
les preuves indépendantes et garantir qu'aucune tentative n'est cachée.

## Recette restante

- Éprouver V2-L10A avec Docker/cgroup et le faux fournisseur, puis construire
  l'adaptateur backend des deux audits (copies réellement en lecture seule,
  identité de montage, preuve de fin de processus, canal des observations
  inaccessible au code audité, nettoyage et délais imposés par le parent).
- Exécuter les mutations adversariales dans ce confinement ; vérifier le
  nombre d'appels du faux fournisseur et les règlements du registre.
- Approuver le corpus et les seuils, mesurer la référence séquentielle puis
  les répétitions appariées. Aucun gain n'est établi par les tests locaux.
- Ne pas activer en production ou modifier le protocole agent 3 avant audit
  et décision humaine. Retour arrière : conserver le séquentiel et revert.

# V2-L13.1 / V2-L13.2 — socle candidat, NO-GO production

## Règle opérateur

L'accord porte sur le développement de l'option A (processus par dépôt), pas sur son activation. Le lanceur actuel, les groupes de concurrence GitHub, Compose, n8n, PA et le Publish Gate restent inchangés. `MAX_PARALLEL_REPOS=1` demeure obligatoire dans `Config`; toute autre valeur est rejetée. `SCOPED_ISSUE_RECOVERY=false` par défaut. Le nouveau mode de récupération est opt-in, réservé à GitLab avec `REPO_SCOPE_SKIP=true` et exactement un dépôt, pour un propriétaire exclusif de ce dépôt. Ne pas l'activer sur des lanceurs concurrents non coordonnés.

## Correction de la récupération et des notifications

`repo_scope.owns` exige une issue ouverte, IID entier positif, un unique label de dépôt exact et un seul statut. `_recover_orphaned_tasks` filtre avant lecture détaillée, déduplique les IID et relit chaque issue locale juste avant la mutation (statut, dépôt, IID, horodatage avec fuseau strictement antérieur au cutoff). Une donnée absente ou ambiguë est ignorée sans mutation. La sélection des TODO filtre avant les contrôles d'auteur et leurs notifications; une cible indisponible ne génère pas d'alerte dans ce mode. Les erreurs du chemin historique sont conservées dans le mode par défaut, dont le test de caractérisation n'a pas été modifié. GET puis PUT ne constitue pas un CAS distant; le propriétaire exclusif et la relecture avant l'IA restent des prérequis.

## 13.1 — Préparation et admission

`multi_repo.Worker`, `validate_layout` et `Coordinator.claim` constituent le socle hôte, pas un lanceur de production. Refus des répertoires DATA/STATE/cache/registre identiques, imbriqués, non canoniques, symlinks ou identités inode identiques, des identités d'agent et réseau répétées et des parents cgroup imbriqués. Les noms seuls ne prouvent pas l'isolation des montages, des réseaux ou des services.

Le coordinateur vérifie une seule issue/un seul dépôt, la provenance, le contrat V2-L12, l'absence de milestone et de WIP `in_progress` ou `to_test`, y compris pour les issues legacy. Il relit l'admission après réservation atomique du dépôt. Une ambiguïté WIP est bloquante. Le refus après réservation libère uniquement une réservation non remise à un worker. Le registre est supposé attaché à un tracker/projet fixe, sur un hôte de confiance. Le contrôle d'identité de l'instance GitLab réelle, de la complétude de pagination et le cas des corrections n8n dont la racine est encore `to_test` restent à qualifier; ne pas inventer une exception à la politique WIP.

Diagnostic statique : `python -m scripts.multi_repo_launch manifeste.json`. Le JSON contient `registry` (chemin absolu d'un répertoire existant) et `workers` (1 ou 2 objets `repo`, `data`, `state`, `cache`, `agent_endpoint`, `network`, `cgroup`). Les chemins doivent être absolus et déjà provisionnés. Ne pas mettre de secret dans ce manifeste. Le diagnostic renvoie `production_ready: false`, même si le plan statique est valide. `--execute` est explicitement refusé.

## 13.2 — Jetons globaux

`parallel_slots.Slots` fournit un registre distinct du budget cumulé V2-L14A (concurrence, non consommation). SQLite de la bibliothèque standard, transactions `BEGIN IMMEDIATE`, contraintes uniques par dépôt et IID actifs, politique fixée au bootstrap, bootstrap explicite (`initialize`) et pas de recréation automatique du registre manquant. Stockage privé 0700, fichier 0600, un hôte/disque local de confiance uniquement, interdit aux agents. Aucun partage NFS/distribué n'est qualifié. Ne jamais supprimer/réinitialiser le registre pour débloquer un run.

`claim(Lease)` réserve un run (1 par défaut, plafond expérimental 2). `request(Attempt)` accorde au plus le nombre configuré de tentatives (défaut 1, plafond technique candidat 32), file FIFO bornée à 256, retour `queued`/`deferred` sans attente active; seul un nouveau `granted` autorise l'action. Les identifiants consommés restent mémorisés, aucun rejeu ne redonne l'autorisation. `cancel_queued` annule uniquement une attente non lancée. `finish_attempt` et `finish_run` exigent un vérificateur de terminaison de confiance côté hôte, non un reçu de worker; pas de TTL ni remboursement implicite au crash. Le contrôleur doit fournir des délais bornés à ces callbacks; ne pas bloquer/rentrer dans le registre depuis un callback. Le stockage croît avec les identifiants terminaux; politique de rétention auditée à définir avant exploitation.

Les API de réservation ne sont PAS branchées sur `run_task`, les audits, retries ou fallbacks de production. Il manque le contrôleur de lancement qui réserve avant chaque tentative, et le vérificateur réel d'arrêt cgroup/agent. Une valeur `True` dans les tests n'est pas une preuve de terminaison en production. Aucun worker ou fournisseur IA réel lancé par ce socle.

## Suite et retour arrière

Avant raccordement réel : obtenir le workflow de déclenchement, qualifier V2-L10A et V2-L11A sur Docker, prouver la séparation des montages/réseaux/cgroups/services/caches, qualifier le registre local et le plafond fournisseur, résoudre l'identité des issues de correction, contrôler toutes les voies d'entrée y compris reprise humaine, intégrer les jetons avant toute tentative effective avec V2-L14A, et faire la recette 13.3 après approbation des seuils. Les valeurs de test ne constituent pas des seuils fournisseur. Garder la production séquentielle. Pour revenir à la référence : revert Git, conserver les journaux éventuels et ne pas rembourser des réservations incertaines.

**Complément ultérieur :** voir `V2_L13_CONTROLEUR_HOTE.md` pour le contrôleur et les points de raccordement candidats. Le lancement de production reste interdit.

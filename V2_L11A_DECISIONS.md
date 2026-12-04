# V2-L11A — Décision parallèle candidate, non exécutable en production

Le chemin séquentiel appelle toujours `_guarded_ai_call` dans le même ordre et
avec les mêmes paramètres. Les blocs d'évaluation sécurité et relecture ont
été extraits de `ecc.run_ecc_checks`, sans modifier leurs règles. La couche
`ecc_parallel.reduce_parallel_results` réutilise ces deux blocs et applique D9 :
si la sécurité bloque, ignorer le verdict de relecture. Les deux dépenses devront
néanmoins être comptabilisées lors d'une future intégration.

Les sorties sont des données non fiables. `AuditEvidence` est exclusivement
une enveloppe créée par le futur superviseur de confiance. Les booléens de
preuve ne sont PAS des valeurs à lire dans la sortie de l'agent. L'identité de
photo contient l'arbre Git, HEAD et la référence ; les deux résultats et la
photo finale doivent coïncider. Mutation, preuve de lecture seule absente,
processus non arrêté ou photo périmée invalident **les deux** verdicts, même
si la mutation a été restaurée. Aucun message de commit ne peut être obtenu
au moyen du réducteur seul. Le parseur historique donne toujours priorité à un
FAIL explicite en cas de verdicts contradictoires. La règle stricte d'un verdict
unique reste à examiner dans le futur exécuteur, sans transformer un FAIL en PASS.

`ECC_PARALLEL_AUDITS=false` est la valeur par défaut. `true` est refusé par
Config : le contrat `AuditExecutor` ne dispose pas encore d'un exécuteur réel
qualifié. Aucun fallback silencieux en mode supposé parallèle, aucun nouveau
registre de budget, aucune modification du service agent (protocole 3).

Le test de deux superviseurs fait tourner le véritable `procgroup` dans deux
processus Python indépendants, sur des commandes de fixture inoffensives (pas
OpenCode). Il constate qu'un timeout et le nettoyage d'un descendant setsid
du premier n'interrompent pas le second. Ce résultat ne prouve ni le montage
lecture seule des agents, ni la délégation ou le nettoyage cgroup réel, ni
l'absence d'interférence pour toutes les formes de descendants.

Avant le raccordement réel :
- Qualifier V2-L10A sur le VPS dédié avec le faux fournisseur et les cgroups.
- Approuver les seuils et mesurer la référence séquentielle.
- Construire l'exécuteur isolé par processus, avec lecture seule vérifiée,
  délais absolus, arrêt des deux processus et preuve de zéro survivant.
- Transférer les réservations/règlements au registre racine autoritatif et
  compter chaque tentative dans le registre du run sans doublon ; ne jamais
  recopier `RootLedger` du prototype. Le temps mural et la somme des durées
  des appels restent distincts.
- Raccorder le réducteur, tester les mutations réelles et la restauration,
  puis mesurer le corpus apparié. Ne jamais activer sur simple succès des tests
  du réducteur.

Retour arrière : conserver le mode séquentiel et revenir au commit précédent.

# V2-L14A — Rapprochement historique (lecture seule)

L'ancien historique `.pipeline-history.jsonl` ne contient pas les événements
individuels du registre : `ai.by_action` agrège plusieurs types de corrections
sous `fix`, les durées sont arrondies, le registre peut être tronqué, et le
fichier JSONL est compactable / best-effort. Un run tué peut ne pas avoir de
résumé final. Ce rapprochement ne constitue donc jamais un budget initial,
même si toutes les lignes disponibles sont cohérentes ou si le fichier est vide.

Procédure sur un superviseur arrêté, avec sauvegardes locales en lecture seule :

1. Sauvegarder tous les historiques disponibles par instance GitLab et projet
   d'issues, ainsi que le registre origin existant (y compris les réservations
   pendantes). Ne pas fusionner des historiques de projets différents ; leur
   périmètre est déclaré par l'opérateur, absent du format historique.
2. Identifier l'issue racine et toutes les corrections connues dans GitLab.
   Avec la configuration habituelle de ce projet et un jeton de lecture,
   exécuter par exemple :

   ```sh
   python -m opencode_pipeline.origin_history --root 1 --member 2 --member 3 \
      --history /archives/worker-a.jsonl --history /archives/worker-b.jsonl \
      --ledger /registre-existant > rapprochement.json
   ```

   Les IIDs sont des exemples ; les deux fichiers doivent appartenir au même
   projet d'issues. `--ledger` est facultatif et désigne le répertoire du registre,
   pas le fichier. Le CLI lit les issues et leur provenance via le client GitLab
   existant ; il ne modifie aucune issue et ne lance aucun agent.
3. Examiner les empreintes, les membres vérifiés, les runs dédupliqués, les
   agrégats observés et les lacunes. Une archive de récupération ne compte pas
   comme une seconde tentative. Un run multi-issues n'est pas imputé au hasard.
   Deux résumés contradictoires pour un run sont exclus. Les observations modernes
   peuvent être rapprochées du nombre de réservations/règlements du magasin ;
   elles ne sont jamais ajoutées une seconde fois. Les résultats ne sont ni des
   coûts ni une preuve d'exhaustivité. `observed_retries` n'est pas l'équivalent
   du plafond de reprises techniques cumulées.
4. Ne jamais appeler `Store.enroll` à partir de ce rapport. Si le registre a été
   perdu, restaurer une sauvegarde complète attestée après revue humaine, ou
   maintenir la racine non qualifiée. Le rapport ne crée ni ne réinitialise le
   magasin, n'annule aucune réservation et ne remplace pas les preuves manquantes.

L'inscription à zéro est réservée aux vraies nouvelles racines attestées. La
reconstitution exacte des anciennes consommations par catégorie et toute remise
à zéro exigent des preuves supplémentaires et une procédure approuvée. Mode
`off` par défaut inchangé ; `enforce` reste refusé.

# R12.2.1 — correctif des anomalies du LIVE #10 (2026-12-10)

Base : P0-P1-vers-qualification-finale (arbre de référence 1ff970a3dc2f20101a92fbf71c666c1534b968e3). V1 inchangée. PILOT_ONLY maintenu, aucune qualification Docker/LIVE ajoutée.

## TDD

Le workflow natif utilise `ECC_TDD_MODE=red-green` par défaut. Si TDD est activé, un test nouveau doit réellement échouer sur la base verte, puis être conservé octet pour octet jusqu'au candidat final. Une suite RED déjà verte, un échec étranger au test ajouté, une erreur de collecte connue ou un REFACTOR non démontré bloquent. Les tests Jest ajoutés doivent apparaître dans les suites PASS lors du retour au vert. L'observation d'un échec ne démontre pas à elle seule la pertinence sémantique du test ; les revues restent nécessaires. La preuve Jest n'est pas une preuve universelle pour tous les runners npm.

`ECC_TDD_MODE=characterization` est une sélection explicite pour une tâche de couverture du comportement existant. Le nouveau test doit être vert sur la base sans modification du code métier. Le contrôleur n'appelle pas le développeur dans ce mode, et n'invente ni RED ni REFACTOR. Une demande de création de helper doit être clarifiée avant ce mode. `ECC_USE_TDD_WORKFLOW=false` désactive explicitement le TDD. Le mode historique de qualification non natif conserve son contrat ; ne pas l'utiliser comme preuve du cycle TDD natif.

## Plan et revues

Le planificateur simple retourne `PLAN_READY` sur une ligne dédiée ou `DECISION_REQUIRED` en présence d'une réelle ambiguïté. Absence de plan valide/confirmation encore attendue : blocage. Le même plan et la liste de tests figés sont transmis aux phases suivantes. Les findings explicites HIGH/CRITICAL (sécurité ou code) et MEDIUM (code) déclenchent une correction bornée, même si le rapport porte `VERDICT: PASS`. Les tests existants et RED restent immuables ; des tests complémentaires peuvent être ajoutés. Les corrections sont retestées et réauditées. Les revues activées mais non concluantes bloquent avec `ECC_REVIEWS_FAIL_CLOSED=true` (défaut du workflow). Les remarques basses restent consultatives. Les limites de correction déjà configurées restent applicables.

## Observations

Les audits review/security sont lancés en parallèle par défaut (désactivation possible via `ECC_PARALLEL_AUDITS=false`). Le rapport expose les intervalles des tâches d'audit, leurs slots et les modèles réellement utilisés dans les sessions réussies. Un chevauchement des tâches ne prouve pas que le fournisseur exécute les inférences simultanément. Les journaux des générations sont ordonnés et étiquetés par phase. Le résumé expose les observations des hooks natifs, les empreintes et compteurs disponibles et l'identité des tests figés. OBSERVED signifie observation des hooks, non qualification indépendante. Un événement absent n'est jamais transformé en PASS.

Les fournisseurs restent explicitement configurés par l'opérateur (`ECC_AGENT_MODELS`, `ECC_MODEL_REVIEW`, `ECC_MODEL_SECURITY`, etc.). Aucun fournisseur payant n'est activé automatiquement. Une validation réelle avec deux fournisseurs distincts est nécessaire.

## Rejouer le test

Utiliser une nouvelle issue de démo demandant un comportement qui manque réellement, avec un test ciblé et une base verte ; ne pas relancer l'issue #10 simplement pour obtenir un RED. Vérifier les phases TDD_RED / TDD_GREEN / TDD_REFACTOR, `tdd_status=RED_GREEN_REFACTOR_OBSERVED`, les audits et la MR. Une tâche de caractérisation peut utiliser le mode dédié et doit annoncer CHARACTERIZATION_GREEN. Ne pas fusionner automatiquement les MR et ne pas lever PILOT_ONLY.

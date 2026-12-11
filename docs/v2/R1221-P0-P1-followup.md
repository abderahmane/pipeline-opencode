# R12.2.1 V2 — complément P0/P1

Base : `opencode-R12.2.1-v2-P0-P1-completion.patch` déjà appliqué.
Mode PILOT_ONLY inchangé. Aucun changement V1, aucun assouplissement de l'isolation.

- Reprise : une issue avec branche déjà publiée reprend par défaut sans agent de développement, y compris si son numéro est explicitement fourni. Une MR ouverte peut être retravaillée seulement avec `V2_REWORK_EXISTING=true` et un numéro d'issue explicite. Remettre cette variable à `false` après un retravail volontaire. Les branches orphelines restent des reprises. Les conflits Git bloquent ; pas de résolution silencieuse ni de push forcé destructif. Une interruption avant toute persistance distante reste non récupérable par ce mécanisme.
- TDD : `ECC_TDD_REQUIRED=true` impose RED observé, GREEN observé, puis refactor contrôlé et retest (ou absence explicite de changement). Un cycle incomplet n'autorise pas la publication. Cette option exige l'exécution native automatique, TDD et refactor actifs. Elle est désactivée par défaut pour conserver la compatibilité des usages existants. Une reprise d'un commit déjà publié ne lance pas un nouveau cycle IA.
- ECC : `ECC_NATIVE_COMMANDS=all` demande toutes les commandes enregistrées ; leurs résultats sont consultatifs dans les sessions de lecture seule, hors phases de modification explicitement contrôlées. Cela ne garantit pas une parité de tous les effets de bord des commandes de V1. Les profils et exclusions de hooks existants restent inchangés.
- Fournisseurs et audits parallèles : conserver les paramètres par rôle et l'activation explicite des audits parallèles. Aucun nouveau secret requis pour une reprise sans inférence.

Qualification : les tests de ce complément utilisent Git et unittest locaux avec transport modèle, forge et Docker simulés. Une qualification Docker et des fournisseurs réels reste nécessaire ; ce document ne constitue pas une preuve de production.

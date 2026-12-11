# R12.2.1 — LIVE #157 : contrôle ECC et critères

Base : `opencode-R12.2.1-v2-correctifs-LIVE-TDD-ECC.patch`.
Le cycle RED → GREEN → REFACTOR et les contrôles des tests gelés restent en place.

- Les revues utilisent des en-têtes `[MEDIUM] [IN_SCOPE] [ADVISORY]`, etc. Un
  MEDIUM consultatif n'est pas un refus implicite. Seules les corrections
  explicitement classées dans le périmètre peuvent être proposées automatiquement.
  Tout verdict FAIL, défaut HIGH/CRITICAL explicite ou MEDIUM explicitement
  bloquant continue de bloquer s'il n'est pas résolu. Un verdict manquant reste
  bloquant lorsque `ECC_REVIEWS_FAIL_CLOSED=true`.
- Le garde de correction compare le candidat testé avec la base originale et
  le candidat proposé. Il refuse l'élargissement des zones modifiées, les nouveaux
  fichiers métier, les suppressions et la modification des tests existants ou
  gelés ; les nouveaux fichiers de tests restent soumis à l'admission normale.
  Cette règle conservatrice ne démontre pas une équivalence sémantique ; toute
  correction plus large requiert une nouvelle autorisation/tâche. Une correction
  consultative refusée ne détruit pas le candidat testé. Une correction bloquante
  refusée empêche la publication.
- AgentShield est exécuté hors ligne sur chaque candidat testé avant la décision
  finale de revue, avec verdict et compteurs critiques/élevés. Lorsqu'il est activé,
  absence de résultat, critique ou élevé bloquent la publication.
- Les critères de processus explicitement reconnus (cycle TDD, réussite de la
  suite complète, exécution des revues ECC et AgentShield) sont jugés par le
  contrôleur sur ses observations. Les autres sont évalués par ECC en lots de
  quatre, avec preuves courtes. Un verdict incomplet est bloquant. Un critère
  `unmet` doit être corrigé ou bloquer ; `unverifiable` reste visible et bloque
  si `ACCEPTANCE_STRICT=true`, conformément à la distinction V1. Les critères
  reconnus comme critères de processus exigent une preuve même en mode non strict.
- Le journal imprime des champs de résultat courts (dont motif et statut TDD)
  et limite la longueur des lignes affichées. Le JSON complet reste dans
  l'artefact de synthèse. Les rapports continuent d'être filtrés avant publication.
- Le rédacteur RED est invité à préférer les fixtures déterministes aux délais
  réels. Aucun test gelé n'est réécrit rétroactivement.

PILOT_ONLY, `production_ready=false`, V1 inchangée. L'essai #157 n'a pas publié
son candidat. Il doit être relancé après correction sur le dépôt réel ; ne pas
prétendre que les 21 tests de l'ancien candidat prouvent la publication ou le
résultat du nouveau candidat. La qualification multi-fournisseurs et Docker
reste distincte des tests locaux.

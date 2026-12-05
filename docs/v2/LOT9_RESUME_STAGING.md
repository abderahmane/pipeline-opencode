# L9 — checkpoint local et préparation du worktree

Cette livraison est une étape de développement, non une qualification. V1,
PILOT_ONLY et les autorisations existantes ne changent pas. Aucun appel Docker
réel, scanner réel ou fournisseur réel n'a été effectué lors du développement.

* `v2_qualify` enregistre des tentatives distinctes, une empreinte de contenu
  de toute la base locale (hors caches et Git), le digest image, le profil
  seccomp effectif, et une empreinte de champs d'identité du moteur Docker.
  L'identité est revue avant et après chaque nouvelle étape. Reprise via
  `--resume --confirm-cleanup` avec les mêmes paramètres. L'opérateur doit
  avoir vérifié l'absence de ressources orphelines; aucune suppression
  automatique d'une autre campagne. Un résultat PASS est réutilisé seulement
  avec son reçu et inventaire exacts; une VIOLATION reste bloquante; une
  tentative interrompue ou INCONCLUSIVE reste conservée. Un rapport incomplet
  contenant une VIOLATION détectable exige une revue. Reprise locale seulement;
  aucune réutilisation inter-version/inter-hôte n'est annoncée. Les empreintes
  détectent la corruption, ne signent pas la provenance face à un hôte hostile.
* `v2_staging.prepare_worktree` prépare une archive en mémoire, scanne ses
  octets sous noms neutres via un binaire Gitleaks explicitement épinglé,
  refuse tout verdict absent/ambigu et ne retourne les octets que si PASS.
  `scan_archive` peut également être utilisé sur un export validé. Les blobs
  de plus de 8 Mio sont refusés. La configuration est hors des blobs, sans
  exception locale; seuls les comptages et empreintes sont rapportés.
  Un PASS ne prouve pas l'absence de tous les secrets. La vivacité et la
  couverture du scanner réel restent à observer. Le chemin de lancement
  OpenCode n'est pas encore raccordé à cette API pour les dépôts réels.
* L'inventaire L16 exige quatre catégories de preuves supplémentaires, toujours
  non vérifiées: attestation confinement, manifeste de campagne, acquisition
  indépendante des sessions, preuve cgroup. Il ne peut pas autoriser une
  promotion.

Restent ouverts: audit indépendant des sessions, totalité des canaris et
contrôles réseau/cgroup, qualité Ruff/mypy, preuve de l'image et scan de ses
couches, admission réelle et raccordements L10/L11/L13, qualification globale
sur Linux natif, audit Claude. Ne pas lancer une qualification finale avec ce
seul patch. Les rapports restent `qualified: false`, `production_ready: false`.

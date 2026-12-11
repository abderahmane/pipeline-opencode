# R12.2.1 — Périmètre fonctionnel et suite de qualification LIVE

Référence opérateur vérifiée : commit `9837b66596765c7976ed79d8770abbc9bb435eb2`,
arbre `c1f6d58abd2d967230778a231b470e258f80a43e` (export Git réel). Le rapport
LIVE #157 confirme la MR !35 et le TDD complet, mais relève une modification
indirecte du contrat PATCH à travers un helper partagé avec DELETE.

## Nouveau garde avant COMMIT

Le pipeline Actions natif avec ECC activé exige une revue fonctionnelle en
lecture seule, distincte de la relecture générale, après les dernières
corrections et les derniers tests. La référence et le candidat sont issus des
archives contrôlées par l'hôte. Les contenus complets des fichiers changés,
l'issue et ses critères sont transmis à cette session. Les fichiers inchangés
restent consultables. Un helper partagé ne justifie pas un changement de
contrat d'un appelant hors tâche. Les verdicts contradictoires, incomplets,
non liés au candidat final ou sans appel réussi ne permettent pas de commiter.
La preuve inclut les empreintes de la référence, du candidat et des données
comparées. Les contrôles TDD, confidentialité, AgentShield et sécurité restent
en place. Un refus de périmètre n'autorise pas automatiquement une correction.

**Limite volontaire :** ce contrôle est une revue différentielle par IA, et
non une preuve mathématique ou un test exhaustif d'équivalence sémantique. Les
contrats critiques nécessitent des tests explicites sur les cas limites et une
revue humaine. La comparaison complète est bornée à 24 000 octets (JSON UTF-8,
issue et critères compris) ; les modifications binaires ou dépassant cette
limite bloquent au lieu d'être tronquées. Pour le moment, scinder une grosse
tâche en changements bornés ; ne pas désactiver le garde pour la qualifier.
La session supplémentaire utilise le budget `V2_REVIEW_CALLS` / `V2_REVIEW_SECONDS`.

Motifs : `semantic-scope-out-of-scope`, `semantic-scope-inconclusive`,
`semantic-scope-evidence-unavailable`, `semantic-scope-proof-missing`.
Un blocage inconclusif peut conserver le candidat avec checkpoint si les autres
conditions de reprise sont satisfaites. Un changement hors tâche réel nécessite
une décision ou correction, pas une reprise inchangée.

## Inventaire

`new_files` conserve sa signification historique de chemins planifiés ;
`planned_new_files` la rend explicite. `actual_file_inventory` distingue
`added`, `modified`, `removed`, `added_tests` à partir des manifestes vérifiés
après les tests. `actual_new_files` reprend les ajouts réels. Les noms sont
soumis à un contrôle de confidentialité avant transmission. En cas d'échec de
ce contrôle, `file_inventory_status=UNAVAILABLE` ; aucune liste n'est inventée.
Les rapports d'audit sont liés à `tested_candidate_sha256`.

## Qualification à effectuer après push

1. Attendre `qualification-v2-final` (déclenchement automatique du workflow
   modifié) : régression, Docker Python, Docker Node. Vérifier les trois artefacts.
2. Ne pas relancer #157, déjà publié. Créer une nouvelle issue de petite taille
   sur le dépôt de démonstration. Par exemple, si `GET /api/todos/:id` est encore
   absent, demander son ajout (200 avec l'objet, 404 si absent, 400 si invalide),
   avec préservation explicite des comportements des autres routes, notamment
   PATCH. Aucun changement de dépendances, aucun test existant modifié. Cycle
   TDD strict, tests déterministes, ECC et AgentShield, résumé français.
3. Pour le scénario multifournisseurs, conserver `MODEL_DEV=opencode/big-pickle`
   et `ECC_MODEL_REVIEW=opencode/big-pickle`. Configurer `ECC_MODEL_SECURITY`
   avec un identifiant `openrouter/<modèle effectivement disponible et autorisé>`
   et le secret `OPENROUTER_API_KEY` (ne pas transmettre sa valeur). Vérifier
   `ECC_AGENT_MODELS` : si `security-reviewer` est défini, cette entrée prime sur
   `ECC_MODEL_SECURITY`. Garder `ECC_PARALLEL_AUDITS=true` et les gates actifs.
   La disponibilité, le prix et les limites du modèle doivent être vérifiés
   auprès du fournisseur avant autorisation ; aucune promesse de gratuité.
4. Lancer `pipeline-v2` sur `opecode-v2`, issue nouvelle `status::todo`,
   `sonde=false`, `dry_run=false`, `qualify_only=false`, `publish=true`,
   `batch=false`, `checkpoint=true`, `resume_run_id` vide,
   `resume_run_attempt=1`, `feedback=true`, avec `V2_CHECKPOINT_KEY` configuré.
   Ce test autorise des appels IA et une MR brouillon.
5. Télécharger le résumé JSON de ce run et vérifier sa cohérence :

```bash
python -m scripts.v2_verify_live_scope \
  --summary ../Downloads/pipeline-v2-summary.json \
  --engine-tree "$(git rev-parse 'HEAD^{tree}')" \
  --require-multifournisseur
```

Le vérificateur exige les deux audits finaux du même candidat, réussis,
non bloquants et avec chevauchement des tâches du contrôleur ; il ne présume
pas que deux modèles d'un même fournisseur sont deux fournisseurs. Ce contrôle
ne prouve pas des instants d'inférence simultanés ni l'authenticité d'un JSON
arbitraire : utiliser les artefacts téléchargés directement de GitHub Actions.

## Reprise LIVE

Si une vraie exécution se bloque à un gate éligible après GREEN et REFACTOR,
avec `acceptance_checkpoint_saved=true`, conserver l'artefact chiffré et le
résumé. Ne pas changer l'issue, le commit cible ou les sources du candidat.
Remettre le statut opérateur à TODO si nécessaire et relancer la même issue
avec `checkpoint=true`, `resume_run_id` correspondant à ce run et la tentative
exacte ; les autres paramètres, dont le secret, restent identiques. Ne pas
provoquer artificiellement un échec ou désactiver les protections pour produire
une preuve. Si le run réussit du premier coup, aucune reprise n'est démontrée.

```bash
python -m scripts.v2_verify_acceptance_resume \
  --blocked ../Downloads/blocked-summary.json \
  --resumed ../Downloads/resumed-summary.json \
  --engine-tree "$(git rev-parse 'HEAD^{tree}')" \
  --require-multifournisseur
```

Les nouveaux rapports de reprise exigent également le garde fonctionnel et
la liaison du candidat testé au checkpoint. Les anciens rapports restent
évalués selon leur ancien schéma. Pas de qualification ni promotion de
production automatique : `PILOT_ONLY` demeure.

# R12.2.1 — Contrôle fonctionnel segmenté (pilote)

Référence de départ : `de88d021707d6e2881d38a874bc55204368db83b`, arbre
`20241fbc31baca09bc752af778bf51d5dc6952bc`. Aucun changement V1 ou de droits
Docker. Les revues restent en lecture seule et `PILOT_ONLY` demeure obligatoire.

## Contrôles indépendants du modèle

Le contrôleur compare les archives de référence et du candidat testé, refuse les
suppressions et modifications des fichiers de tests/entrées protégées ou modes
existants, et calcule les SHA256, tailles et modes avant/après des fichiers modifiés.
Il reconstruit les fichiers complets à partir de chaque fragment et vérifie leur
couverture octet par octet. Le contrôleur recalcule le plan et le contrat de tâche
avant le commit. Les tests RED gelés et la suite originale restent obligatoires
selon le mode TDD déjà configuré. Une preuve de modèle ne peut remplacer ces
contrôles.

Pour une tâche strictement additive (nouvelle route, nouvelle fonction, etc.),
placer **sur sa propre ligne dans le Prompt de l'issue**, avant le premier run :

```text
V2_SCOPE_POLICY: ADDITIVE_ONLY
```

Ce mode supplémentaire refuse toute suppression/remplacement de ligne existante
et tout changement d'ordre des lignes originales. Une ligne est comparée octet
pour octet, fins de ligne comprises. L'ajout de nouvelles lignes et de fichiers
reste possible. Sans cette déclaration, `DIFFERENTIAL` s'applique, ce qui permet
les modifications légitimes (correctifs, refactorisations). La déclaration ne
donne aucun droit supplémentaire. Ne jamais changer une issue déjà liée à un
checkpoint pour activer cette politique.

**Limite importante :** préserver les lignes et les tests ne prouve pas
l'équivalence fonctionnelle ; une insertion peut affecter une fonction existante
ou un état partagé. Le modèle examine encore les effets sémantiques. Ses citations
littérales sont vérifiées, mais leur interprétation n'est pas une preuve formelle.

## Preuves segmentées et protocoles

- Jusqu'à 8 paquets de 24 000 octets JSON chacun, couverture intégrale des fichiers
  changés avant/après, y compris un fichier individuel dépassant l'ancien plafond.
  Les offsets sont mesurés en octets UTF-8 ; l'ordre, les fins de ligne et les
  caractères Unicode sont conservés. La taille effective des sources admissibles
  est moindre que 192 000 octets à cause des métadonnées et échappements JSON.
- Contrat d'issue complet borné à 32 000 octets JSON, transmis à chaque revue.
- Chaque segment doit recevoir un verdict lié à son SHA256, aux chemins exacts
  et à des extraits littéraux avant/après. Aucun PASS à partir d'un fragment
  manquant, d'une citation inventée ou d'un modèle sans session HTTP réussie.
- Une synthèse globale distincte (24 000 octets JSON maximum) est obligatoire si
  plusieurs segments ; elle reçoit l'inventaire et toutes les preuves. Elle peut
  refuser si les interactions ne sont pas démontrables. Aucun PASS majoritaire.
- Un dépassement des plafonds, fichier binaire, encodage invalide, preuve absente
  ou résultat ambigu reste bloquant. Aucun contenu tronqué n'est validé. Le job
  Actions conserve son délai maximal de 60 minutes.
- Les protocoles V2 acceptent JSON isolé, Markdown, blocs JSON et réponses
  multilignes sans élargir les verdicts autorisés. Clés/IDs dupliqués, preuves
  inventées, réponses contradictoires et objets concaténés sont refusés. Le modèle
  reçoit aussi le protocole au niveau de la configuration native ECC.
- Une relance de format bornée pour une réponse non structurée sans verdict
  négatif explicite ou constat classifié (une par audit, une par lot d'acceptation, une pour tout
  SEMANTIC_SCOPE). C'est une nouvelle revue en lecture seule, jamais une
  conversion automatique de APPROVE en PASS. Pas de relance sur échec explicite.
  Les limites par session (V2_REVIEW_CALLS/V2_REVIEW_SECONDS) restent applicables.

## Qualification

Le rapport Actions contient `semantic_scope.schema=v2-semantic-scope/2`,
`policy`, `objective_sha256`, `contract_sha256`, `segment_sha256` et, si nécessaire,
`synthesis_sha256`. Les résultats de segment figurent dans les rapports détaillés.
Le vérificateur des résumés peut exiger le nouveau schéma :

```sh
python -m scripts.v2_verify_live_scope --summary pipeline-v2-summary.json \
  --engine-tree "$(git rev-parse 'HEAD^{tree}')" --require-segmented
```

Il vérifie la cohérence du rapport, pas la véracité d'une analyse sémantique ni
l'aptitude à la production. Les nouveaux essais hors ligne ne lancent ni appel
IA réel, ni publication GitLab. Un LIVE futur doit vérifier le nouveau protocole
avec les modèles autorisés. Les qualifications multifournisseurs, branches
divergentes et profils personnalisés LIVE restent reportées.

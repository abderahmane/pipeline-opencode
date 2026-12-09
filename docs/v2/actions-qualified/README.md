# Exploitation GitHub Actions V2 — ressources opérateur

Le workflow `pipeline-v2.yml` est distinct de `pipeline.yml` (V1) et de
`qualification-v2.yml` (tests). Il ne lance aucune IA lors d'un push. Il ne
modifie jamais les sources du pipeline. Il reprend le véritable point d'entrée
`scripts.v2_operator ecc-issue-run`, et non une simulation de GitLab.

**Ce n'est pas une promotion en production.** Le moteur réel de R12.2.1 reste
un pilote d'édition de fichiers existants, avec tests Python unittest isolés,
recettes ECC vérifiées et hooks natifs admis par preuve. Il ne propose pas
encore tous les sous-agents ECC, toutes les technologies V1, le traitement
par lot, la reprise V1, les mises à jour des statuts/notes ou le merge.
Le modèle réel vient de `MODEL_DEV`; les variables par agent V1 ne sont pas
consommées par ce pilote. Aucun fallback, aucun appel payant autorisé.

## Configuration GitHub

Déposer `OPENCODE_API_KEY` et `GITLAB_TOKEN` en Secrets Actions, jamais dans Git.
Utiliser un jeton GitLab limité au projet d'issues et aux dépôts de test,
révocable, avec les droits API et push requis. Restreindre les accès GitHub,
utiliser une branche privée/revue, et ne pas exécuter des workflows non fiables
avec les secrets. Les ressources et variables opérateur sont de confiance.

Réutiliser les Variables Actions de `pipeline.yml` : `GITLAB_URL` (HTTPS),
`GITLAB_NAMESPACE`, `GITLAB_TASKS_PROJECT` (nom simple ou chemin complet),
`REPOS` (ou `GITLAB_REPOS`, format nom:type[:branche]), `GIT_DEFAULT_BRANCH`,
`ALLOWED_AUTHORS`, `MODEL_DEV` (défaut du workflow `opencode/big-pickle`).
Le modèle doit appartenir au fournisseur explicitement admis. V2 utilise un
seul dépôt Python par issue. Aucun dépôt par défaut implicite.

Variables complémentaires : `V2_ALLOWED_PATHS` (JSON, p.ex.
`{"mon-projet":["src/calcul.py"]}`), ou saisir `allow` au lancement ;
`V2_ECC_EVIDENCE_SHA256` (empreinte validée de la preuve ECC compacte),
`V2_MAX_CALLS` (12, entre 2 et 24), `V2_SECONDS` (180, entre 1 et 240),
`V2_TEST_TIMEOUT` (120, entre 1 et 300). Les fichiers doivent déjà exister,
ne peuvent pas se trouver sous tests/, et le dépôt doit contenir des tests
Python unittest existants. Une issue demandant d'ajouter un fichier de test
n'est donc pas admissible pour cette version du moteur.

Issue : ouverte, auteur autorisé, labels `status::todo` et `repo::<nom>`
unique, section `## Prompt` non vide. Ne pas confondre le dépôt des tâches
et le dépôt de code sélectionné par le label. La branche cible est celle
configurée par dépôt. Une branche ou MR V2 antérieure impose une revue humaine
avant toute reprise. Aucune suppression ou fusion de ref distante.

## Ressources à réunir une seule fois, après qualification Docker

Ce répertoire ne contient volontairement aucun verrou réécrit et aucune
preuve inventée. Avant le premier LIVE, l'opérateur doit y déposer les fichiers
issus d'une qualification réelle de la version du code utilisée :

- `agent-image.lock.json`, `agent-image.json`, `helper-image.json`,
  `test-image.json`, `gateway-image.json`, `seccomp.json` : ensemble G1 admis,
  cohérent avec la politique actuelle et `docs/v2/q1-review.json` ;
- `registry.json` : exactement agent, helper, test, gateway, proxy ; chaque
  valeur est une référence de registre immuable `nom@sha256:...`, pullable
  anonymement. Les ID des quatre images doivent correspondre au verrou, le
  proxy au fichier opérateur. Les images agent/helper/test déjà qualifiées
  peuvent être réutilisées ; aucune reconstruction dans l'exploitation ;
- `provider.json` : configuration opérateur de `config/v2-direct/provider.example.json`,
  avec le véritable ID SHA256 du proxy préalablement qualifié, son URL HTTPS
  et le domaine admis dans `config/v2-direct/allowlist.txt` ;
- `gitleaks` : exécutable Linux x64 exact, SHA256
  `88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509` ;
- `ecc-source.zip` : export original accepté par le catalogue de recettes ;
- `ecc-joint-evidence.zip` : preuve ECC compacte correspondant au **nouveau**
  verrou. Poser son empreinte vérifiée dans `V2_ECC_EVIDENCE_SHA256`.

Ne pas substituer les ressources r114-qualified anciennes : le correctif
OmniRoute facultatif change la policy_key. La qualification (nouvelle gateway,
proxy et preuves ECC) n'est pas faite par ce workflow et ne doit pas être
simulée. Le workflow vérifie le verrou, les rapports, le scanner, les preuves
ECC et les ID Docker ; il refuse une ressource absente ou invalide. Les
preuves du réseau réel et l'acceptation du fournisseur restent à établir.
La voie HTTPS teste le prix exact via le contrat du correctif. Le précédent
HTTP 429 sur Big Pickle via API directe peut encore bloquer, même si le CLI
officiel fonctionne. Aucun contournement ni remplacement implicite du modèle.

## Lancement

Le workflow est limité à `opecode-v2` et au déclenchement manuel/API. Pour le
bouton Run workflow, GitHub requiert aussi le fichier YAML sur la branche par
défaut. On peut y enregistrer **uniquement** ce YAML, après revue et accord,
sans fusionner V2 ; le job reste interdit sur cette branche par son `if`.
Sélectionner ensuite `opecode-v2` dans le menu Branch.

- `sonde=true` : lecture des issues candidates, sans clone, image ni IA.
- `issue=10` (ou un autre numéro admissible), `dry_run=true`, `publish=false` :
  lecture GitLab, contrôle des labels, auteur, projet, commit et inventaire ;
  pas de test Docker ni de fournisseur, pas de publication.
- Après qualification et sur une issue admissible : `dry_run=false` et
  `publish=true` autorisent le réel et la publication de la MR brouillon.
  `publish=false` permet un essai réel sans publication ; le candidat local
  est temporaire et n'est pas archivé. Ne pas répéter automatiquement un échec.

Le rapport JSON de l'exécution est le seul artifact. Pas de dépôt cible,
archive de candidat, fichier de clés, prompt ou journal brut exporté.
Les ressources temporaires sont retirées à la fin du job hébergé.

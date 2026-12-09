# Exploitation GitHub Actions V2 — ressources opérateur

Le workflow `pipeline-v2.yml` est distinct de `pipeline.yml` (V1) et de
`qualification-v2.yml` (tests). Il ne lance aucune IA lors d'un push. Il ne
modifie jamais les sources du pipeline. Il reprend le véritable point d'entrée
`scripts.v2_operator ecc-issue-run`, et non une simulation de GitLab.

**Ce n'est pas une promotion en production.** Le moteur V2 reste confiné et
admis par preuves. L'adaptateur accepte maintenant les types de dépôts V1 et
les profils de tests ci-dessous. Les profils et la chaîne hôte ont été testés
hors ligne ; la disponibilité des SDK, des dépendances et le succès des suites
réelles doivent être établis dans l'image de test admise. Aucun téléchargement
de dépendance dans le sandbox, aucune exécution du code cible sur l'hôte.

Le modèle réel vient de `MODEL_DEV` (Big Pickle par défaut du workflow).
Le mode fournisseur HTTPS indépendant d'OmniRoute est conservé. Les variables
par agent de V1 ne sont pas encore consommées par ce moteur réel. Aucun repli
V1 ni changement automatique de modèle. Pas de fusion automatique.
Le moteur vérifie le candidat, ses tests et le commit, et la MR reste brouillon
pour revue humaine. Cela ne constitue pas encore une revue IA indépendante
ECC code-review/security ni une parité fonctionnelle complète avec V1.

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
Le modèle doit appartenir au fournisseur explicitement admis. V2 utilise
un seul dépôt par issue, choisi exclusivement par `repo::<nom>`. Aucun dépôt
par défaut implicite. Comme en V1, le corps de l’issue sert de prompt si la section `## Prompt` est absente. Les valeurs héritées de V1 sont conservées, sans
modifier `pipeline.yml`.

Variables complémentaires :

- `V2_ALLOWED_PATHS` (JSON, p.ex. `{"mon-projet":["src/calcul.py"]}`), ou `allow`
  au lancement : restriction facultative aux fichiers existants modifiables.
- `V2_NEW_PATHS` (JSON, p.ex. `{"mon-projet":["tests/test_calcul.py"]}`), ou
  `new_files` au lancement : ajouts facultatifs explicitement autorisés, dans les limites natives de l’archive et du périmètre. Le
  contrôleur fournit des placeholders éditables dans le sandbox, **sans**
  activer `write`, `patch` ou shell pour l'agent. Les noms doivent être nouveaux,
  réguliers, sans alias, et respecter la liste d'extensions. Les placeholders
  non remplis, fichiers vides, ajouts non autorisés, suppressions et changements
  de mode sont refusés. Les anciens tests, fichiers de configuration, de build
  et d'infrastructure protégés ne peuvent pas être modifiés. Si une suite
  existait, les anciens tests sont exécutés isolément sans les nouveaux tests,
  puis la suite combinée. Pour unittest, chaque nouveau fichier de test doit
  contribuer au moins un cas découvert. Les autres profils ne prouvent pas
  encore la découverte individuelle de chaque ajout. La qualité des tests
  reste soumise à la revue humaine.
- Si `allow`, `new_files` et leurs variables par dépôt sont vides, le contrôleur
  calcule le périmètre depuis l'inventaire du commit cible : fichiers source/texte
  réguliers non exécutables, hors tests existants, chemins cachés et configurations
  protégées. Une demande explicite d'ajout de test (français/anglais) reçoit un
  emplacement de test conventionnel, choisi d'après l'inventaire et le profil.
  Les ajouts arbitraires non identifiables automatiquement exigent encore un
  chemin explicite ; aucun accès d'écriture général n'est accordé à l'agent.
  Un périmètre dépassant le plafond natif de 16 000 octets est refusé, jamais
  tronqué. Le rapport indique le mode, le nombre de fichiers éditables et les ajouts.
- `V2_TEST_PROFILES` (JSON, p.ex. `{"mon-projet":"python-pytest","site":"node-native"}`)
  : sélection facultative par dépôt. Le type déclaré dans `REPOS` reste
  déterminant. Un profil incompatible est refusé.
- `V2_ECC_EVIDENCE_SHA256` : empreinte validée de la preuve ECC compacte.
- `V2_MAX_CALLS` (12, entre 2 et 24), `V2_SECONDS` (180, entre 1 et 240),
  `V2_TEST_TIMEOUT` (120, entre 1 et 300). Ces budgets s'appliquent par issue.

## Profils de tests V2

| Type de dépôt | Profil | Commande de qualification dans le sandbox |
|---|---|---|
| python | python-unittest (défaut historique) | découverte `unittest` dans `tests/` |
| python | python-pytest (option) | `pytest -q -p no:cacheprovider` |
| node | node (défaut) | `npm test`, mode CI, réseau absent |
| node | node-native (option) | `node --test` sur les fichiers `*.test.js/mjs/cjs` |
| angular | angular | `npm test -- --watch=false --browsers=ChromeHeadless` |
| spring | spring | `mvn -o -B -q test` |
| gradle | gradle | `gradle --offline --no-daemon --console=plain test` |
| flutter | flutter | `flutter analyze --no-pub`, puis `flutter test --no-pub --concurrency=1` |
| php | php | `php artisan test`, `php bin/phpunit` ou `phpunit` selon inventaire |
| dotnet | dotnet | `dotnet test --no-restore --nologo` |
| go | go | `go test ./...`, GOPROXY désactivé et toolchain locale |
| rust | rust | `cargo test --offline --locked` |
| ruby | ruby | Rails test / RSpec selon inventaire |
| docs | docs | validation UTF-8, contenu non vide, absence de marqueurs de conflit ; modifications texte uniquement |

Ces profils sont des **contrats de lancement**, pas une preuve que l'image
historique contient tous les SDK. Un précontrôle confiné des exécutables
(et de pytest pour ce profil) refuse un toolchain manquant avant l'IA.
Les dépendances doivent être préprovisionnées et admises dans les ressources
qualifiées. Aucune installation pip/npm/pub/Composer ou restauration réseau
implicite. Les tests restent bornés et isolés avec `--network none`, seccomp,
capabilities supprimées et volume de travail temporaire. La lecture des
ressources, les scans, l'inventaire et la vérification du commit sont inchangés.
Une dépendance, un navigateur, un SDK ou un cache indisponible peut empêcher
la qualification réelle. Le profil `docs` est un contrôle statique, pas une
suite de tests applicatifs. Pour les profils npm/SDK, la présence de tests
est contrôlée par inventaire mais leurs sémantiques doivent encore être
qualifiées sur de vrais projets. L'image de test reste le rôle `test` du
verrou admis : ne pas substituer un conteneur V1 non qualifié.

Issue : ouverte, auteur autorisé, labels `status::todo` et `repo::<nom>`
unique, section `## Prompt` non vide. Ne pas confondre le dépôt des tâches
et le dépôt de code sélectionné par le label. La branche cible est celle
configurée par dépôt. Une branche ou MR V2 antérieure impose une revue humaine
avant toute reprise. Aucune suppression ou fusion de ref distante.

## Ressources opérateur — réutiliser les preuves déjà qualifiées

Ce répertoire ne contient volontairement aucun verrou réécrit et aucune
preuve inventée. Réutiliser les ressources de la qualification déjà effectuée
si elles sont présentes et conformes au verrou de la version utilisée. Le
présent patch d'exploitation ne change pas les sources de build de la Gateway
ni `policy_key()` par rapport au correctif OmniRoute optionnel. Ne reconstruire
que les images qui doivent réellement changer (p. ex. le rôle `test` si le
SDK n'est pas présent). Un nouveau verrou et les preuves associées sont alors
nécessaires. Avant LIVE, ce répertoire doit contenir :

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

Le workflow est limité à la branche de confiance définie par la variable Actions `V2_RUN_BRANCH` (par défaut `opecode-v2`) et au déclenchement manuel/API. Ne choisir qu’une branche revue, contenant le moteur V2.
L'enregistrement du YAML sur la branche par défaut permet le bouton Run workflow ;
le job ne tourne que sur la branche de confiance configurée. Choisir `opecode-v2` si la variable n’est pas renseignée.
Ne pas fusionner V2 dans `main`. Si l'interface manuelle expose encore les
anciens champs, mettre à jour uniquement le fichier d'enregistrement du workflow
sur la branche par défaut après revue, sans copier les sources V2.

- `sonde=true` : liste des issues admissibles, sans clone, Docker, IA, publication
  ou notification de fin de sonde.
- `issue=10` (ou autre issue admissible), `dry_run=true`, `publish=false` :
  contrôle GitLab, du dépôt, du profil, du commit et du périmètre des fichiers,
  sans IA ni publication. Les champs de périmètre peuvent rester vides.
- Pour un LIVE : `dry_run=false`, `publish=true`, `sonde=false`, `batch=false`,
  issue précise ; périmètre automatique par défaut. `publish=false` fait un essai réel
  sans MR ; le candidat local est temporaire et n'est pas archivé.
- Lot : numéro d'issue vide, `batch=true`, `batch_limit` entier positif choisi par l’opérateur (défaut 1). La durée maximale du job GitHub reste applicable. Utiliser
  `V2_ALLOWED_PATHS` et `V2_NEW_PATHS` par dépôt si une restriction explicite est souhaitée ; sinon périmètre automatique.
  Le lot s'arrête au premier échec, blocage ou état de publication incertain.
  Une sonde n'est pas un lot. Aucun traitement implicite de toutes les issues.
- `feedback=true` : après MR brouillon vérifiée et seulement si l'issue approuvée
  n'a pas changé, passer de `status::todo` à `status::to_test` et ajouter une note
  avec l'URL de la MR. En cas d'échec ou réponse incertaine, signaler le retour
  sans rejouer la publication. `Closes namespace/tasks#iid` lie la fermeture
  à une éventuelle fusion humaine. Aucune fusion ou fermeture anticipée.
- Une publication déjà amorcée impose la revue humaine des refs existantes ;
  la reprise automatique V1 n'est pas portée. Aucun nouveau push incertain.

Les canaux de notification existants (Telegram, Slack, Resend) sont réutilisés
si les variables/secrets correspondants sont présents. Seuls le statut GitHub
et le lien du run sont transmis ; ni prompt, ni code, ni clé. Les notifications
ne déterminent pas le succès de l'exécution. Le rapport JSON de l'exécution
inclut le type de dépôt, le profil, le dernier état observé, les sorties de
tests et, si elle est vérifiée, l'URL de MR. Pas de dépôt cible, archive de
candidat, fichier de clés, prompt ou journal brut exporté.

## Limites non levées

Raccordement API HTTP authentifié de Big Pickle (429 précédemment observé),
qualification en Docker des nouveaux profils et SDK, revue IA indépendante
ECC code-review/security, modèles distincts par rôle et fournisseur dans le
moteur réel, reprise des publications interrompues, issues multi-dépôts,
portage des installations de dépendances filtrées de V1 et autres fonctions
avancées V1. Aucun de ces éléments ne doit être déclaré PASS en se fondant
uniquement sur les tests Python du contrôleur.

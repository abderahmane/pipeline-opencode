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

Réutiliser le secret `GITLAB_TOKEN` et le secret V1 `OPENCODE_AUTH_JSON`
(entrée `{"type":"api","key":"…"}` du fournisseur de `MODEL_DEV`). Le secret
`OPENCODE_API_KEY`, s'il est non vide, reste prioritaire. Aucun nouveau secret
n'est nécessaire si l'entrée API du fournisseur est déjà configurée. La passerelle
HTTP exige une vraie clé API ; une entrée OAuth ou une clé d'un autre fournisseur
ne peut pas s'y substituer. Les secrets ne sont jamais dans Git ni dans l'agent.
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
unique, description non vide (section `## Prompt` facultative). Ne pas confondre le dépôt des tâches
et le dépôt de code sélectionné par le label. La branche cible est celle
configurée par dépôt. Une branche ou MR V2 antérieure impose une revue humaine
avant toute reprise. Aucune suppression ou fusion de ref distante.

## Préparation automatique sur le runner GitHub

`V2_AUTO_PREPARE=true` dans le workflow. Les références GHCR historiques
sont épinglées dans `config/v2-direct/registry-r1221.json`. Le runner vérifie
les preuves historiques, restaure les images exactes, extrait Gitleaks et les
53 fichiers ECC vérifiés de l'image ECC, reconstruit la Gateway avec les sources
courantes et prépare un proxy dédié. Les rôles agent/helper inchangés sont
réutilisés par identité. Pour Node.js, le rôle test reçoit node/npm ; les
dépendances publiques npm épinglées par un package-lock v2/v3 sont téléchargées
et vérifiées SHA512, puis installées hors réseau sans scripts de cycle de vie.
Les projets privés, workspaces, scripts postinstall nécessaires et les autres
SDK ne sont pas automatiquement provisionnés par cette version.

Les images dérivées sont scannées et éprouvées ; seules les anciennes revues
sur les mêmes couches et identités de constats peuvent être réutilisées.
Tout nouveau constat non résolu bloque. La nouvelle preuve ECC est produite
par le contrôleur synthétique existant et vérifiée par son lecteur, jamais
copiée de l'ancien verrou. Les phases de préparation sont affichées et la
synthèse contient les empreintes du verrou et de la preuve ECC quand admis.
Les ressources sont temporaires et non publiées. Ce chemin ne constitue pas
une qualification du fournisseur réel, une revue ECC indépendante ni une
promotion en production. Il nécessite Docker Linux amd64/cgroup v2 et l'accès
aux registres GHCR, Alpine et npm. Les APK sont authentifiés par apk ; leurs
versions et IDs dérivés peuvent varier entre exécutions. Le temps de préparation
compte dans le budget GitHub Actions. Les builds sont distincts du sandbox
agent et ne reçoivent ni les secrets ni le code cible exécutable.

`V2_PROVIDER_BASE_URL` est facultatif pour OpenCode (URL HTTPS du fichier
exemple) et nécessaire pour un autre fournisseur sélectionné. Le proxy est
restreint à l'hôte choisi par l'opérateur. L'authentification et le contrôle
de coût nul avant inférence restent obligatoires. L'HTTP 429 précédemment
observé avec Big Pickle reste à vérifier ; aucune simulation de client officiel
ni contournement du fournisseur n'est prévu.

Le mode manuel reste disponible si `V2_AUTO_PREPARE=false` : l'opérateur doit
alors fournir les onze ressources admises dans ce dossier et le SHA de la preuve
ECC via `V2_ECC_EVIDENCE_SHA256`. Le mode automatique ne lit pas cet ancien dossier.
Ne pas modifier un verrou ou inventer une preuve pour faire passer le contrôle.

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
  numéro facultatif : vide = issue admissible `status::todo` au plus grand IID ;
  aucune issue admissible = succès sans travail ni appel IA. Périmètre automatique par défaut. `publish=false` fait un essai réel
  sans MR ; le candidat local est temporaire et n'est pas archivé.
- Lot : numéro d'issue vide, `batch=true`, `batch_limit` entier positif choisi par l’opérateur (défaut 1). La durée maximale du job GitHub reste applicable. Utiliser
  `V2_ALLOWED_PATHS` et `V2_NEW_PATHS` par dépôt si une restriction explicite est souhaitée ; sinon périmètre automatique.
  Le lot s'arrête au premier échec, blocage ou état de publication incertain.
  Une sonde n'est pas un lot. Hors lot, une seule issue est traitée ; la sélection
  automatique privilégie la plus récente (V1 sélectionnait le plus petit IID).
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

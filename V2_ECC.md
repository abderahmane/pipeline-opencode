# V2.0 — Socle ECC isolé (candidat)

V2 est une branche de développement distincte. Aucun changement au runtime,
aux images, aux profils, aux manifestes ou aux workflows V1/V2 existants.
Ce lot utilise les trois manifestes historiques ECC 2.2.3 sans les modifier.
Il ne présume pas que tous les composants sont exécutables dans OpenCode 2.3.0.

## Commandes hors ligne

Depuis la racine du dépôt :

```bash
python -m scripts.v2_ext_ecc_catalog inventory
python -m scripts.v2_ext_ecc_catalog inspect /chemin/ecc-source.zip
python -m scripts.v2_ext_ecc_catalog profile /chemin/ecc-source.zip plan
python -m scripts.v2_ext_ecc_catalog matrix /chemin/ecc-source.zip
```

`inventory` lit les références versionnées (67 fichiers, 26 commandes,
25 sous-agents, 8 outils). `inspect` exige les octets originaux de chaque
fichier épinglé, y compris les sources du plugin et du vault. Il ne charge
aucun code de l'archive et ne restitue ni secrets ni chemin hôte.
`profile` produit exclusivement le fragment du catalogue demandé, avec les
permissions read-only des spécialistes ; ce n'est PAS une configuration de
lancement autonome. `matrix` produit 59 cas à exécuter, tous NOT_RUN.

L'archive source doit contenir les fichiers relatifs aux manifestes à sa
racine, y compris les trois fichiers `scripts/lib/` du vault. Si l'export
historique ne les contient pas, fournir un export complet du même package
ECC 2.2.3. Ne jamais remplacer les empreintes pour accepter une autre version.

## Qualification

Le workflow `qualification-v2-extensions` se lance sur les pushes de `opencode-v2`
uniquement (déclenchement manuel aussi possible si disponible dans Actions).
Il contrôle Ruff, mypy, la régression intégrale et les contrats Node. Il ne
lance aucune inférence, ne déploie pas d'image et ne publie pas de MR.
Le statut vert ne prouve pas la qualification native exhaustive du catalogue.

## Limites

Le port ECC existant comporte déjà huit outils, cinq workflows prioritaires,
les hooks et une mémoire de fixture. V2.0 prépare le catalogue complet et
une matrice de qualification, mais ne termine pas la migration des plugins,
MCP, skills, hooks ou mémoire persistante en production. Les 59 cas doivent
être exécutés sur un runtime isolé avec une source originale vérifiée.
OmniRoute reste exclu. La qualification réelle V2 reste indépendante.

## V2.1 — Banc d'essai natif (candidat)

Le banc d'essai est séparé des chemins de production. Il prépare 52
lancements indépendants : 26 commandes originales, 25 exercices de
spécialistes (via une commande synthétique qui lie le spécialiste), et
un exercice groupé des huit outils portés de V2. Il n'active aucun ancien
plugin ECC, ni compétence externe, MCP, shell général ou publication.
Les spécialistes restent en lecture seule. Le groupe outils contient une
édition fixe pour vérifier `changed-files` sur un projet public jetable.
Les autres outils conservent leur comportement V2 : certains renvoient
une suggestion de commande et ne l'exécutent pas.

Préconditions : l'archive ECC originale complète et une image R10.5
locale de confiance construite par `scripts/v2_ecc_image_mac.py` avec le
binaire OpenCode 2.3.0 attendu. L'export d'origine peut être récupéré depuis
les images locales par `scripts/v2_ecc_mac_probe.py --export-ecc`.
Ne modifier aucune empreinte pour accepter une autre version. Le pilote
V2 ne télécharge pas d'image et ne sollicite aucun fournisseur réel.

```bash
python -m scripts.v2_ext_ecc_native /chemin/ecc-source.zip \
  --image sha256:ID_COMPLET_DE_L_IMAGE_R105 \
  --out /chemin/v2-native-probe \
  --case command:plan --case agent:planner --case tools
```

Remplacer `--case ...` par `--all` pour la matrice complète (52 conteneurs).
Le répertoire de résultats doit être nouveau. `report.json` détaille les
59 statuts, y compris NOT_RUN. Chaque conteneur reçoit seulement les
fichiers de fixture, le code du port et la définition vérifiée du cas.
Le réseau externe est désactivé, le fournisseur HTTP est simulé sur la
boucle locale et le binaire est contrôlé par son empreinte. Une commande
n'est comptée réussie qu'après concordance du prompt, de l'agent, des
sessions root/enfant, de la réponse finale et de la trace native du parent.
Le groupe outils exige les huit résultats natifs et l'édition attendue.
Le rapport ne constitue ni une attestation indépendante de production, ni
une preuve de compatibilité des plugins ECC d'origine.

Le workflow V2 exécute aussi les contrats Node de cette couche. Le banc
d'essai Docker complet est un contrôle distinct : il doit disposer des
ressources originales et de l'image locale. Les tests Python/Node des
contrats ne prétendent pas avoir exécuté OpenCode.

## V2.2 — Hooks, skills et mémoire persistante (candidat)

Ce lot ajoute une couche V2 distincte au port ECC existant, sans modifier
le bridge, les hooks, le vault ni les permissions de V2. Il ne remplace pas
le coffre original ECC 2.2.3 et ne prétend pas avoir migré tous ses skills.
L'adaptateur de hooks V2 suit les contrats `tool.execute.before/after` :
il rapproche les identités session/appel et les empreintes avant/après des
écritures réussies. Il refuse les liens, les chemins hors périmètre et les
éditions simultanées du même fichier dans une instance. Les événements ne
contiennent ni contenu de fichier ni chemin en clair. Ils ne constituent
pas une preuve indépendante d'exécution ou d'attribution (un autre processus
pourrait modifier le fichier). Les hooks de permission et de compaction
n'accordent aucun droit et n'injectent aucun texte mémorisé.

### Configuration opérateur locale (Node 22, Unix)

Préparer trois répertoires distincts, canoniques : le worktree de test, un
répertoire de mémoire privé et un répertoire de skills privé. Les deux
répertoires privés doivent appartenir à l'utilisateur et avoir le mode
0700, hors du worktree et l'un de l'autre. La configuration est un fichier
0600 séparé, fourni par l'opérateur, jamais découvert dans le projet. Exemple
à adapter (les chemins et l'identifiant sont fictifs) :

```json
{
  "schema": "v3-ecc-state-config/1",
  "worktree": "/home/operator/fixture",
  "project": "gitlab:42:repo",
  "stateRoot": "/home/operator/v2-state",
  "skillsRoot": "/home/operator/v2-skills",
  "skillPins": {}
}
```

L'identifiant du projet est attribué par l'opérateur ; il doit être unique
par projet et stable entre redémarrages. Il n'est pas automatiquement lié à
un serveur GitLab. Pour approuver un skill, placer un fichier Markdown 0600
`nom-du-skill.md` (32 Kio maximum) dans le répertoire skills, inspecter son
contenu et ajouter `"nom-du-skill": "<sha256 réel>"` à `skillPins`.
La lecture vérifie de nouveau le contenu et l'empreinte ; aucune commande,
frontmatter, dépendance, configuration, plugin ou MCP inclus dans le Markdown
n'est exécuté. Les skills originaux ECC ne sont pas disponibles pour cet essai.

Créer un fichier leçon privé 0600 avec `{"title":"...","body":"..."}`.
N'y placer que des données approuvées pour le projet, sans secret ni
information non autorisée à être transmise au fournisseur éventuel.

```bash
node scripts/ecc_v2_extensions_port/state-cli.mjs /chemin/config.json remember /chemin/lecon.json
node scripts/ecc_v2_extensions_port/state-cli.mjs /chemin/config.json search RED
node scripts/ecc_v2_extensions_port/state-cli.mjs /chemin/config.json changes
node scripts/ecc_v2_extensions_port/state-cli.mjs /chemin/config.json skills
```

Le point d'entrée `state-plugin.mjs` est un candidat opt-in non activé
par défaut. Il exige `V2_ECC_STATE_CANDIDATE=1` et un chemin absolu dans
`V2_ECC_STATE_CONFIG`. Après admission native, il expose uniquement
`v2-skill-list`, `v2-skill-read` et `v2-memory-search`. Les leçons sont
ajoutées uniquement via la commande opérateur ; l'agent ne dispose pas
ici d'un outil d'écriture de leçons. Toute lecture retourne des données
non fiables, jamais une politique ou une approbation d'audit. Aucun de ces
outils n'est ajouté au runtime V2, ni au pilote V2.1 automatiquement.
Ne pas activer ce plugin sur un projet réel avant la qualification native
et la validation des règles de confidentialité du fournisseur.

La mémoire utilise des fichiers adressés par SHA-256, un seul écrivain
coopératif par projet, une publication atomique et fsync, une limite de
512 enregistrements (leçons et changements). Elle déduplique les mêmes
entrées ; une recherche retourne au maximum cinq leçons avec un indicateur
de troncature. Les lecteurs ne voient jamais les fichiers en préparation.
Un verrou `.writer` abandonné bloque une nouvelle écriture après deux
secondes : aucune suppression automatique, aucune réattribution de droit.
L'opérateur doit vérifier l'absence de processus actif avant toute réparation.
Cette couche suppose un hôte et un compte système de confiance ; elle n'est
pas une frontière de sécurité face à un processus malveillant du même UID.
La persistance entre machines/runners, la sauvegarde/restauration et le vault
ECC original restent des chantiers séparés. Aucun secret, appel IA ou envoi
réseau n'est effectué par la commande locale.

### Qualification V2.2

Les tests Node de `test_state.mjs` couvrent les contrats des hooks avec une
API simulée, de véritables fichiers, les processus Node séparés, les écritures
concurrentes, la reprise après redémarrage, les skills épinglés, les refus de
chemins et l'activation explicite. Ils sont inclus dans le glob Node du
workflow `qualification-v2-extensions`. Le chargement du plugin dans OpenCode natif,
la compatibilité du vault et des plugins/skills ECC originaux, Docker et
la régression intégrale sont encore à démontrer. Ne pas publier de patch
intermédiaire V2.2 : conserver les développements pour la livraison V2
cumulative.

## V2.3 — Route native OpenCode et image candidate

`python -m scripts.v2_ext_direct profile` affiche la route officielle native
`opencode/big-pickle` (OpenCode 2.3.0), sans accès réseau ni lecture de clé.
La route réutilise le contrôleur confiné V2, son plugin de garde des coûts,
son proxy HTTPS local de sécurité, ses plafonds et son mécanisme Git local.
Le proxy local n'est pas une passerelle LLM externe. Aucun appel implicite,
aucune sélection de fournisseur alternative, aucune publication et aucune
admission de production ne sont ajoutés. La gratuité annoncée par le
fournisseur est temporaire et ne remplace pas le contrôle du catalogue natif
au moment de l'appel. Les traces locales ne constituent pas une facture.

Image candidate : `docker/v2-extensions/Dockerfile` réutilise une image agent Linux
amd64 locale, explicitement examinée, sans installation npm ni téléchargement
supplémentaire. Le binaire est vérifié par SHA-256 et par version 2.3.0.
Le CMD par défaut ne fait qu'afficher la version. Aucune modification des
Dockerfiles et des images V1/V2. Sur l'hôte Linux privé, sélectionner l'image
agent existante (tag local distinct, identité vérifiée), construire avec
`--network=none --pull=false --build-arg BASE_IMAGE=<tag-local-verifie>` et
contrôler ensuite l'identité de l'image de base et la filiation des couches.
Le répertoire de contexte est `docker/v2-extensions`, sans code de projet, clé ou
configuration personnelle. La construction et sa filiation restent à
qualifier sous Docker ; ne pas remplacer une image V2 admise par ce candidat.

```bash
python -m scripts.v2_ext_direct check-image --image sha256:<id-exact>
python -m scripts.v2_ext_direct run-public-candidate --help
```

Le premier contrôle exécute uniquement SHA-256 et `opencode --version` sans
réseau, sans montage hôte ni clé. Le second point d'entrée, opt-in, est un
candidat de qualification pour un **projet public explicitement autorisé** :
commit Git exact, fichier tâche, chemin de clé API privé externe au dépôt et
à la sortie, manifeste runtime V2 non admis, image proxy locale distincte,
profil de confinement et scanner vérifiés. Les plafonds sont 1–12 appels et
1–600 secondes, sans phase de correction supplémentaire. Le contrôleur
existant vérifie les tarifs et le modèle via le garde natif, exécute les tests
et ne crée qu'un candidat Git local. Le périmètre `--allow` est indicatif dans
le moteur natif existant, pas une frontière d'accès fichier. N'utiliser que
le dépôt de qualification public et contrôlé, sans secrets ni code privé.
L'autorisation explicite de l'opérateur n'est pas une preuve technique de
visibilité publique. La clé API reste lue depuis un fichier privé, pas depuis
les arguments ou une configuration du dépôt ; OAuth/import natif auth.json
n'est pas pris en charge par cette commande. Les hooks ECC V2 ne sont pas
activés sur cette route. La commande refuse un rapport de succès qui ne
confirme pas le transport `native-opencode` et laisse `free_proven`,
`production_ready` et `published` à false. Aucun appel LIVE automatique dans
le workflow V2. Ne lancer que sur un hôte privé déjà configuré et après
qualification du binaire, de la garde native et du réseau de confinement.

Tests V2.3 : contrats Python, contrôleur simulé, vérification du manifeste
runtime et du choix d'image proxy séparé, refus du mode non autorisé,
plafonds, permissions de clé, refus du transport de remplacement, absence
de publication. La construction Docker, le vrai catalogue Big Pickle, la
connexion authentifiée et la facturation restent à vérifier. Ne pas publier
un patch intermédiaire : conserver ce lot dans la livraison V2 cumulative.

## V2.4 — Reprise portable de la qualification ECC

La matrice synthétique V2 peut désormais être découpée entre plusieurs
exécutions. Le journal est écrit durablement **avant** chaque lancement et
après chaque résultat. Un reçu PASS est lié au JSON effectivement émis dans
le journal privé du runner et à son SHA-256, à l'arbre Git exact (checkout
propre), à l'ID exact de l'image Docker et aux définitions de la matrice.
Une preuve importée est authentifiée (HMAC-SHA-256 avec clé de 32 octets) et
revérifiée avec le même validateur natif. Le défi aléatoire est renouvelé
pour chaque nouveau lancement. Les anciens cas PASS ne sont pas rejoués.

Sur un hôte de confiance, créer une clé **hors du dépôt et des artefacts** :

```bash
umask 077
python -c 'import secrets; print(secrets.token_hex(32))' > /chemin/prive/v2-checkpoint.key
python -m scripts.v2_ext_ecc_native /chemin/ecc.zip --image "$IMAGE_ID" \
  --out /chemin/prive/runner-a --case command:plan \
  --checkpoint-key-file /chemin/prive/v2-checkpoint.key
```

Après arrêt confirmé du runner A, conserver ses logs originaux et le
`V2_CHECKPOINT_SHA256` affiché en fin d'étape dans un canal de confiance.
Transférer le seul `checkpoint.json` à un autre runner de confiance via
un stockage privé, en préservant le mode 0600. Fournir la même clé par un
canal séparé, jamais dans la commande ou dans un artefact. Le nouveau
runner doit utiliser le même arbre Git et la même image exacte, sans
modification locale. L'ancien snapshot reste inchangé.

```bash
python -m scripts.v2_ext_ecc_native /chemin/ecc.zip --image "$IMAGE_ID" \
  --out /chemin/prive/runner-b --all \
  --checkpoint-key-file /chemin/prive/v2-checkpoint.key \
  --resume-from /chemin/prive/import/checkpoint.json \
  --resume-sha256 "$CHECKPOINT_SHA256_VERIFIE"
```

Une interruption pendant un cas exige `--retry-interrupted` ; l'ancienne
tentative reste marquée INTERRUPTED. Un résultat BLOCKED ne peut pas être
effacé par reprise : il exige une nouvelle campagne examinée. Un mauvais
MAC, une empreinte inattendue, une modification de l'image ou du code,
une preuve invalide et une destination existante bloquent l'import.

Portée stricte : métadonnées et reçus d'exercices **publics synthétiques**,
pas d'export de dépôt privé, de clés, de mémoire ECC ni de log brut. Le
journal n'est pas chiffré et son MAC ne garantit pas la confidentialité.
Le contrôle de transfert ne remplace ni la collecte des logs originaux ni
une preuve indépendante de l'identité des runners. Aucun verrou distribué,
aucun service de stockage distant ni upload/download automatique GitHub
n'est ajouté ; l'opérateur doit arrêter le premier runner avant transfert
et épingler le snapshot le plus récent. Les rapports conservent
`cross_runner_proven=false`, `production_ready=false`. Les transferts
chiffrés V2 pour candidats d'acceptation restent inchangés. La reprise
inter-runners des véritables issues LIVE, des réservations de quotas, de
la publication GitLab et de la mémoire V2 nécessite encore un stockage
privé et un arbitrage externe de l'exécution unique. Aucun appel IA.

## V2.5 — Supervision mobile de la matrice ECC

Le serveur est **optionnel**, exclusivement sur la boucle locale IPv4 de
l'hôte de confiance. Il lit uniquement le journal HMAC de V2.4 et expose
l'état minimal des 52 lancements (59 éléments couverts au total), sans
preuves détaillées, logs, identifiants, code du projet ou accès au Docker.
Le compteur représente les lancements attestés par le journal, pas une
qualification indépendante ni la présence actuelle d'un processus.

Sur le runner Linux de confiance, après création du journal V2.4, générer
un secret aléatoire **distinct de la clé du checkpoint** hors du dépôt :

```bash
umask 077
python -c 'import secrets; print(secrets.token_hex(32))' > /chemin/prive/v2-mobile.token
python -m scripts.v2_ext_mobile \
  --checkpoint-dir /chemin/prive/runner-a \
  --checkpoint-key-file /chemin/prive/v2-checkpoint.key \
  --token-file /chemin/prive/v2-mobile.token --port 8765
```

Utiliser un client SSH de confiance avec transfert local de port, par
exemple `ssh -N -L 127.0.0.1:8765:127.0.0.1:8765 utilisateur@hote` sur
l'appareil de consultation, puis ouvrir `http://127.0.0.1:8765` sur ce même
appareil. Le client mobile doit maintenir le tunnel actif et permettre à
son navigateur d'y accéder. Ne jamais publier le port HTTP sur Internet,
ni remplacer le tunnel par un proxy public. Authentification HTTP Basic :
utilisateur `operator`, mot de passe contenu dans le fichier de jeton.
Le secret ne doit pas apparaître dans une URL, un log ou un artefact.
Le tunnel SSH assure le chiffrement réseau ; le serveur n'intègre pas TLS.

Une seule action est disponible : **demander une pause**. L'interface
actualise périodiquement l'état et demande confirmation. La requête exige
l'origine locale, un en-tête spécifique et l'empreinte courante du journal.
La demande est un reçu HMAC distinct, atomiquement enregistré dans le
répertoire privé du runner. Elle est irréversible depuis le téléphone et
vérifiée avant chaque nouveau cas sélectionné. Le cas déjà démarré n'est
pas tué ; sa preuve est enregistrée normalement. Une demande arrivant
après le dernier contrôle peut laisser le cas suivant démarrer ; elle
s'applique au contrôle suivant. L'enregistrement de la demande ne prouve
pas que le runner tourne ou a effectivement pris connaissance de la pause.
Le rapport final utilise `paused_at_boundary=true` si la boucle s'est
arrêtée à cette frontière. Une demande illisible ou invalide bloque le
lancement suivant, sans effacer les preuves précédentes.

Après arrêt confirmé du processus d'origine, reprendre explicitement avec
V2.4 (`--resume-from`, empreinte vérifiée, nouveau répertoire de travail).
Ne pas copier `mobile-pause.json` ni réutiliser un ancien répertoire de
campagne. Aucun lancement, reprise, commande shell, accès à la mémoire,
publication, appel IA ou accès aux issues LIVE n'est possible depuis
l'interface. Les requêtes et secrets ne sont pas journalisés par ce serveur.

Les tests automatisés couvrent les véritables échanges HTTP en boucle
locale et la boucle de qualification avec exécution native simulée. Le
navigateur mobile physique, le tunnel SSH réel et Docker ne sont pas
qualifiés par ces tests. Aucun service distant n'est déployé.

## V2.6 — Routage borné et réservations de campagnes (candidat)

Le routeur V2 ne choisit que deux parcours explicites : `private-issue`
(FreeLLMAPI/Groq, orchestrateur et développeur GPT-OSS 20B, auditeur
GPT-OSS 120B), ou `public-edit` (OpenCode natif Big Pickle, édition seule).
Il n'effectue aucune bascule automatique ni nouvelle tentative. Il ne
modifie pas les contrôleurs V2 ni leurs quotas par requête.

Préparer un fichier JSON privé (mode 0600) de forme `{"request": {...},
"quotes": [...]}`. La requête contient exactement `purpose`, `campaign_id`,
`account_sha256`, `scope_sha256` (trois identifiants SHA-256 sans secrets),
`calls`, `confirm_free_only: true`, `authorize_external_processing: true`.
Pour une issue privée, `scope_sha256` est le digest d'approbation fourni
par le `preview` V2 ; `calls` est le budget partagé par phase (4 à 12),
réservé quatre fois pour author, implement, refactor et audit. Pour le
parcours public, `public-scope` de `scripts.v2_ext_direct` accepte les mêmes
arguments que `run-public-candidate` et renvoie le digest de la tâche et du
commit avec les paramètres de lancement ; `calls` correspond à `max_calls`
(1 à 12).

Chaque ligne `quotes` contient exactement `model`, `account_sha256`,
`observed_at`, `expires_at` (secondes Unix entières UTC), `evidence_sha256`
(empreinte du relevé examiné par l'opérateur), `tiers`. Chaque palier
contient les prix numériques explicites `input`, `output`, `cache_read`,
`cache_write` et `request`. Toutes les valeurs doivent être zéro ; un prix
inconnu n'est pas assimilé à zéro. L'instantané expire en cinq minutes
maximum. Il doit être établi à partir des informations du fournisseur et
du compte réel ; aucun adaptateur de facturation indépendant n'est fourni.
Ne jamais fabriquer un instantané pour faire passer le contrôle.

```bash
python -m scripts.v2_ext_routing preview --input /chemin/prive/route.json
python -m scripts.v2_ext_routing summary --ledger /chemin/prive/routing --provider groq
```

Après revue, utiliser `python -m scripts.v2_ext_routed_issue` à la place de
`scripts.v2_r13_private_issue` pour **run uniquement**, en ajoutant avant
le sous-ordre `run` les options `--routing-input`, `--routing-ledger`,
`--routing-approve` (digest du preview de routage). Conserver toutes les
autres options et les approbations V2. Pour Big Pickle utiliser
`run-routed-public-candidate` dans `scripts.v2_ext_direct` avec les mêmes
options de routage. Ces points d'entrée candidats réservent le budget une
fois avant le contrôleur existant ; ils n'ajoutent aucune permission et ne
publient pas de MR. Ne pas réserver manuellement la même campagne avant
le lancement. `v2_ext_routing reserve` existe pour des réservations opérateur
hors exécution et consomme définitivement le budget local correspondant.

Le registre SQLite privé doit être unique par hôte et partagé par les
lancements V2. Le plafond local Groq est celui du transport privé V2 (50
réservations d'appels par mois et par jour au maximum) ; Big Pickle reçoit
un plafond prudent V2 de 12 par jour et 50 par mois. Ces valeurs ne sont
pas des quotas attestés par les fournisseurs. Les réservations sont
atomiques, regroupées par fournisseur (même si l'identifiant de compte
change) et ne sont pas remboursées après un échec. Les périodes sont UTC
et correspondent à la date de réservation. Les plafonds de requêtes
réels et la régulation minute demeurent dans les transports existants.

Le registre n'est ni un verrou distribué, ni un compteur de facturation
exhaustif. Les entrées V2 historiques ne sont pas importées et leurs
lancements hors routeur ne sont pas comptés. Le résultat de tarification
`OPERATOR_SNAPSHOT_ZERO` vérifie le contenu normalisé de l'instantané, pas
son authenticité externe. `free_proven`, `production_ready` et
`cross_runner_proven` restent faux ; aucune gratuité effective n'est
déduite de prix annoncés. La qualification LIVE et l'intégration globale
aux mécanismes d'activation V2 restent à réaliser.

## V2.7 — Sélecteur d'exploitation et retour manuel (candidat)

Le sélecteur `scripts.v2_ext_activation` est désactivé par défaut. Il conserve
sur un hôte privé un état indépendant de V1 et V2, épinglé à l'arbre Git
exact et à une génération monotone. Il ne modifie pas les points d'entrée
historiques. Préparer un répertoire privé persistant (mode 0700) en dehors
du dépôt. Les commandes `preview` et `select` exigent une copie Git propre.

```bash
python -m scripts.v2_ext_activation --policy-dir /chemin/prive/activation status
python -m scripts.v2_ext_activation --policy-dir /chemin/prive/activation preview v3-candidate
# Après examen du résultat, utiliser le véritable digest approval_sha256 :
python -m scripts.v2_ext_activation --policy-dir /chemin/prive/activation select v3-candidate --approve DIGEST
```

Pour une nouvelle tâche, `run private-issue -- ...` relaie exclusivement les
arguments de `scripts.v2_ext_routed_issue`; `run public-edit -- ...` relaie
ceux de `scripts.v2_ext_direct run-routed-public-candidate`. Toutes les
approbations, limites et vérifications de prix existantes restent exigées.
Le verrou local exclusif est détenu pendant le lancement. Un changement
d'arbre Git exige une nouvelle sélection. Une erreur ne déclenche ni une
relance, ni un autre fournisseur, ni une publication.

Pour suspendre les nouveaux lancements via le sélecteur, utiliser
`preview disabled` puis `select disabled --approve DIGEST`. Le mode
`v2-manual` se sélectionne de la même manière : il bloque le sélecteur V2
et indique le retour manuel vers un checkout V2 distinct et déjà qualifié.
Il ne lance pas V2, ne réutilise pas un budget V2 et ne transfère pas un
candidat interrompu. V1 reste une procédure de secours historique séparée.
Réconcilier toute tentative incertaine, les processus et les quotas avant
un nouveau lancement. Ne pas réinitialiser le registre de routage.

Ce mécanisme est un point d'entrée volontaire, pas un verrou global : les
anciens points d'entrée et d'autres hôtes ne sont pas contrôlés par lui.
Les fichiers privés et le compte opérateur sont une frontière de confiance;
le digest d'approbation ne constitue pas une signature externe. Ce mode
ne démontre ni l'admission en production, ni la gratuité effective, ni
la sécurité d'une reprise distribuée. Aucun basculement automatique V1/V2.

## V2 FINAL — campagne de qualification cumulative

`qualification-v2-extensions` se déclenche sur le push de la branche `opencode-v2`.
Le job `offline-regression` reste obligatoire. Son succès déclenche le job
`native-ecc`, avec un clone indépendant du même commit. Ce second job restaure
uniquement l'image ECC Linux historique épinglée (digest de registre et ID
Docker), vérifie le binaire, construit l'image V2 candidate avec un contexte
minimal, puis exporte et contrôle les 67 sources. Les tests du catalogue et du
vault original doivent réussir sans skip. Les 52 lancements de fixture
couvrant les 59 éléments du catalogue sont exécutés sans fournisseur réel.
Les rapports et logs synthétiques sont conservés comme artefacts de cette
même campagne ; aucun secret, code client ou clé API n'est nécessaire.

Sur un hôte Linux amd64 avec Docker, Node 22 et les dépendances verrouillées,
ce second job peut aussi être exécuté explicitement depuis un clone propre :

```bash
python -m scripts.v2_ext_final_qualification --authorize-synthetic \
  --out /chemin/prive/v2-native-final
```

Le rapport `summary.json` doit atteindre `PASS_OFFLINE_SYNTHETIC_NATIVE`
avec 59 scénarios réussis ; sinon la campagne échoue. Ce statut ne valide ni
les plugins ECC originaux dans OpenCode (hors vault testé séparément), ni la
facturation d'un fournisseur, ni un transfert LIVE entre runners, ni le
pilotage mobile d'une issue réelle. V2 demeure désactivée par défaut ; aucune
admission en production, aucun fallback automatique ni publication ne sont
autorisés par ce rapport. Le reste du guide décrit les candidats opt-in et
leurs limites. V1 et V2 restent indépendantes ; ne pas fusionner cette branche
vers V2.

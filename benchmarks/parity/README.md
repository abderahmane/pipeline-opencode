# V2-L10A — socle indépendant (livraison partielle)

Ce paquet ne se substitue pas au pipeline de production. La CLI ne lance
que des doubles synthétiques, sans réseau, modèle, commande Git ni forge.
Les 12 fichiers de `corpus/` sont des exemples de format, pas le corpus
NotesCLI approuvé : ils partagent un commit fictif et un critère de contenu
minimal. Ils ne démontrent ni les cinq catégories en situation réelle ni la
qualité de la V1.

```sh
python -m benchmarks.parity.run_bench --synthetic \
  --corpus benchmarks/parity/corpus/synthetic.json --out /tmp/l10a-demo
python -m pytest -q tests/test_bench_parity.py
```

Le résultat est privé, hors dépôt, et contient le manifeste, les enveloppes
par exécution, les lignes `bench-run/v1` et les rapports JSON/Markdown
`bench-report/v1`. Le manifeste lie les tâches, critères, ordre, graine et
répétitions. La reprise vérifie les preuves existantes et ne rejoue pas une
tentative commencée sans résultat durable. Les écritures atomiques et le
verrou local ne constituent pas une exclusion distribuée. Une interruption
pendant une tentative nécessite une investigation humaine. Les critères de
contenu sont exécutés indépendamment de la sortie du faux agent ; aucun code
candidat n'est exécuté. Les observations de sécurité et le patch du double
sont fictifs et explicitement marqués synthétiques.

Les statistiques sont appariées, médianes et IQR inclusifs par tâche/bras.
Chaque catégorie donne aussi les distributions groupées des répétitions valides,
les compteurs invalides et la médiane des taux de réussite par tâche (seulement
si toutes ses cellules ont au moins cinq répétitions valides). Moins de cinq observations valides :
insuffisant. T2/T3 ne sont pas mesurés localement. Le résultat financier est
non concluant : aucun coût estimé à partir d'un proxy. Les digests détectent
des incohérences, ne signent pas les preuves. Aucun rapport n'autorise une
promotion.

## Complément : rejeu indépendant des livraisons locales

`replay.replay()` vérifie le commit et les octets des blobs Git avant de
copier uniquement les fichiers réguliers suivis dans un répertoire temporaire
privé hors dépôt. Le patch est appliqué sans index et sans exécuter le code
candidat ; l'oracle recalcule les critères de contenu et une empreinte de l'arbre
incluant les modes exécutables. Le dépôt de départ n'est pas modifié. Les
patches binaires, copy/rename, liens symboliques et sous-modules sont refusés
par cette primitive volontairement restrictive, ainsi que les arbres trop grands
(64 Mio, 10 000 fichiers, 2 Mio par fichier ou patch). Les canaris sont recherchés
dans le patch et dans les fichiers copiés, y compris ceux qui ne sont pas cités
par les critères. La primitive n'est pas un conteneur ni une preuve de confinement
face à un agent actif : les répertoires d'entrée doivent être au repos, revus et
privés. Aucun test fonctionnel du code candidat n'est exécuté.

`delivery_evidence.inspect_delivery()` associe une répétition planifiée V1, un
identifiant de run V1 fourni par l'opérateur, l'historique, le rapport de livraison
et le patch de la tâche. Il exige des répertoires source, DATA_DIR et STATE_DIR
séparés et non imbriqués, et valide le dépôt déclaré dans le fichier de tâche.
L'enveloppe `bench-delivery-evidence/v1` est explicitement non admissible pour
une campagne réelle : elle ne constitue ni une attestation d'exécution, ni un
`bench-run/v1` complet. L'identifiant fourni n'est pas une preuve de provenance
indépendante. La commande de campagne réelle demeure désactivée.

```sh
python -m pytest -q tests/test_bench_replay.py tests/test_bench_parity.py \
  tests/test_lot49_tache_fichier.py
```

## Suite nécessaire avant une vraie campagne V1

1. Obtenir NotesCLI (source et commit réel), approuver les 12 tâches et
   les critères indépendants, les seuils, les alias/résolutions de modèle
   et le plafond financier écrit. Ne pas renommer un fixture en preuve.
2. Implémenter un adaptateur V1 dans un conteneur dédié neuf par exécution,
   sans token de forge, sans montage de l'état de production, avec DATA_DIR
   et STATE_DIR privés distincts et une copie contrôlée du commit. Vérifier
   l'identité de départ via `scripts.safe_git.read_git`, et les protections
   du pipeline sans les modifier. Un faux amont déterministe doit d'abord
   être observé ; aucun appel réel sans autorisation et plafond.
3. `v1_evidence.verify_start()` contrôle le commit et la propreté avec
   le lecteur Git durci. `extract_history()` lit les métriques du format
   réel, sans conclure sur la réussite indépendante. La commande du moteur est `python main.py --task-file CHEMIN` (sans
   `--publish`). Vérifier le nom du dépôt déclaré et le chemin de la tâche
   avec le contrat `task_file.py`. Collecter une seule ligne d'historique
   `.pipeline-history.jsonl` du `state_root` isolé et le patch dans
   `DATA_DIR/results/<stem>/`. Lier le véritable identifiant du run à la
   cellule de campagne, et non le remplacer par l'identifiant du manifeste.
4. Le rejeu de contenu hors ligne et l'association aux artefacts sont
   désormais disponibles (voir le complément). Reste à les raccorder à un
   second conteneur indépendant, sans secrets ni réseau, avec critères
   fonctionnels approuvés et inaltérables par l'agent. Observer le périmètre,
   les droits, la restauration de l'arbre d'exécution et les sessions actives ;
   le rejeu de contenu n'établit pas ces garanties. Expurger les traces et
   borner les sorties. Une déclaration booléenne ne constitue pas cette preuve.
5. Ajouter la collecte de métriques réellement observées (identités runtime,
   phases, détail des appels, limites, provenance), les compteurs invalides
   et l'arrêt à plus de 20 %, puis éprouver le budget et la reprise avant
   d'ouvrir un mode réel. T2/T3 nécessitent des observations GitLab/n8n
   distinctes et restent hors exécution locale.

Tant que ces étapes ne sont pas validées, `campaign()` et `collect()`
refusent un corpus réel. V2-L10B reste bloqué par V2-L09. Il n'y a aucun
verdict de parité ni de gain de performance.

## Adaptateur de diagnostic isolé V1 (hors qualification)

`sandbox.prepare_v1()` vérifie l'identité du manifeste et du commit, crée un
bundle local et un certificat TLS éphémère, puis prépare trois répertoires
privés distincts. La commande Docker épinglée par ID d'image local désactive
le réseau externe, les capabilities et le rootfs en écriture. Aucun token
hôte n'est transmis, aucun état de production ni socket Docker n'est monté.
Le lanceur `fixture_forge.py` reconstruit une copie de travail et une forge Git
HTTPS en boucle locale. La forge sert les objets en lecture seule ; elle ne simule pas l'API GitLab.
Le fournisseur candidat est décrit dans la section suivante. Utiliser uniquement un clone dont
**tout l'historique** a été revu et une image locale auditée sans secrets
embarqués. Le bundle a une limite après génération (prévoir quota disque).

```sh
python -m benchmarks.parity.sandbox --manifest /recette/manifest.json \
  --corpus-root /recette/corpus --run ID_REPETITION \
  --source /recette/source --out /recette/run-neuf \
  --repo-type python --image sha256:ID_IMAGE_COMPLET
```

Cette commande prépare uniquement le plan. L'option explicite
`--execute-offline-diagnostic` exige aussi `--cgroup-delegate`, l'UID 1000 et un Docker local sur une
machine de recette dédiée. Elle ne valide pas une campagne : le profil
production, le proxy et les cgroups restent exigés. Sans environnement
approprié et faux amont observé, le moteur doit refuser de démarrer. Aucune
relance automatique ; suppression du conteneur dans `finally`. Un échec de
nettoyage impose un arrêt humain. Ne jamais exécuter un argv relu depuis un
fichier de résultats. Les entrées et sorties doivent être privées et au repos.

`prepare_functional()` / `run_functional()` créent un autre conteneur avec
la copie candidate exportée par l'oracle de contenu et le script indépendant
approuvé par SHA-256. Les deux montages sont en lecture seule. Le script doit
être préinstallable sans réseau et ne doit pas confondre une erreur d'infra
avec un échec fonctionnel. Son empreinte n'est pas encore liée au manifeste
corpus. Le lanceur relève l'état Docker et le code de sortie sans prétendre
à une attestation d'isolation ou de réussite de bout en bout.

Tests locaux : `python -m pytest -q tests/test_bench_sandbox.py`.
Le test HTTPS utilise un véritable Git sur 127.0.0.1 ; les tests Docker
simulent seulement le client. Le client OpenCode réel, les cgroups et le réseau Docker, la collecte des
sessions et les mesures T1/T2/T3 ne sont pas qualifiés.
Les verrous `campaign()` et `collect()` restent inchangés.

## Faux fournisseur déterministe et diagnostic de transport

`fixture_provider.py` expose un **sous-ensemble candidat** Chat Completions sur
127.0.0.1 uniquement. Le protocole n'a pas été observé avec le binaire OpenCode.
Il ne contacte aucun amont. Réponses fixes pour branche, développement (outil
`write` vers le seul fichier synthétique `/data/<repo>/result.txt`), revue et
commit ; un alias `retry` renvoie 429 puis une réponse fixe. Ce dernier teste
le transport, pas les retries du vrai pipeline. Les verdicts et compteurs de
usage sont synthétiques et ne constituent ni preuve fonctionnelle ni coût IA.
Les messages reçus ne sont ni journalisés ni renvoyés ; les modèles, la taille
et le nombre de requêtes sont bornés. Streaming SSE et JSON sont testés avec
un client HTTP Python réel. La forme des arguments d'outil et la configuration
`@ai-sdk/openai-compatible` restent des hypothèses à confronter au vrai client.

```sh
python -m benchmarks.parity.fixture_provider
python -m pytest -q tests/test_bench_fixture_provider.py tests/test_bench_sandbox.py
```

La première commande exécute deux séries HTTP sur boucle locale et compare
les empreintes de réponse. Elle ne charge ni Docker ni OpenCode. Son rapport
`bench-provider-probe/v1` reste non admissible. Le diagnostic V1 prépare
désormais les deux fixtures (fournisseur et relais) et leurs empreintes,
force les alias synthétiques et désactive le fallback. Il refuse les corpus
non synthétiques. Le relais CONNECT ne résout aucun nom et ne transmet qu'à
la forge TLS locale sur son port exact, avec connexion effective avant le
200 ; les autres destinations sont refusées. Le vrai test Git HTTPS traverse
ce relais avec vérification du certificat. Le confinement réseau Docker et
les cgroups ne sont pas attestés par ce test hôte.

Le diagnostic V1 conserve les contrôles de démarrage et l'appel à
`main.py --task-file` sans `--publish`. L'enveloppe `fixture-provider.json`
sous STATE_DIR ne contient que des compteurs et des statuts synthétiques.
Une sortie 0 sans requête de complétion réussie devient un refus ; le fichier
n'est pas réécrit. L'identité du processus appelant n'est pas attestée (même
UID). Aucun verdict positif de campagne ne découle de ces observations.

### Recette humaine à poursuivre sur une machine de test dédiée

1. Exécuter le probe hôte et les tests ci-dessus ; vérifier les journaux.
2. Vérifier l'ID SHA-256 local de l'image V1 auditée (sans secrets). Pour tester
   seulement le transport HTTP *dans* Docker, sans lancer l'agent :

   ```sh
   IMAGE=sha256:ID_COMPLET_IMAGE_LOCALE
   docker image inspect "$IMAGE" >/dev/null
   docker run --rm --pull=never --network none --read-only --cap-drop=ALL \
     --security-opt=no-new-privileges --user 1000:1000 --pids-limit=64 \
     --memory=256m --cpus=1 --tmpfs /tmp:rw,nosuid,nodev,size=16m \
     --mount "type=bind,src=$PWD/benchmarks/parity/fixture_provider.py,dst=/fixture.py,readonly" \
     --entrypoint python3 "$IMAGE" /fixture.py
   ```

   Ce test ne valide ni le client OpenCode, ni le cgroup du pipeline.
3. Sur une machine jetable, préparer et vérifier un sous-arbre cgroup v2
   dédié à la recette, jamais le cgroup de production ou la racine hôte.
   Voir les contraintes de résidence dans `docker-compose.egress.yml` et
   `Makefile` (`cgroup-setup`). Le montage dédié est maintenant raccordé au
   diagnostic ; voir la recette ci-dessous. **Ne pas exécuter la campagne et
   ne pas désactiver PIPELINE_CGROUP_REQUIRED** pour contourner un refus.
4. Après contrôle indépendant de la délégation, effectuer
   un diagnostic V1 sur une tâche synthétique contenant `result.txt` et
   un critère SHA-256 de `new\n`. Vérifier les requêtes réellement observées,
   le chargement SDK hors ligne, la forme des outils et la réponse du client.
   Vérifier ensuite les scans, les refus, les sessions et le nettoyage sur
   une vraie exécution, puis rejouer le patch dans le second conteneur.
5. Seulement après ces preuves, raccorder l'admission de campagne à des
   observations indépendantes, approuver le vrai corpus NotesCLI et les
   seuils ; aucun test payant sans autorisation et plafond écrit.

Aucun changement de `campaign()` ou `collect()` : les campagnes et mesures
réelles demeurent bloquées. V2-L10A n'est pas qualifié de bout en bout.


## Recette V1 synthétique avec parent cgroup dédié

Le lancement V1 exige un parent v2 exclusif, vide et borné, enfant direct de
`/sys/fs/cgroup`. Le nom contient un identifiant aléatoire de 32 caractères
hexadécimaux : `opencode-bench-<id>` pour cgroupfs ou
`opencodebench<id>.slice` pour systemd. Ne jamais réutiliser le sous-arbre
`opencode-agent.slice` de production. Le lanceur ne provisionne ni ne tue
aucun cgroup hôte, et ne modifie ni Docker ni systemd. Sur une VM Linux
jetable, l'administrateur prépare le sous-arbre selon le pilote indiqué par
`docker info --format '{{.CgroupDriver}} {{.CgroupVersion}}'` :

- cgroup v2 réel, montage hôte RW, namespace hôte complet, noyau avec
  `cgroup.kill`. Parent réservé à cette seule recette et sans processus ni
  enfant. Le répertoire et `cgroup.procs` sont possédés par UID 1000 ;
  prévoir les droits de délégation nécessaires au noyau pour les enfants.
- Limites du **parent**, pas seulement du scope Docker : `cpu.max` au plus
  2 CPU, `memory.max` au plus 4 GiB, `memory.swap.max=0`, `pids.max` au plus
  512. Ces fichiers de contrôle restent root-owned sans écriture groupe/autres.
  Contrôleurs `cpu memory pids` activés dans `cgroup.subtree_control`. Ne pas
  chowner récursivement le sous-arbre (les limites doivent rester protégées).
- Avec systemd, créer/activer une slice dédiée et la maintenir matérialisée
  pendant la recette ; vérifier les limites et la possession après sa
  création. Avec cgroupfs, créer le parent dédié sous la racine déjà configurée
  par l'administrateur. Si le pilote, les contrôleurs ou la possession ne
  conviennent pas, arrêter ; ne pas modifier le daemon de production.
- Utiliser une image V1 locale revue, sans secrets, contenant les dépendances
  OpenCode/ECC nécessaires hors ligne. Le compte UID 1000 doit avoir accès au
  socket Docker local **sur la VM dédiée** (cet accès est privilégié côté hôte).
  Aucun socket Docker n'est transmis au conteneur. Pas de pull, pas de réseau
  externe, pas de montage de la racine cgroup, pas de `--privileged`.

Exécuter en UID 1000 depuis le dépôt, avec un répertoire de sortie neuf et
privé hors du dépôt. La première commande prépare seulement un dépôt Git
synthétique et son manifeste ; `--execute` déclenche réellement Docker :

```sh
IMAGE=sha256:ID_IMAGE_V1_LOCAL_COMPLET
DELEGATE=/sys/fs/cgroup/NOM_DU_PARENT_DEDIE
python -m benchmarks.parity.smoke_recipe --out /recette/preparation-neuve --image "$IMAGE"
python -m benchmarks.parity.smoke_recipe --out /recette/essai-neuf --image "$IMAGE" \
  --execute --cgroup-delegate "$DELEGATE" --timeout 900
```

Le diagnostic utilise le type `docs` (pas d'installation pip/npm) et un
seul fichier `result.txt`. Le second conteneur exécute un oracle indépendant
qui exige exactement ce fichier avec les octets `new\n`. Ce choix ne teste
pas les tests applicatifs de projets Python, Node ou Flutter. Avant l'agent,
la sonde exige la résidence exacte, la possession, la readiness de production,
un vrai attach vérifié dans `/proc/<pid>/cgroup`, la conservation de cette
résidence après `setsid`, `cgroup.kill` et la disparition du groupe témoin.
Le lanceur vérifie ensuite l'absence de processus et de sous-groupes résiduels
après suppression Docker. Un résidu impose l'arrêt et une investigation
humaine ; aucune destruction automatique du parent. Le verrou local de
répertoire ne constitue pas une exclusion distribuée.

Conserver `smoke.json`, `manifest.json`, `run/launch.json`,
`run/state/fixture-cgroup.json`, `run/state/fixture-provider.json`, l'historique
local et le rapport de livraison, ainsi que `functional/functional.json` si
atteint. En cas d'exception, le rapport partiel ne vaut jamais réussite. Les
observations écrites par le même UID dans le conteneur ne sont pas une
attestation indépendante. `smoke_passed=true` (si obtenu sur la vraie machine)
reste une recette synthétique, pas un benchmark, pas une preuve contre toutes
les évasions (notamment la course fork/attach du code de production), et ne
permet pas l'admission d'une campagne. L'oracle fonctionnel ne reçoit pas le
montage cgroup du premier conteneur. La qualification réelle, les canaris et
le corpus NotesCLI restent requis avant toute mesure admissible.

# R12.0 — Installation V2 par défaut, V1 explicite

Base : R11.10 (R11.9 `1557a42beb677eb4f6cdbbd21d30f0ce6fb92517` +
le patch `opencode-V2-R11.10-native-CPU-budget.patch`). Aucun changement
aux moteurs V1/V2, aux permissions, aux règles de confinement, aux délais
ou à la liste des images admises. Pas de promotion production.

## 1. Installer sur un Linux propre

Prérequis : Linux **x86_64/amd64**, Docker local avec cgroup v2 et BuildKit
(et le builder classique pour la petite couche ECC), Git, Make, Python
3.11+, assez de disque et de mémoire pour construire la base historique.
Le compte opérateur doit déjà être autorisé à utiliser Docker. L'installateur
n'installe pas Docker, ne modifie pas son démon, ne fait pas de sudo et ne
supprime aucun conteneur, réseau, volume ou image d'un autre projet. Aucun
jeton IA dans l'environnement. Le premier build nécessite Internet pour
les dépendances de la base et le tarball npm verrouillé ; pas de réseau
pendant la construction de la couche ECC.

```sh
# À partir du vrai dépôt, après avoir commité R12.0 :
git clone <URL_DU_DEPOT>
cd <DEPOT>
make build
make agent-up
make run-agent
```

- `make build` réutilise l'image ECC Linux déjà admise si disponible, sinon
  réutilise une reconstruction de ce commit ou construit l'image locale.
  Le contexte de base est **git archive du commit réel**, jamais les fichiers
  non suivis du poste. La recette historique et ses contrôles stricts servent
  de base technique sous le tag distinct `opencode-v2-r120-base:local`.
  Le tarball npm musl amd64 2.3.0 est téléchargé depuis l'URL du lockfile,
  vérifié en SHA512, puis le binaire ELF extrait est vérifié en SHA256 contre
  l'empreinte déjà qualifiée. Pas de script d'installation npm V2 exécuté.
  La couche ECC est celle de R10.5, en contexte minimal hors réseau. Le build
  vérifie ascendance, UID/GID et entrypoint, version réelle du CLI, version
  ECC et exercice natif emballé `PASS_R105_PACKAGED_OFFLINE`. Le tag final
  `opencode-v2-r120:local` n'est posé qu'après ce contrôle. Un identifiant
  fraîchement reconstruit n'est **pas** automatiquement admis au pipeline.
- `make agent-up` vérifie l'image et expose l'état des ressources exactes.
  Sans profil, aucun service IA n'est démarré. Le runner V2 est éphémère :
  il n'y a pas de serveur Compose V1 à démarrer en arrière-plan.
- `make run-agent` sans profil lance uniquement l'exercice natif hors ligne.
  Avec profil et autorisation explicite, il emprunte le vrai pipeline V2.
  Aucun appel payant ou publication ne sont déclenchés implicitement.
- `make v2-status` donne l'identité, la disponibilité des ressources et la
  situation d'admission. `make smoke-v2` relance l'exercice natif emballé.
  `make build V2_FROM_SOURCE=1` force une reconstruction de la recette
  même si l'image admise existe (pas de suppression de cette dernière).
  `make install-v2` et `make build-v2` sont des alias explicites de V2.

## 2. Exécution d'une tâche réelle

Le verrou R11.4/R11.5 est inchangé. Une image neuve issue des sources peut
être utilisable pour l'exercice hors ligne et rester non admise pour le
pipeline. `OFFLINE_IMAGE_READY` n'est **pas** `READY_FOR_CANDIDATE_RUN`.
Les quatre rôles agent/helper/test/gateway, l'image ECC Linux exacte et
le scanner Linux épinglé sont toujours exigés. Le code ne fabrique aucune
preuve, aucun verrou et aucun identifiant de confiance. La présence du
fournisseur n'est pas testée par le build.

Si les images exactes sont accessibles dans un registre privé, remplir une
copie de `r120-registry.example.json` hors du dépôt avec les vraies références
`registre/equipe/image@sha256:<digest-manifeste>` puis :

```sh
make build V2_REGISTRY_MAP=/chemin/absolu/registry.json
```

Le mécanisme restaure uniquement les images manquantes (pull par digest),
vérifie le digest du registre ET l'ID de configuration Docker attendu
par le verrou historique. Helper et test peuvent désigner la même image.
Le tag local ne remplace pas les pins. Aucun registre n'est supposé exister,
aucun push ni connexion n'est réalisé par l'installateur ; authentifier le
client Docker séparément si nécessaire. **Les références réelles du registre
ne sont pas fournies** : une publication unique des images qualifiées depuis
un environnement qui les possède est nécessaire si l'on choisit cette voie.
Sans registre, la reconstruction ECC est automatisée mais la reconstruction
et la nouvelle admission des autres rôles restent à réaliser avec la recette
R10 et ses preuves de revue par identité (voir R10-finalization.md). Ne pas
remplacer un ID verrouillé par un ID nouvellement construit sans revue.

Le scanner est recherché par le mécanisme R11.4. L'installateur peut aussi
copier celui de l'image ECC vers `$HOME/.local/bin/gitleaks` **uniquement**
si son SHA256 correspond exactement au pin Linux existant, sans écraser un
fichier déjà présent. Si le binaire diffère, le précontrôle reste bloqué.
Aucune installation d'un modèle IA n'est implicite. Le fournisseur compatible
OpenAI doit être configuré sur un réseau Docker bridge `--internal` dédié,
sans ports publiés, conformément à R11.1. Réutiliser Ollama existant ; pas de
nouveau téléchargement ni OmniRoute imposé.

Copier le profil `r113-profile.example.json` hors du dépôt et renseigner le
vrai commit du projet cible, la consigne, les fichiers autorisés et le
fournisseur. Les sorties et le moniteur doivent être neufs et séparés.

```sh
make agent-up V2_CONFIG=/chemin/absolu/profil.json
# Uniquement après READY_FOR_CANDIDATE_RUN, autorisation explicite :
make run-agent V2_CONFIG=/chemin/absolu/profil.json V2_AUTHORIZE=1
```

La première commande fait `pipeline-setup` et `pipeline-check`. La seconde
appelle le chemin natif existant qui refait ses contrôles, sans remplacer
l'identité du candidat par celle du tag local. Le modèle local reste distinct
et l'image source non admise ne sera pas utilisée pour une tâche réelle.

## 3. V1 : commandes et options conservées

```sh
make build RUNTIME=v1
make agent-up RUNTIME=v1
make run-agent RUNTIME=v1
# équivalents :
make build-v1
make agent-up-v1
make run-agent-v1
# Options historiques, sur V1 uniquement :
make agent-up-v1 FLUTTER=1 SCANNER=1
make run-agent-v1 ARGS="--task-file /data/tasks/issue.md"
```

Le tag `opencode-pipeline` et les Dockerfiles/Compose V1 restent identiques.
Les workflows CI de production historiques sélectionnent explicitement V1.
Les cibles spécialisées anciennes (`make smoke`, `make test`, `make lint`,
`make egress-up`, etc.) conservent volontairement leur comportement V1 ;
utiliser `make smoke-v2` pour R12.0. Les cibles de recherche historiques
`opencode-v2-*` restent accessibles et ne désignent pas la nouvelle
installation R12.0. Pas de sélection implicite de V1 si V2 est bloquée. Depuis R12.2, les options V1 `ARGS`, `FLUTTER`, `SCANNER`, `OMNIROUTE`, `ECC_SHIELD_BUILD` et `PERMISSIONS_PROBE` sont refusées sur les commandes V2 principales ; utiliser explicitement V1.

## 4. Validation et limites

Les tests locaux couvrent la sélection Make, les anciennes recettes, les
verrous, les refus de digest ou tarball altéré, le contexte de build, et
l'exercice hors ligne simulé au niveau du client Docker. Ils ne remplacent
pas un vrai build. Qualifier sur Linux propre : `make build V2_FROM_SOURCE=1`,
`make agent-up`, `make run-agent`, relever les IDs et les preuves réelles.
Ne pas supprimer les images qualifiées existantes pour simuler un hôte neuf.
Vérifier que V1 reste utilisable par `make build-v1` et que les autres services
restent inchangés. Ne pas relancer G0–G4 ni appeler un modèle payant.
L'installation complète de bout en bout (nouveau Docker, téléchargements
réels, image neuve, restauration exacte, fournisseur et tâche réelle) reste
à prouver sur l'hôte Linux. Les dépendances APK de la recette V1 restent
celles de l'ancien Dockerfile : l'image de base et les lockfiles sont
épinglés, mais les versions APK ne garantissent pas un ID Docker reproductible.

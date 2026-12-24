# V2 intégrée — exploitation locale dans une VM Linux amd64

## Périmètre

Le Mac est le poste de commande. La VM héberge **tout** le contrôleur V2, le
scanner Linux épinglé, Docker Engine/cgroup v2 et les conteneurs agent/tests.
Aucun socket Docker de macOS, aucun Docker distant, aucun partage de secrets
avec l'agent, aucun repli V1. Les connexions GitLab et fournisseur sont nécessaires
pour une vraie tâche : exécution locale ne signifie pas réseau totalement coupé.
Le mode `vm` ne modifie ni le moteur Actions, ni les règles de publication.

Le backend est indépendant de l'hyperviseur. Sur macOS Big Sur, UTM 4.7.5 est
la dernière version compatible selon sa documentation. Prioriser un système
hôte et un hyperviseur maintenus quand une mise à niveau est possible ; un
ancien hôte n'est pas une plateforme qualifiée de production.

- UTM : https://docs.getutm.app/installation/macos/
- Version 4.7.5 : https://github.com/utmapp/UTM/releases/tag/v4.7.5
- Ubuntu Server 24.04 amd64 : https://releases.ubuntu.com/24.04/
- Docker Engine Ubuntu : https://docs.docker.com/engine/install/ubuntu/
- Redirection UTM : https://docs.getutm.app/settings-qemu/devices/network/port-forwarding/

## 1. Créer la VM (sur le Mac)

Installer UTM compatible avec la version de macOS. Vérifier le téléchargement
de l'ISO Ubuntu Server 24.04 amd64 par les sommes officielles Ubuntu.

Créer une VM Linux **x86_64** avec accélération matérielle si disponible, par
exemple 4 vCPU, 8 Gio de RAM et 60 Gio de disque si le Mac peut les fournir ;
dimensionnement indicatif, pas une preuve de capacité. Laisser suffisamment
de mémoire pour macOS. Installer Ubuntu dans la VM avec un utilisateur normal
(par exemple `operator`) et OpenSSH Server. Ne pas utiliser de dossier hôte
partagé comme espace de travail ni exposer le socket Docker.

Dans les réglages réseau QEMU d'UTM, sélectionner Emulated VLAN et créer une
redirection TCP :

- Host Address : `127.0.0.1` ; Host Port : `2222` (configurable).
- Guest Address : vide ; Guest Port : `22`.

Ne pas exposer le port 22 de la VM sur le LAN. Pas de redirection de l'API
Docker. La VM doit disposer d'un accès sortant aux services autorisés.

## 2. Préparer Ubuntu dans la VM (console VM)

```bash
sudo apt update
sudo apt install git make python3 python3-venv openssh-server ca-certificates curl
sudo systemctl enable --now ssh
```

Installer Docker Engine, Buildx et le plugin Compose depuis le dépôt APT
officiel signé Docker selon le guide ci-dessus. Ne pas utiliser Docker Desktop
dans la VM. Pour un utilisateur dédié, autoriser Docker sans sudo (le groupe
docker donne des privilèges équivalents à root **dans la VM** ; ne pas y ajouter
un utilisateur non fiable) :

```bash
sudo usermod -aG docker "$USER"
```

Se déconnecter puis se reconnecter dans la VM. Vérifier les capacités :

```bash
uname -m
docker context inspect --format '{{.Endpoints.docker.Host}}'
docker info --format 'OS={{.OSType}} ARCH={{.Architecture}} CGROUP={{.CgroupVersion}}'
docker compose version
```

Attendu : `x86_64`, socket Unix local, `OS=linux ARCH=x86_64 CGROUP=2`
(`amd64` également accepté dans Docker). Si cgroup v1 ou Docker inaccessible :
corriger l'infrastructure de la VM avant LIVE. Ne pas contourner le contrôle.

## 3. SSH et transfert privé de la révision

Dans la console VM, afficher l'empreinte de la clé serveur :

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

Sur le Mac, vérifier cette empreinte lors de la première connexion. Si aucune
clé SSH dédiée n'existe, créer une clé (ne pas écraser une clé existante) et
installer seulement sa partie publique dans le compte VM :

```bash
ssh-keygen -t ed25519 -f "$HOME/.ssh/opencode-vm"
ssh-copy-id -i "$HOME/.ssh/opencode-vm.pub" -p 2222 operator@127.0.0.1
ssh -i "$HOME/.ssh/opencode-vm" -p 2222 operator@127.0.0.1
```

Si `ssh-copy-id` n'est pas installé, ajouter la clé publique via la console
Ubuntu à `~/.ssh/authorized_keys` (dossier 0700, fichier 0600).
Le backend impose la vérification stricte de la clé serveur (known_hosts) et
l'authentification non interactive. Charger une clé chiffrée dans l'agent SSH
local si nécessaire ; il n'est jamais transféré à la VM.

Sur le Mac, appliquer les patches dans l'ordre puis committer **uniquement**
les fichiers de code/documentation/tests revus (jamais .env, clés ou fichiers
privés). Vérifier `git status --short` et `git diff --cached` avant le commit.
La recette exige une révision propre, y compris absence de fichiers non suivis
non ignorés. Le bundle Git ne contient que les objets Git committés : vérifier
qu'aucun secret ne figure dans l'historique avant de le transférer.

```bash
git bundle create "$HOME/opencode-v2-vm.bundle" HEAD
scp -i "$HOME/.ssh/opencode-vm" -P 2222 "$HOME/opencode-v2-vm.bundle" operator@127.0.0.1:
```

Dans la VM, pour un nouveau checkout (ne pas écraser un dépôt existant) :

```bash
git clone "$HOME/opencode-v2-vm.bundle" "$HOME/opencode_pipeline"
cd "$HOME/opencode_pipeline"
git rev-parse HEAD
python3 -m venv "$HOME/.venvs/opencode-v2"
. "$HOME/.venvs/opencode-v2/bin/activate"
python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
python -m pip check
```

Le SHA doit correspondre au Mac. Pour une mise à jour, transférer un nouveau
bundle puis créer un checkout frais de cette révision (ne pas écraser un
checkout actif). Aucune copie automatique de code/identifiants par le lanceur.

Configurer dans la VM les **mêmes variables** GitLab, modèles, TDD/ECC,
budgets et autorisations que la configuration éprouvée du workflow Actions.
Créer un fichier `.env` privé et non suivi, ou un fichier hors du checkout
(configurable par `V2_VM_ENV_FILE`).

```bash
umask 077
touch .env
chmod 600 .env
nano .env
```

Ne pas copier les tokens dans la commande, les logs ou Git. Ne pas ajouter
de secrets au bundle. Le modèle et les budgets doivent être réellement
autorisés. Le moteur prépare normalement lui-même les ressources via
`V2_AUTO_PREPARE=true` ; une première exécution peut prendre du temps. Les
tests de développement, si souhaités dans la VM, utilisent
`make test-deps PYTHON=python` séparément.

## 4. Commandes depuis le Mac

Dans le checkout Mac à la **même révision committée** :

```bash
export V2_VM_USER=operator
export V2_VM_REPO=/home/operator/opencode_pipeline
export V2_VM_PORT=2222
export V2_VM_IDENTITY="$HOME/.ssh/opencode-vm"
make run-agent-v2 ISSUE=159 V2_BACKEND=vm
make run-agent-v2 ISSUE=159 V2_BACKEND=vm DRY_RUN=false
make run-agent-v2 ISSUE=159 V2_BACKEND=vm DRY_RUN=false PUBLISH=true
```

Utiliser une issue de test admissible. La première commande lit l'issue depuis
la VM ; la deuxième lance réellement IA/tests sans publier ; la troisième
autorise une MR brouillon. Ne pas lancer les trois simultanément ; ne pas
répéter un LIVE avec publication en l'absence de résultat certain.

| Paramètre | Défaut | Effet |
|---|---|---|
| `V2_BACKEND` | `native` | `native`, `vm`, `auto` : VM seulement après configuration explicite, en LIVE sur hôte non Linux amd64 |
| `V2_VM_USER` | absent | utilisateur VM non root |
| `V2_VM_PORT` | 2222 | port loopback local |
| `V2_VM_REPO` | absent | chemin absolu du checkout VM |
| `V2_VM_PYTHON` | `$HOME/.venvs/opencode-v2/bin/python` côté VM | chemin absolu du venv hors checkout |
| `V2_VM_ENV_FILE` | `.env` de la VM | chemin absolu facultatif, privé et non suivi |
| `V2_VM_IDENTITY` | absent | clé SSH locale facultative, chemin absolu |

Le lanceur vérifie le SHA identique, la propreté du checkout, le venv, les
versions du lock runtime, `pip check` et les imports hors ligne du moteur. Le contrôle
de l'hôte Linux, de Docker local, de cgroup v2, les attestations, les audits
et les tests restent obligatoires. Un verrou privé sérialise les appels VM
via ce backend ; ne pas lancer d'autre contrôleur natif en parallèle dans la
même VM. En cas de coupure SSH, le résultat peut être inconnu après une MR :
aucune relance automatique.

Le chemin du rapport JSON est affiché **dans la VM**. Pour une publication,
un code de sortie 0 exige un rapport PASS avec `published=true`, l'issue
demandée et une URL GitLab de MR valide. Examiner aussi `issue_feedback`,
les rapports de TDD et de revue, les tests et la MR brouillon avant fusion
manuelle. `production_ready=false` reste normal pour le pilote.

## Qualification

La qualification réelle sur Mac + VM nécessite la VM démarrée et configurée,
les accès GitLab et fournisseur et une issue autorisée. Les tests sans réseau
du lanceur vérifient la transmission, les refus, les modes et le rapport MR ;
ils ne prouvent pas une exécution IA ou une publication réelle.

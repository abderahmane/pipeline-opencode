# R12.0 : V2 par défaut ; V1 et son Compose ne sont jamais démarrés implicitement
# par les trois nouvelles commandes. Les anciennes cibles spécialisées restent
# V1, sauf celles explicitement nommées opencode-v2-*, pipeline-* et ecc-*.
RUNTIME ?= v2
ifneq ($(RUNTIME),v1)
ifneq ($(RUNTIME),v2)
$(error RUNTIME doit valoir v1 ou v2)
endif
endif
.DEFAULT_GOAL := build
V2_CONFIG ?=
PIPELINE_ARGS ?= --help
V2_MONITOR_PORT ?= 8787

ifneq ($(origin OPENCODE_WARMUP_SECONDS),undefined)
override OPENCODE_WARMUP_SECONDS := $(value OPENCODE_WARMUP_SECONDS)
export OPENCODE_WARMUP_SECONDS
endif

ifeq ($(RUNTIME),v1)
# Raccourcis Docker. Les tests tournent DANS l'image réelle (voir Dockerfile.test).
IMAGE ?= opencode-pipeline


# Conteneur durci (lot 14, README « Conteneur durci ») : appliqué à smoke et check-config.
# Pour s'en passer : make smoke HARDEN=
# uid/gid 1000 = l'utilisateur node de l'image (vérifié au build).
HARDEN ?= --read-only --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=1024 \
    --tmpfs /tmp:rw,exec,nosuid,nodev,size=1g \
    --tmpfs /home/node:rw,exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=512m

# Lot 22 : options du build, modifiables en ligne de commande.
#   make build ECC_SHIELD_BUILD=warn     (AgentShield ne bloque plus, constats affichés)
#   make build PERMISSIONS_PROBE=warn
ECC_SHIELD_BUILD ?= strict
PERMISSIONS_PROBE ?= strict
# Le Dockerfile fixe le défaut. Si l'opérateur a fourni une valeur,
# Docker la récupère via l'environnement, sans l'interpoler dans la commande.
ifneq ($(origin OPENCODE_WARMUP_SECONDS),undefined)
WARMUP_BUILD_ARG = --build-arg OPENCODE_WARMUP_SECONDS
endif
BUILD_ARGS = $(strip --build-arg ECC_SHIELD_BUILD=$(ECC_SHIELD_BUILD) $(WARMUP_BUILD_ARG) --build-arg PERMISSIONS_PROBE=$(PERMISSIONS_PROBE))

.PHONY: build-agent-flutter build test-image test smoke check-config check-env cgroup-setup lint egress-up egress-reset run-egress check-egress agent-up run-agent check-agent omniroute-up omniroute-logs npm-lock-check logs-up logs-down viewer-test version version-check

# Lot 106 : la COMMANDE de build elle-même est paramétrable. DÉFAUT INCHANGÉ
# (build classique) : tout usage local — make build, make smoke, make test,
# compose, Dockerfile.test — se comporte exactement comme avant. Le job CI
# smoke (.github/workflows/ci.yml) y branche le builder buildx « opencode-ci »
# (driver docker-container — le driver docker par défaut ne sait NI lire NI
# exporter le cache type=gha) avec le cache GitHub Actions : le runner ne
# garde AUCUN cache de couches Docker, chaque run reconstruisait l'image
# ~2,5 Go et rejaouait tous les téléchargements froids (chantier lot 90).
#   make smoke BUILD_COMMAND="docker buildx build --builder opencode-ci \
#     --load --progress=plain --cache-from type=gha \
#     --cache-to type=gha,mode=max,ignore-error=true"
# BUILD_ARGS et -t restent ajoutés ICI (autorité unique du mécanisme) :
# l'appelant CI ne réécrit que la commande, pas la recette.
BUILD_COMMAND ?= DOCKER_BUILDKIT=1 docker build --progress=plain

build:
	$(BUILD_COMMAND) $(BUILD_ARGS) -t $(IMAGE) .

test-image: build
	DOCKER_BUILDKIT=1 docker build -f Dockerfile.test --build-arg BASE_IMAGE=$(IMAGE) -t $(IMAGE)-test .

# pytest et mypy écrivent leurs caches dans /app : l'image de test n'est pas lancée en lecture seule.
test: test-image
	docker run --rm $(IMAGE)-test

smoke: build
	docker run --rm $(HARDEN) $(IMAGE) python3 smoke_test.py

# Sans les volumes des repos, les checks par repo échouent : voir README.
check-config: build
	docker run --rm $(HARDEN) --env-file .env $(IMAGE) python3 main.py --check-config

# Vérification statique du .env (lot 34) : existence, paramètres obligatoires
# présents et non vides, profil de sécurité — sans docker ni accès réseau.
check-env:
	python3 scripts/check_env.py

# Lot 97 : le geste hôte que nomme le détail de « cgroup indisponible ».
# Sans sous-arbre cgroup v2 délégué, TOUTE commande de l'agent est refusée
# (lot 84, échec fermé — exit 126, raison désormais visible dans le log de la
# tâche et au précontrôle, lot 97). La cible crée le sous-arbre (CGROUP_DELEGUE
# lu dans l'environnement puis .env, défaut /sys/fs/cgroup/opencode-agent.slice
# — la même valeur que compose) côté hôte et le rend à l'UID du conteneur
# (1000). Lot 112 (constat runner GitHub : « attach cgroup impossible »,
# EACCES) : le chown du sous-arbre ne suffit PAS — cgroup v2 exige l'écriture
# sur cgroup.procs de l'ancêtre commun source/destination ; si le conteneur
# vit hors du sous-arbre (scope du démon Docker), cet ancêtre est la racine,
# propriété de root. La cible active donc les contrôleurs À LA RACINE ET DANS
# le sous-arbre (la distribution ne descend que d'un niveau par génération),
# et le conteneur doit VIVRE dans le sous-arbre : cgroup_parent des compose
# (CGROUP_PARENT, même valeur que CGROUP_DELEGUE) — les deux variables
# doivent désigner le MÊME sous-arbre.
# doivent désigner le MÊME sous-arbre. Lot 113 (constat du deuxième run réel :
# EACCES à l'attach malgré le sous-arbre chowné et le montage bon — le scope du
# conteneur n'était PAS dedans, cgroup_parent non appliqué au conteneur) : deux
# ceintures supplémentaires — (1) cgroup-parent dans /etc/docker/daemon.json : le
# DÉMON place lui-même tous les conteneurs dans le sous-arbre (indépendant du
# support de cgroup_parent par compose) ; (2) matérialisation de la slice
# (systemctl start) PUIS re-chown : si systemd retouche la slice au premier scope
# créé dedans, l'état vu par l'attach reste 1000:1000. Vérification de résidence :
# cat /proc/self/cgroup dans le conteneur doit montrer .../<slice>/...
# Nécessite sudo (la racine cgroup appartient à root) ; idempotent (mkdir -p +
# chown -R). Aucune exécution DANS le conteneur ne peut faire ce geste : le
# montage et le chown sont des opérations de l'hôte. Vérification ensuite :
# make check-agent doit afficher « cgroup : sous-groupe créé puis supprimé …
# filet opérationnel ». Lot 98 : la racine honore PIPELINE_CGROUP_ROOT
# (environnement puis .env, défaut /sys/fs/cgroup — la même variable que le
# code, cgroups.configured_root) et un hôte SANS cgroup v2 est NOMMÉ — cgroup
# v1 détecté (hiérarchies memory/pids/systemd) : la délégation y est
# impossible, le message écrit la sortie de secours (PIPELINE_CGROUP_REQUIRED=
# false dans .env.agent) au lieu d'un renvoi à la doc seule. L'échec reste
# fermé : exit 1 dans les deux branches, sudo jamais atteint.
cgroup-setup:
	@set -e; \
	root=$${PIPELINE_CGROUP_ROOT:-$$(sed -n 's/^PIPELINE_CGROUP_ROOT=//p' .env 2>/dev/null | tail -1 | tr -d '"')}; \
	root=$${root:-/sys/fs/cgroup}; \
	if [ ! -f "$$root/cgroup.controllers" ]; then \
	  if [ -d "$$root/memory" ] || [ -d "$$root/pids" ] || [ -d "$$root/systemd" ]; then \
	    echo "ECHEC : hôte cgroup v1 détecté sous $$root (hiérarchies memory/pids/systemd) — la délégation cgroup v2 y est IMPOSSIBLE : exécutez le pipeline sur un hôte cgroup v2, ou posez PIPELINE_CGROUP_REQUIRED=false dans .env.agent en le sachant (filet limité à killpg+subreaper, décision tracée en warning) — cf. GUIDE_EXPLOITATION.md § 7" >&2; \
	  else \
	    echo "ECHEC : cgroup v2 indisponible sur l'hôte ($$root/cgroup.controllers absent) — créez un sous-arbre délégué côté hôte et pointez CGROUP_DELEGUE dessus (relancez cette cible une fois le montage en place), ou posez PIPELINE_CGROUP_REQUIRED=false dans .env.agent en le sachant — cf. GUIDE_EXPLOITATION.md § 7" >&2; \
	  fi; \
	  exit 1; \
	fi; \
	delegue=$${CGROUP_DELEGUE:-$$(sed -n 's/^CGROUP_DELEGUE=//p' .env 2>/dev/null | tail -1 | tr -d '"')}; \
	delegue=$${delegue:-/sys/fs/cgroup/opencode-agent.slice}; \
	echo "sous-arbre délégué : $$delegue — création, contrôleurs, chown 1000:1000 (sudo)"; \
	sudo mkdir -p "$$delegue"; \
	echo "+cpu +memory +pids" | sudo tee "$$root/cgroup.subtree_control" > /dev/null || true; \
	echo "+cpu +memory +pids" | sudo tee "$$delegue/cgroup.subtree_control" > /dev/null || true; \
	if command -v systemd-run >/dev/null 2>&1 && [ -d /run/systemd/system ]; then \
	  sudo systemd-run --unit=opencode-agent-keeper --slice="$$(basename "$$delegue")" sleep infinity 2>/dev/null \
	    && echo "gardien de slice actif (opencode-agent-keeper) — matérialisation durable (systemd ne recycle pas une slice peuplée)" \
	    || echo "gardien non démarré (déjà actif ?) — la vérification de possession ci-dessous reste bloquante"; \
	else \
	  echo "systemd absent — pas de gardien ; la vérification de possession ci-dessous reste bloquante"; \
	fi; \
	sudo chown -R 1000:1000 "$$delegue"; \
	uid_dir=$$(sudo stat -c %u "$$delegue" 2>/dev/null || echo '?'); \
	uid_procs=$$(sudo stat -c %u "$$delegue/cgroup.procs" 2>/dev/null || echo '?'); \
	echo "possession (lot 115) : $$delegue uid=$$uid_dir, cgroup.procs uid=$$uid_procs (attendu : 1000)"; \
	if [ "$$uid_dir" != "1000" ] || [ "$$uid_procs" != "1000" ]; then \
	  echo "ECHEC : le sous-arbre $$delegue n'appartient pas à l'UID du conteneur après chown (uid=$$uid_dir, cgroup.procs uid=$$uid_procs) — l'attach cgroup sera refusé dans le conteneur (ancêtre commun non possédé, EACCES garanti) : vérifiez le gardien (systemctl status opencode-agent-keeper) et re-posez le chown" >&2; \
	  exit 1; \
	fi; \
	echo "contrôleurs racine : $$(cat $$root/cgroup.subtree_control 2>/dev/null) — sous-arbre : $$(cat $$delegue/cgroup.subtree_control 2>/dev/null)"; \
	echo "alignement compose : cgroup_parent=$${CGROUP_PARENT:-opencode-agent.slice} et CGROUP_DELEGUE=$$delegue doivent désigner le MÊME sous-arbre (lot 112 : le conteneur vit DANS le sous-arbre, l'ancêtre commun d'un attach est chowné 1000)"; \
	echo "placement (lot 113) : dans le conteneur, cat /proc/self/cgroup doit montrer .../$$(basename "$$delegue")/... — sinon cgroup_parent n'est pas appliqué au conteneur : docker info pour le pilote, cgroup-parent=$$(basename "$$delegue") dans /etc/docker/daemon.json (redémarrer docker)"; \
	echo "prêt — vérification : make check-agent (attendu : « cgroup : attach vérifié … filet opérationnel »)"

# lint Ruff dans l'image de test (lot 13)
lint: test-image
	docker run --rm $(IMAGE)-test python3 -m ruff check .

# Réseau sortant filtré (lot 15) : proxy Squid + réseau Docker interne (docker-compose.egress.yml)
COMPOSE_EGRESS = docker compose -f docker-compose.egress.yml

# Lot 96 : nom du projet compose — DOIT égaler `name:` en tête de
# docker-compose.egress.yml : conteneurs et réseaux créés par compose portent
# le label com.docker.compose.project=<nom>, utilisé par egress-reset pour
# purger l'état du projet sans toucher au reste du démon.
COMPOSE_PROJECT ?= opencode-pipeline

# Lot 96 : récupération d'état compose. Après la mort brutale d'un conteneur
# (kill -9, reboot dur de l'hôte, OOM du démon) ou une interruption (Ctrl-C)
# pendant un up/down antérieur, le démon peut garder un ENDPOINT RÉSEAU
# FANTÔME : `up` échoue « container <id> is not connected to the network … »
# et le nettoyage de compose lui-même échoue sur la suppression du réseau
# (constat opérateur sur `make check-agent`). Purge chirurgicale par labels :
# les conteneurs du projet (tous états) sont supprimés de force — ce qui
# purge leurs endpoints — puis les réseaux, en déconnectant au besoin les
# résidus qu'inspect liste encore. Les VOLUMES nommés (opencode-m2,
# opencode-npm : caches mvn/npm) ne sont JAMAIS touchés, ni ceux d'aucun
# autre projet du démon. La cible est tolérante par construction : elle
# n'échoue jamais et n'a d'effet destructeur que sur l'état du projet
# compose lui-même.
egress-reset:
	@set -e; \
	containers=$$(docker ps -aq --filter "label=com.docker.compose.project=$(COMPOSE_PROJECT)" 2>/dev/null || true); \
	networks=$$(docker network ls --filter "label=com.docker.compose.project=$(COMPOSE_PROJECT)" --format "{{.Name}}" 2>/dev/null || true); \
	if [ -n "$$containers" ]; then echo "purge des conteneurs du projet : $$containers"; docker rm -f $$containers; fi; \
	for n in $$networks; do \
	  residues=$$(docker network inspect -f '{{range .Containers}}{{.Name}} {{end}}' "$$n" 2>/dev/null || true); \
	  for c in $$residues; do docker network disconnect -f "$$n" "$$c" 2>/dev/null || true; done; \
	  docker network rm "$$n" 2>/dev/null || echo "AVERTISSEMENT : réseau $$n non supprimable (endpoint fantôme persistant) — redémarrez le démon Docker puis relancez"; \
	done; \
	echo "état compose $(COMPOSE_PROJECT) réinitialisé — relancez make egress-up (ou check-agent)"

# En cas d'echec de build ou de reseau, ne pas purger les autres services.
# egress-reset reste une operation destructive MANUELLE apres diagnostic.
# Pas de --remove-orphans : les autres overlays partagent le projet Compose.
egress-up:
	@$(COMPOSE_EGRESS) up -d --build egress-proxy || { \
	  echo 'Echec egress-up : aucun reset automatique (diagnostiquer avant make egress-reset)' >&2; \
	  exit 1; \
	}

run-egress: build egress-up
	$(COMPOSE_EGRESS) run --rm pipeline

check-egress: build egress-up
	$(COMPOSE_EGRESS) run --rm pipeline python3 main.py --check-config

# Conteneur IA séparé (lot 16) : service agent sans GITLAB_TOKEN (docker-compose.agent.yml)
COMPOSE_AGENT = $(COMPOSE_EGRESS) -f docker-compose.agent.yml
# Projets Flutter : make check-agent FLUTTER=1 (agent sur image Debian, docker-compose.flutter.yml)
FLUTTER ?=
ifeq ($(FLUTTER),1)
COMPOSE_AGENT += -f docker-compose.flutter.yml
AGENT_IMAGE_DEP = build-agent-flutter
endif

# Avec FLUTTER=1, l'image agent Debian est construite avant le démarrage de l'agent (prérequis seul).
agent-up: $(AGENT_IMAGE_DEP)

# Contrôles Semgrep + Trivy : make check-agent SCANNER=1 (service `scanner`, docker-compose.scanner.yml)
SCANNER ?=
OMNIROUTE ?=
ifeq ($(OMNIROUTE),1)
COMPOSE_AGENT += -f docker-compose.omniroute.yml
COMPOSE_AGENT += -f docker-compose.omniroute-dashboard.yml
endif
AGENT_SERVICES = agent
ifeq ($(OMNIROUTE),1)
AGENT_SERVICES += omniroute-dashboard-relay
endif
ifeq ($(SCANNER),1)
COMPOSE_AGENT += -f docker-compose.scanner.yml
AGENT_SERVICES += scanner
endif

# Construit l'image agent Debian ; FLUTTER_VERSION et FLUTTER_SHA256_AMD64 sont exigés.
build-agent-flutter:
	$(COMPOSE_EGRESS) -f docker-compose.agent.yml -f docker-compose.flutter.yml build agent

agent-up: build egress-up
	$(COMPOSE_AGENT) up -d $(AGENT_SERVICES)

# ARGS : arguments de main.py pour ce passage, par exemple
#   make run-agent ARGS="--task-file /data/tasks/api-node.md --publish"
# (le fichier de tâche doit être sous TASKS_DIR, soit <REPOS_DIR>/tasks sur l'hôte = /data/tasks dans le conteneur).
# Sans ARGS : passage normal, inchangé.
ARGS ?=
run-agent: agent-up
	$(COMPOSE_AGENT) run --rm pipeline $(if $(strip $(ARGS)),python3 main.py $(ARGS))

check-agent: agent-up
	$(COMPOSE_AGENT) run --rm pipeline python3 main.py --check-config

# Passerelle IA OmniRoute (service autonome ; pour l’agent : OMNIROUTE=1).
COMPOSE_OMNIROUTE = $(COMPOSE_EGRESS) -f docker-compose.agent.yml -f docker-compose.omniroute.yml -f docker-compose.omniroute-dashboard.yml
omniroute-up: egress-up
	$(COMPOSE_OMNIROUTE) up -d omniroute omniroute-dashboard-relay

omniroute-logs:
	$(COMPOSE_OMNIROUTE) logs -f --tail=100 omniroute

# Lockfile npm recalculé par le vrai npm (lot 16), comme le job CI npm-lock
NODE_IMAGE ?= node:24.16.0-alpine3.22
npm-lock-check:
	docker run --rm -v "$(CURDIR):/src:ro" $(NODE_IMAGE) sh -c 'cp -r /src/docker/npm-tools /tmp/t && cd /tmp/t && cp package-lock.json /tmp/committed.json && npm install --package-lock-only --ignore-scripts --no-audit --no-fund && node compare-lock.js /tmp/committed.json package-lock.json && node sync-args.js --check package-lock.json /src/Dockerfile'

# Visualiseur sécurisé : service indépendant, pas de .env du pipeline dans le conteneur.
COMPOSE_LOGS = docker compose -f docker-compose.logs.yml
logs-up:
	$(COMPOSE_LOGS) up -d logs

logs-down:
	$(COMPOSE_LOGS) down

# Tests JS locaux (pytest seul ne les lance pas), Node 22+ sur Linux.
viewer-test:
	node --check log-viewer.js
	node --test tests/test_*.cjs

# Version de publication (lot 85, PKG-01 ; fichier VERSION au lot 87, PKG-04) :
# source unique = pyproject.toml. `make version` affiche la version ET régénère
# le fichier VERSION (dérivé, jamais édité à la main) ; `make version-check`
# vérifie EN LECTURE SEULE la cohérence pyproject ↔ CHANGELOG (première entrée
# [x.y.z]) ↔ VERSION — il ne régénère plus le fichier qu'il contrôle : un
# contrôle qui corrige ne détecte rien. Le tag git v<version> est posé à la
# main sur le commit de publication (voir GUIDE_EXPLOITATION.md,
# « Publier une version »).
version:
	@python3 -c "import tomllib; v = tomllib.load(open('pyproject.toml', 'rb'))['project']['version']; open('VERSION', 'w', encoding='utf-8').write(v + '\n'); print(v)"

version-check:
	@v=$$(python3 -c "import tomllib; print(tomllib.load(open('pyproject.toml', 'rb'))['project']['version'])"); \
	c=$$(sed -n 's/^## \[\([^]]*\)\].*/\1/p' CHANGELOG.md | head -1); \
	if [ "$$v" != "$$c" ]; then echo "INCOHERENCE : pyproject=$$v CHANGELOG=$$c" >&2; exit 1; fi; \
	if [ ! -f VERSION ]; then echo "INCOHERENCE : fichier VERSION absent (régénérez-le : make version)" >&2; exit 1; fi; \
	f=$$(cat VERSION); \
	if [ "$$v" != "$$f" ]; then echo "INCOHERENCE : pyproject=$$v VERSION=$$f (régénérez-le : make version)" >&2; exit 1; fi; \
	echo "version $$v cohérente avec CHANGELOG et VERSION"

# Pilote OpenCode 2 (EXPERIMENTAL, aucun remplacement V1).
# Base locale V1 requise. L'installation npm V2 peut consommer du réseau si hors cache.
# Surtout : aucune tache de pipeline n'est lancée tant que les plugins ECC V1 ne sont pas portés.
OPENCODE_V2_IMAGE ?= opencode-pipeline-v2-experimental
OPENCODE_V2_VERSION ?= 2.3.0
.PHONY: opencode-v2-lock opencode-v2-lock-check opencode-v2-build opencode-v2-smoke opencode-v2-test opencode-v2-recipe
opencode-v2-lock:
	cd docker/npm-tools-v2 && npm install --package-lock-only --include=optional --ignore-scripts --no-audit --no-fund --registry=https://registry.npmjs.org
	$(MAKE) opencode-v2-lock-check

opencode-v2-lock-check:
	python3 docker/npm-tools-v2/check-lock.py

opencode-v2-build: opencode-v2-lock-check
	@test "$(OPENCODE_V2_IMAGE)" != "$(IMAGE)" && test "$(OPENCODE_V2_IMAGE)" != "$(IMAGE):latest" || { echo 'Refus : tag V2 identique a V1' >&2; exit 1; }
	@docker image inspect $(IMAGE) >/dev/null || { echo 'Image V1 absente : construire V1 separement' >&2; exit 1; }
	DOCKER_BUILDKIT=1 docker build --pull=false -f Dockerfile.opencode-v2 --build-arg BASE_IMAGE=$(IMAGE) --build-arg OPENCODE_V2_VERSION=$(OPENCODE_V2_VERSION) --label "pipeline.v2.revision=$$(if [ -z "$$(git status --porcelain --untracked-files=all)" ]; then git rev-parse HEAD; else echo uncommitted; fi)" --label "pipeline.v2.lock-sha256=$$(python3 -c 'import hashlib; print(hashlib.sha256(open("docker/npm-tools-v2/package-lock.json","rb").read()).hexdigest())')" -t $(OPENCODE_V2_IMAGE) .

opencode-v2-smoke:
	@docker image inspect $(OPENCODE_V2_IMAGE) >/dev/null || { echo 'Image V2 absente : make opencode-v2-build' >&2; exit 1; }
	docker run --rm --network none $(HARDEN) --env OPENCODE_RUNTIME=v2 --env AGENT_PERMISSIONS_ENABLED=true --env AGENT_ALLOW_GIT_WRITE=false $(OPENCODE_V2_IMAGE)

opencode-v2-test:
	pytest -q tests/test_opencode_v2.py tests/test_agent_permissions.py tests/test_ecc_v2.py tests/test_native_v2.py tests/test_v2_budget.py tests/test_v2_gateway.py tests/test_validation_v2.py tests/test_v2_http_integration.py tests/test_v2_recipe.py tests/test_v2_runtime_capture.py tests/test_v2_config_observe.py tests/test_v2_wire_probe.py tests/test_v2_permission_probe.py tests/test_v2_contract_capture.py tests/test_v2_contract.py tests/test_v2_session_audit.py tests/test_v2_consolidation_blocks.py tests/test_v2_worktree_guard.py tests/test_v2_r10*.py tests/test_v2_confinement.py tests/test_v2_boundary_probes.py tests/test_v2_run_boundary.py tests/test_v2_image_scan.py

# Report path must be new, preferably outside the source checkout.
opencode-v2-recipe:
	@test -n "$(V2_REPORT)" || { echo 'V2_REPORT required' >&2; exit 1; }
	python3 scripts/v2_recipe.py --image "$(OPENCODE_V2_IMAGE)" --base "$(IMAGE)" --report "$(V2_REPORT)"

# Diagnostic only; keep V2_REPORT and V2_CAPTURE outside the checkout.
.PHONY: opencode-v2-capture
opencode-v2-capture:
	@test -n "$(V2_REPORT)" && test -n "$(V2_CAPTURE)" || { echo 'V2_REPORT and V2_CAPTURE required' >&2; exit 1; }
	python3 scripts/v2_runtime_capture.py --image "$(OPENCODE_V2_IMAGE)" --base "$(IMAGE)" --recipe "$(V2_REPORT)" --out "$(V2_CAPTURE)"

.PHONY: opencode-v2-r10-test
opencode-v2-r10-test:
	python3 -m pytest -q tests/test_v2_r10*.py

# Local ECC V1/V2 compatibility observations (no build, network or model calls).
.PHONY: opencode-v2-ecc-check
opencode-v2-ecc-check:
	python3 scripts/v2_ecc_mac_probe.py --v1-image "$(IMAGE)" --export-ecc

# R11.0 : essai V2+ECC intégré sur l'image R10.5 testée, hors réseau.
# Ce raccourci n'est pas une promotion du profil Docker historique.
.PHONY: ecc-pipeline-v2
ecc-pipeline-v2:
	python3 -m scripts.v2_ecc_joint_mac run

else
# Fresh Linux build or exact admitted registry restore. No model calls.
V2_REGISTRY_MAP ?=
V2_FROM_SOURCE ?=
V2_ENV_FILE ?= .env
# Cgroup du démon Docker visé par V2 : 2 (défaut) ou 1 (choix explicite).
# La valeur passée sur la ligne make ou dans l'environnement prime sur .env.
# Issue (dry-run ou LIVE) hors Linux x86_64 : contrôleur Linux dans Docker, sans
# Python sur l'hôte ni VM supplémentaire. native/vm/auto/docker restent sélectionnables.
V2_HOST_PLATFORM ?= $(shell uname -s 2>/dev/null)-$(shell uname -m 2>/dev/null)
V2_DEFAULT_BACKEND = $(if $(filter-out Linux-x86_64,$(V2_HOST_PLATFORM)),docker,native)
V2_BACKEND ?= $(V2_DEFAULT_BACKEND)
# Fail before running any V2 recipe when a historical option would be ignored.
# Explicit V1 aliases and legacy recipes still forward their options to V1.
V2_ENTRY_TARGETS := build agent-up run-agent check-agent build-v2 install-v2 agent-up-v2 run-agent-v2
ifneq ($(filter $(V2_ENTRY_TARGETS),$(or $(MAKECMDGOALS),build)),)
V1_ONLY_OPTIONS := $(strip $(foreach opt,ARGS FLUTTER SCANNER OMNIROUTE ECC_SHIELD_BUILD PERMISSIONS_PROBE,$(if $(filter-out undefined default,$(origin $(opt))),$(opt))))
ifneq ($(V1_ONLY_OPTIONS),)
$(error Options V1 incompatibles avec V2 : $(V1_ONLY_OPTIONS). Utiliser RUNTIME=v1 ou une cible *-v1)
endif
endif
.PHONY: build agent-up run-agent check-agent smoke-v2 v2-status cgroup-check
build:
	$(PYTHON) -m scripts.v2_install build $(if $(strip $(V2_REGISTRY_MAP)),--registry-map "$(V2_REGISTRY_MAP)",) $(if $(filter 1,$(V2_FROM_SOURCE)),--from-source,)

# No daemon to start on the host: the V2 native runner creates its own
# disposable hardened container when an authorized task is launched.
agent-up: v2-status
ifneq ($(strip $(V2_CONFIG)),)
	$(MAKE) pipeline-setup V2_CONFIG="$(V2_CONFIG)"
	$(MAKE) pipeline-check V2_CONFIG="$(V2_CONFIG)"
else
	@echo 'Image installée ; aucun fournisseur ni tâche démarrés. Pour le pipeline : V2_CONFIG=profil.json.'
endif

# Les valeurs sont transmises par environnement, jamais interpolées dans
# une commande shell. Une issue explicite ne peut pas sélectionner un profil.
run-agent: export V2_LOCAL_ISSUE = $(ISSUE)
# Les autorisations LIVE/publication doivent être explicites sur la ligne make ;
# ne pas hériter d'un ancien DRY_RUN=false ou PUBLISH=true exporté pour V1.
run-agent: export V2_LOCAL_DRY_RUN = $(if $(findstring command line,$(origin DRY_RUN)),$(DRY_RUN),true)
run-agent: export V2_LOCAL_PUBLISH = $(if $(findstring command line,$(origin PUBLISH)),$(PUBLISH),false)
run-agent: export V2_LOCAL_ENV_FILE = $(V2_ENV_FILE)
run-agent: export V2_LOCAL_BACKEND = $(V2_BACKEND)
run-agent:
ifneq ($(strip $(ISSUE)),)
ifneq ($(strip $(V2_CONFIG)),)
	@echo 'ISSUE et V2_CONFIG sont mutuellement exclusifs.' >&2; exit 1
else ifeq ($(strip $(V2_BACKEND)),docker)
	sh scripts/v2_docker_live.sh
else
	$(PYTHON) -m scripts.v2_local_issue
endif
else ifneq ($(strip $(V2_CONFIG)),)
	$(MAKE) pipeline V2_CONFIG="$(V2_CONFIG)" V2_AUTHORIZE="$(V2_AUTHORIZE)"
else
	@echo 'Essai natif hors ligne uniquement. Pour une tâche : V2_CONFIG=profil.json V2_AUTHORIZE=1.'
	$(PYTHON) -m scripts.v2_install smoke
endif

check-agent: agent-up
smoke-v2:
	$(PYTHON) -m scripts.v2_install smoke
v2-status:
	$(PYTHON) -m scripts.v2_install check

cgroup-check:
	$(PYTHON) -m scripts.v2_install cgroup-check

# Preserve the historical CI/dev recipes without accidentally changing the
# Compose image underneath them. Explicit RUNTIME=v1 is recommended.
LEGACY_TARGETS := test-image test smoke check-config check-env cgroup-setup lint egress-up egress-reset run-egress check-egress build-agent-flutter omniroute-up omniroute-logs npm-lock-check logs-up logs-down viewer-test version version-check opencode-v2-lock opencode-v2-lock-check opencode-v2-build opencode-v2-smoke opencode-v2-test opencode-v2-recipe opencode-v2-capture opencode-v2-r10-test opencode-v2-ecc-check ecc-pipeline-v2
.PHONY: $(LEGACY_TARGETS)
$(LEGACY_TARGETS):
	$(MAKE) RUNTIME=v1 $@
endif

# Explicit V2 entry points work even if the operator selected RUNTIME=v1.
.PHONY: install-v2 build-v2 agent-up-v2 run-agent-v2
install-v2 build-v2:
	$(MAKE) RUNTIME=v2 build
agent-up-v2 run-agent-v2:
	$(MAKE) RUNTIME=v2 $(@:-v2=)

# Explicit V1 entry points preserve all historical Make options.
.PHONY: build-v1 agent-up-v1 run-agent-v1 check-agent-v1
build-v1 agent-up-v1 run-agent-v1 check-agent-v1:
	$(MAKE) RUNTIME=v1 $(@:-v1=)

# R11.2 : point d'entrée opérateur V2 (le Compose historique V1 reste distinct).
# PIPELINE_ARGS doit être fourni explicitement ; aucun appel implicite.
.PHONY: pipeline ecc-local-check pipeline-check pipeline-monitor pipeline-setup
pipeline:
ifneq ($(strip $(V2_CONFIG)),)
	$(PYTHON) -m scripts.v2_ecc_launch run --config "$(V2_CONFIG)" $(if $(filter 1,$(V2_AUTHORIZE)),--authorize-local-provider,)
else
	$(PYTHON) -m scripts.v2_ecc_local run $(PIPELINE_ARGS)
endif

pipeline-setup:
	$(PYTHON) -m scripts.v2_ecc_setup --config "$(V2_CONFIG)" --apply

pipeline-check:
	$(PYTHON) -m scripts.v2_ecc_launch check --config "$(V2_CONFIG)"

pipeline-monitor:
	$(PYTHON) -m scripts.v2_ecc_launch monitor --config "$(V2_CONFIG)" --port "$(V2_MONITOR_PORT)"


ecc-local-check:
	$(PYTHON) -m scripts.v2_ecc_local_check

# Integrated V2 (including V2): collect the entire regression suite.
PYTHON ?= python3
PYTEST_ARGS ?= -q
.PHONY: test-v1 test-v2 test-all
test-v1:
	$(MAKE) RUNTIME=v1 test
test-v2 test-all:
	$(PYTHON) -m pytest $(PYTEST_ARGS) tests scripts/ecc_v2_port

# Explicit operator action, never write to system-managed Python.
.PHONY: test-deps
test-deps:
	$(PYTHON) -c "import sys; sys.exit(0 if sys.prefix != sys.base_prefix else 'Environment virtuel requis')"
	$(PYTHON) -m pip install --require-hashes --only-binary=:all: -r requirements-dev.lock
	$(PYTHON) -m pip check

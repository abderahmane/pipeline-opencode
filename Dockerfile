# Base vérifiée sur le registre ; l'index multi-architecture est immuable par digest.
# Un tag, même versionné, peut être republié : ne pas le traiter comme une empreinte.
FROM node:24.16.0-alpine3.22@sha256:191c9f0080fcbbc6547a85dc0ff7988072214a355aabdc1d2ec55a7dae5eea8a

ARG OPENCODE_AI_VERSION=1.18.34

# git, tini : déjà présents dans l'image de base
# python3, py3-pip : pour le pipeline lui-même
# openjdk21, maven, gradle : pour tester les projets Spring Boot (Maven) et Gradle
# chromium : pour "npm test -- --browsers=ChromeHeadless" (Angular/Karma)
# ripgrep : utilisé par opencode (outils grep/glob, chargement des skills ECC). S'il n'est pas dans le PATH,
# opencode tente de télécharger le sien dans son dossier de données : impossible derrière le proxy filtré, ou
# binaire d'une autre architecture si ce dossier est partagé avec la machine hôte (« ripgrep execution failed »).
# opencode-ai reste un paquet npm -> Node.js est toujours nécessaire en runtime,
# mais n8n n'est plus installé du tout : c'est bien ça, l'indépendance recherchée.
#
# Ces paquets ne sont PAS pinnés à une version exacte (ex: git=2.45.2-r0) :
# épingler une version apk inexistante dans le dépôt fait échouer tout le
# build, et je ne peux pas générer ces numéros sans les avoir vérifiés
# directement contre le vrai dépôt Alpine. Épingler l'image de base (ci-dessus,
# à alpine3.22) limite déjà beaucoup la dérive : ce dépôt ne reçoit que des
# correctifs de sécurité, pas de nouvelles versions majeures.
#
# Pour un pinning strict de CES paquets précis : ./scripts/pin-apk-versions.sh
# (interroge le vrai dépôt apk via l'image de base et génère la ligne exacte)
RUN apk add --no-cache git tini python3 py3-pip openjdk21 maven gradle chromium ripgrep

ENV CHROME_BIN=/usr/bin/chromium-browser
ENV PUPPETEER_SKIP_CHROMIUM_DOWNLOAD=true

# --- Outils npm figés par lockfile (lot 14) ----------------------------------------
# opencode-ai, ecc-universal, ecc-agentshield ET leurs 81 dépendances sont figés par
# docker/npm-tools/package-lock.json (version et empreinte de chaque archive) et installés par
# `npm ci`, qui échoue si une archive ne correspond pas. Scripts d'installation désactivés, sauf
# celui d'opencode-ai (il installe le binaire de la plateforme), relancé explicitement.
# /opt/npm-tools appartient à root : l'agent ne peut pas modifier ces outils.
# check-lock.js fait échouer le build si le lockfile ne correspond pas aux ARG ci-dessous.
# Changer de version : modifier docker/npm-tools/package.json et ces ARG, puis
#   cd docker/npm-tools && npm install --package-lock-only --ignore-scripts
#   npm view <paquet>@<version> dist.integrity   (valeur des ARG *_SHA512)
ARG OPENCODE_AI_SHA512=sha512-9WUS2T0t4HHDVzXvuwTHF0nvhXvZ9mQ0r+ozCvKdJu0LVoQpOzqAW4qWTC3ygNc5Oedcc7j+Oct24JYlQYnySA==
ARG ECC_VERSION=2.2.3
ARG ECC_SHA512=sha512-2xDcL0lCJ9O7GTGm5fNqEZuuWsJOkvIi68/QWTho3DbKFta02EoycXFQh7TCrp4M4YFur0vKQOlOon4jgmJ55A==
ARG AGENTSHIELD_VERSION=1.6.0
ARG AGENTSHIELD_SHA512=sha512-lpeHG96DtEn7ofq7Iiyvq29piQOwParaiZOdDB206i4ZeCL4yjwT6xN5BSGI4yhCEAN0eO0f9F9hxHLBuRqf/g==
ENV NPM_TOOLS_DIR=/opt/npm-tools
COPY docker/npm-tools/package.json docker/npm-tools/package-lock.json docker/npm-tools/check-lock.js /opt/npm-tools/
RUN cd /opt/npm-tools \
 && npm ci --omit=dev --ignore-scripts --no-audit --no-fund \
 && npm rebuild opencode-ai --foreground-scripts \
 && node check-lock.js \
 && for b in opencode ecc ecc-install agentshield; do \
      ln -sf "/opt/npm-tools/node_modules/.bin/$b" "/usr/local/bin/$b"; \
    done \
 && ls -l /usr/local/bin/opencode \
 && readlink -f /usr/local/bin/opencode \
 && test -x "$(readlink -f /usr/local/bin/opencode)"

# --- ECC (github.com/affaan-m/ECC) pour OpenCode -----------------------------
# Paquet npm `ecc-universal`, version figée. Il contient déjà le plugin OpenCode
# compilé (.opencode/dist) : pas de `npm run build:opencode` à faire ici.
# `ecc-install` est le binaire Node de l'installeur, lancé directement :
# install.sh exige bash, absent d'Alpine.
#
# Installé dans /opt/ecc/opencode, que l'image désigne par OPENCODE_CONFIG_DIR :
# opencode charge ce dossier EN PLUS de ~/.config/opencode. Le volume monté sur
# ~/.config/opencode (identifiants du fournisseur IA) ne masque donc pas ECC.
# Le dossier appartient à root : l'agent (USER node) peut le lire, mais pas
# désactiver les hooks d'ECC en réécrivant sa propre config.
#
# La construction échoue si les commandes appelées par le pipeline
# (plan, tdd, code-review, security, build-fix) ou le plugin compilé manquent.
# Image sans ECC : docker build --build-arg ECC_VERSION= .
#
# Lot 95 : opencode (>= 1.18) maintient à CHAQUE démarrage un .gitignore dans chaque
# répertoire de config, dont $OPENCODE_CONFIG_DIR (config.ts ensureGitignore : écrit
# « node_modules / package.json / package-lock.json / bun.lock / .gitignore » SI
# ABSENT ; une erreur d'écriture qui n'est pas « PermissionDenied » est FATALE,
# Effect.orDie). Au build, le dossier (root) est sur un FS inscriptible : l'écriture
# échoue EACCES, avalée — build vert. Au runtime durci (--read-only, make smoke, job
# CI, compose agent : read_only + volume :ro), elle échoue EROFS : non avalée,
# opencode meurt au premier `opencode debug config` (« Unknown: FileSystem.writeFile
# /opt/ecc/opencode/.gitignore », constat réel). Le printf crée donc le fichier que
# opencode veut maintenir — il ne réécrit JAMAIS un .gitignore existant : plus aucune
# écriture n'est tentée, quel que soit le système de fichiers. Un volume hôte monté
# sur /opt/ecc/opencode doit le fournir aussi (smoke test : échec fermé, lot 95).
ENV OPENCODE_CONFIG_DIR=/opt/ecc/opencode
RUN mkdir -p "$OPENCODE_CONFIG_DIR" \
 && if [ -n "$ECC_VERSION" ]; then \
      ecc-install --target opencode --profile full --enable-hooks \
      && test -f "$NPM_TOOLS_DIR/node_modules/ecc-universal/.opencode/dist/index.js" \
      && for c in plan tdd code-review security build-fix; do \
           [ -f "$OPENCODE_CONFIG_DIR/command/$c.md" ] \
           || [ -f "$OPENCODE_CONFIG_DIR/commands/$c.md" ] \
           || grep -qsE "\"$c\"[[:space:]]*:" "$OPENCODE_CONFIG_DIR/opencode.json" "$OPENCODE_CONFIG_DIR/opencode.jsonc" \
           || { echo "ECC installé, mais la commande opencode '$c' est introuvable dans $OPENCODE_CONFIG_DIR" >&2; exit 1; }; \
         done; \
    fi \
 && printf 'node_modules\npackage.json\npackage-lock.json\nbun.lock\n.gitignore' > "$OPENCODE_CONFIG_DIR/.gitignore"

# --- AgentShield (paquet npm ecc-agentshield) --------------------------------
# Scan déterministe de la config d'agent de chaque repo avant l'IA (ECC_AGENTSHIELD_ENABLED).
# Version figée ; binaire `agentshield` (Node >= 20 : OK avec node:24).
# AGENTSHIELD_NO_CTA=1 : pas de pied de page promotionnel dans les rapports.
# Image sans AgentShield : docker build --build-arg AGENTSHIELD_VERSION= .
# (le paquet reste installé par le lockfile, mais n'est plus exigé ni utilisé)
ENV AGENTSHIELD_VERSION=${AGENTSHIELD_VERSION} \
    AGENTSHIELD_NO_CTA=1
RUN if [ -n "$AGENTSHIELD_VERSION" ]; then \
      command -v agentshield >/dev/null \
      || { echo "ecc-agentshield installé, mais le binaire 'agentshield' est introuvable" >&2; exit 1; }; \
    fi

# --- AgentShield sur la config ECC de l'image (au build ; lots 12 et 26) ----------------
# Rapport brut conservé. Seuls les SHA-512 du lockfile ECC identique à la référence
# du paquet npm vérifié sont neutralisés par shield_policy.py. Aucun ignore global.
# Critiques restantes / erreur du scan ou de la politique : échec en strict.
COPY opencode_pipeline/shield_policy.py /opt/ecc/shield_policy.py
ARG ECC_SHIELD_BUILD=strict
RUN case "$ECC_SHIELD_BUILD" in strict|warn|off) ;; *) echo "ECC_SHIELD_BUILD invalide" >&2; exit 1 ;; esac; \
    if [ -n "$ECC_VERSION" ] && [ -n "$AGENTSHIELD_VERSION" ] && [ "$ECC_SHIELD_BUILD" != "off" ]; then \
      rc=0; agentshield scan --path "$OPENCODE_CONFIG_DIR" --format json > /opt/ecc/agentshield-report.raw.json || rc=$?; \
      policy_rc=0; python3 /opt/ecc/shield_policy.py \
        --raw /opt/ecc/agentshield-report.raw.json \
        --output /opt/ecc/agentshield-report.json \
        --root "$OPENCODE_CONFIG_DIR" \
        --reference "$NPM_TOOLS_DIR/node_modules/ecc-universal/.opencode/package-lock.json" \
        --scan-rc "$rc" || policy_rc=$?; \
      if [ "$policy_rc" -eq 2 ]; then \
        echo "AgentShield : constat(s) CRITIQUE(s) non neutralisé(s) dans la config ECC de l'image" >&2; \
        [ "$ECC_SHIELD_BUILD" = "warn" ] || exit 1; \
      elif [ "$policy_rc" -ne 0 ]; then \
        echo "AgentShield : scan/politique impossible (scan=$rc, politique=$policy_rc)" >&2; \
        [ "$ECC_SHIELD_BUILD" = "warn" ] || exit 1; \
      fi; \
    fi

# --- Dépendances des outils ECC (@opencode-ai/plugin) -------------------------------------
# Constat réel (runner GitHub, mode mono-conteneur, sans dossier ECC monté depuis l'hôte) :
# opencode meurt AVANT tout appel de modèle — « Cannot find module
# '@opencode-ai/plugin/tool' from /opt/ecc/opencode/tools/check-coverage.ts » (session
# morte à loop step=0, puis « UnknownError / Unexpected server error », 3 s). Les outils
# ECC (tools/*.ts) importent @opencode-ai/plugin ; ecc-install dépose package.json et
# package-lock.json dans $OPENCODE_CONFIG_DIR mais n'installe PAS node_modules, et au
# runtime opencode ne peut pas l'installer (dossier root, conteneur --read-only). En mode
# agent le dossier hôte monté sur /opt/ecc/opencode (docker-compose.agent.yml) contenait
# déjà node_modules : le défaut restait invisible hors de ce montage.
# Correctif : installation AU BUILD, depuis le lockfile de RÉFÉRENCE livré par le paquet
# ecc-universal (déjà figé par docker/npm-tools/package-lock.json : version + empreinte) ;
# `cmp` refuse un package-lock.json de la config qui en diffère, `npm ci` vérifie
# l'empreinte de chaque archive, scripts d'installation désactivés. Les dépendances vivent
# dans /opt/ecc/deps (root, lecture seule pour l'agent) et $OPENCODE_CONFIG_DIR/node_modules
# n'en est qu'un lien : la config scannée par AgentShield (étape précédente) reste intacte
# et le contrôle d'intégrité ECC_INTEGRITY_CHECK ignore les liens. La résolution est
# PROUVÉE au build (import réel depuis tools/) : un module introuvable échoue le build.
# Image sans ECC : docker build --build-arg ECC_VERSION= . (étape sans effet).
ENV ECC_REFERENCE_DIR=$NPM_TOOLS_DIR/node_modules/ecc-universal/.opencode
RUN if [ -n "$ECC_VERSION" ]; then \
      cmp "$ECC_REFERENCE_DIR/package-lock.json" "$OPENCODE_CONFIG_DIR/package-lock.json" \
      && mkdir -p /opt/ecc/deps \
      && cp "$OPENCODE_CONFIG_DIR/package.json" "$ECC_REFERENCE_DIR/package-lock.json" /opt/ecc/deps/ \
      && (cd /opt/ecc/deps && npm ci --ignore-scripts --no-audit --no-fund --cache /tmp/npm-cache-ecc) \
      && rm -rf /tmp/npm-cache-ecc \
      && ln -s /opt/ecc/deps/node_modules "$OPENCODE_CONFIG_DIR/node_modules" \
      && (cd "$OPENCODE_CONFIG_DIR/tools" && node --input-type=module -e "await import('@opencode-ai/plugin/tool')"); \
    fi

# --- gitleaks (lot 15) : recherche de secrets dans le diff avant le push --------------------
# Binaire Go statique (OK sur Alpine), archive officielle vérifiée par sha256. Changer de version :
# reprendre les deux empreintes dans gitleaks_<version>_checksums.txt de la release GitHub.
# Image sans gitleaks : docker build --build-arg GITLEAKS_VERSION= .
ARG GITLEAKS_VERSION=8.30.1
ARG GITLEAKS_SHA256_AMD64=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
ARG GITLEAKS_SHA256_ARM64=e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080
ARG TARGETARCH
ENV GITLEAKS_VERSION=${GITLEAKS_VERSION}
# Lot 92 : le téléchargement vit dans docker/install_gitleaks.sh — réessais BORNÉS avec attente
# croissante (une panne DNS de quelques secondes — « wget: bad address 'github.com' », étape 9/17
# du build réel — tuait le build à la première tentative, silencieuse), diagnostic complet
# (tentatives, piste DNS, échappatoire ci-dessus) et échec FERMÉ si gitleaks reste indisponible.
# La garde sha256 de la release officielle est inchangée (elle vit dans le script). Testable sans
# docker ni réseau : python3 -m pytest tests/test_lot92_gitleaks_reseau.py
COPY docker/install_gitleaks.sh /tmp/install_gitleaks.sh
RUN sh /tmp/install_gitleaks.sh /usr/local/bin && rm -f /tmp/install_gitleaks.sh

WORKDIR /app
COPY requirements.lock .
# --break-system-packages : nécessaire sur Alpine récent (PEP 668, python "externally managed")
RUN pip install --break-system-packages --no-cache-dir --require-hashes --only-binary=:all: -r requirements.lock

COPY opencode_pipeline/ ./opencode_pipeline/
COPY main.py smoke_test.py debug_task.py watchdog.py log-viewer.js ./

EXPOSE 7000

# .m2 / .npm : points de montage des caches Maven/npm (un volume nommé y reprend le propriétaire node).
# uid:gid 1000:1000 : attendu par le tmpfs /home/node du conteneur durci (Makefile, README).
RUN mkdir -p /home/node/.local/share/opencode \
             /home/node/.local/state \
             /home/node/.config/opencode \
             /home/node/.m2 \
             /home/node/.npm \
 && chown -R node:node /home/node /app \
 && [ "$(id -u node):$(id -g node)" = "1000:1000" ]
USER node

# Identité des commits : git la lit directement dans ces variables (elles priment
# sur toute config). Valeur par défaut NEUTRE — plus d'identité personnelle écrite
# dans l'image. Pour signer les commits de la pipeline autrement, définis les quatre
# variables GIT_AUTHOR_NAME / GIT_AUTHOR_EMAIL / GIT_COMMITTER_NAME /
# GIT_COMMITTER_EMAIL dans .env (docker run --env-file .env les fait primer).
ENV GIT_AUTHOR_NAME="OpenCode Pipeline" \
    GIT_AUTHOR_EMAIL="opencode-pipeline@localhost" \
    GIT_COMMITTER_NAME="OpenCode Pipeline" \
    GIT_COMMITTER_EMAIL="opencode-pipeline@localhost"

# Échauffement de opencode (lot 91) : le premier lancement complet initialise son
# dossier de données et charge le plugin ECC (81 dépendances) — cela a dépassé les
# 90 s du délai de la sonde de permissions sur un runner GitHub Actions (« timed
# out after 90 seconds », build échoué) alors que l'appel suivant, réchauffé par
# le travail déjà écrit sur disque, passait en quelques secondes. Ici
# l'initialisation prend le temps qu'il faut (aucun délai) et son résultat reste
# dans la couche d'image. `|| true` : cet appel ne décide rien — la sonde strict
# qui suit reste l'autorité (échec fermé, lot 81) ; la sonde a en outre son propre
# réessai après timeout (lot 91) pour les premiers lancements encore plus lents.
RUN opencode debug config >/dev/null 2>&1 || true

# Lot 94 : archiver le HOME chauffé HORS de /home/node. Le conteneur durci
# (make smoke, job CI smoke — variable HARDEN du Makefile) monte /home/node en
# tmpfs VIDE : au runtime cette couche est masquée et l'échauffement ci-dessus
# disparaît — opencode repart froid et le smoke test (sans réseau par
# conception) paie « `opencode debug config` a échoué (code 1) » dès le premier
# run. L'archive vit dans /opt (non masquée) ; smoke_test.py la restaure quand
# le dossier de données manque. cp -a préserve node:node sur le contenu ;
# /opt/opencode-warm appartient à root : l'agent peut la lire, pas l'altérer.
USER root
RUN mkdir -p /opt/opencode-warm && cp -a /home/node/. /opt/opencode-warm/
USER node

# Permissions de l'agent vérifiées au build avec le vrai opencode (lot 12, smoke_test.py --permissions) :
# faux repo sans config, puis avec un opencode.json hostile. `git push --force` doit rester refusé.
# --build-arg PERMISSIONS_PROBE=warn : avertit sans échouer ; off : pas de vérification.
ARG PERMISSIONS_PROBE=strict
RUN [ "$PERMISSIONS_PROBE" = "off" ] || python3 smoke_test.py --permissions --mode "$PERMISSIONS_PROBE"

ENTRYPOINT ["tini", "--"]
# Par défaut : un run ponctuel du pipeline (pensé pour cron/systemd).
# Pour le visualiseur de logs (processus permanent, séparé) :
#   docker compose -f docker-compose.logs.yml up -d logs
# .env.logs requis ; LOG_VIEWER_HOST=0.0.0.0, volumes data/state en lecture seule.
# Port hôte lié à 127.0.0.1 ; voir README pour HTTPS à distance.
CMD ["python3", "main.py"]

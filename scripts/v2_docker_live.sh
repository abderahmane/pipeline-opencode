#!/bin/sh
# Lance une issue V2/V3 dans un contrôleur Linux amd64 jetable (Docker seul).
# Le socket Docker monté donne au contrôleur les droits du démon : c'est la même
# autorité que le moteur natif Linux, qui pilote déjà Docker directement.
set -eu

fail() {
    printf '{"status":"BLOCKED","reason":"%s","published":false,"provider_called":false}\n' "$1"
    exit 1
}

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
# Git Bash / MSYS (Windows) : ne pas réécrire les chemins destinés à Docker, et
# donner au client les chemins de l'hôte sous la forme C:/...
case $(uname -s 2>/dev/null) in
    MINGW*|MSYS*|CYGWIN*)
        export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'
        ROOT=$(cygpath -m "$ROOT") || exit 1
        WINDOWS=1 ;;
    *) WINDOWS=0 ;;
esac
ISSUE=${V2_LOCAL_ISSUE:-}
DRY_RUN=${V2_LOCAL_DRY_RUN:-true}
PUBLISH=${V2_LOCAL_PUBLISH:-false}
ENV_FILE=${V2_LOCAL_ENV_FILE:-.env}
SOCKET=${V2_DOCKER_SOCKET:-/var/run/docker.sock}
IMAGE=${V2_CONTROLLER_IMAGE:-opencode-v2-live-controller:local}
NAME=${V2_CONTROLLER_NAME:-opencode-v2-live-controller}
VOLUME=$NAME-work

case $ISSUE in ''|0*|*[!0-9]*) fail invalid-issue-number ;; esac
case $DRY_RUN in true|false) ;; *) fail invalid-dispatch-boolean ;; esac
case $PUBLISH in true|false) ;; *) fail invalid-dispatch-boolean ;; esac
case $NAME in *[!A-Za-z0-9_.-]*|'') fail invalid-controller-name ;; esac
case $ENV_FILE in
    /*) [ "$WINDOWS" = 0 ] || ENV_FILE=$(cygpath -m "$ENV_FILE") ;;
    [A-Za-z]:*) ;;
    *) ENV_FILE=$ROOT/$ENV_FILE ;;
esac
[ -f "$ENV_FILE" ] || fail operator-env-file-missing
[ -z "${DOCKER_HOST:-}" ] || fail explicit-remote-docker-context-refused
[ -z "${DOCKER_CONTEXT:-}" ] || fail explicit-remote-docker-context-refused
docker info >/dev/null 2>&1 || fail local-docker-unavailable
# Les identifiants d'images admis sont ceux du magasin d'images classique.
case $(docker info --format '{{json .DriverStatus}}') in
    *io.containerd.snapshotter*)
        echo 'Docker Desktop : Settings > General, décocher « Use containerd for pulling and storing images ».' >&2
        fail docker-containerd-image-store-unsupported ;;
esac
if docker container inspect "$NAME" >/dev/null 2>&1; then
    fail live-controller-already-exists
fi

# Images épinglées : tirées par l'hôte, avec les identifiants Docker de l'hôte.
# Un dry-run n'exécute aucune image du pipeline : rien à tirer.
[ "$DRY_RUN" = true ] || for ref in $(sed -n 's/.*"[a-z]*": *"\([^"]*@sha256:[0-9a-f]*\)".*/\1/p' "$ROOT/config/v2-direct/registry-r1221.json" | sort -u); do
    docker image inspect "$ref" >/dev/null 2>&1 \
        || docker pull --platform linux/amd64 "$ref" || fail pinned-image-pull-failed
done

# Base et réseau du build surchargeables (miroir de registre, réseau d'entreprise).
set --
[ -z "${V2_CONTROLLER_BASE:-}" ] || set -- "$@" --build-arg "CONTROLLER_BASE=$V2_CONTROLLER_BASE"
[ -z "${V2_CONTROLLER_BUILD_NETWORK:-}" ] || set -- "$@" --network "$V2_CONTROLLER_BUILD_NETWORK"
DOCKER_BUILDKIT=1 docker build --platform linux/amd64 "$@" \
    -f "$ROOT/Dockerfile.v2-controller" -t "$IMAGE" "$ROOT" || fail controller-build-failed

created=0
cleanup() {
    trap - EXIT INT TERM HUP
    if [ "$created" = 1 ]; then
        docker rm -f -v "$NAME" >/dev/null 2>&1 || true
        # Supprime aussi les fichiers de travail privés d'une exécution coupée.
        docker volume rm "$VOLUME" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

docker volume rm "$VOLUME" >/dev/null 2>&1 || true
docker volume create "$VOLUME" >/dev/null || fail controller-volume-failed
# Même chemin dans le démon et dans le contrôleur : les montages des conteneurs
# frères (proxy de sortie) restent valides sans partage de fichiers de l'hôte.
WORK=$(docker volume inspect --format '{{.Mountpoint}}' "$VOLUME")

# Réglages exportés dans le shell : transmis par NOM, jamais par valeur en argument.
set --
for name in $(env | sed -n 's/^\([A-Z0-9_]*\)=.*/\1/p' | grep -E '^(GITLAB_|V2_|V3_|ECC_|ACCEPTANCE_|DESIGN_REVIEW_|MODEL_|STATUS_LABEL_|TASK_RATE_LIMIT_|OPENCODE_|PIPELINE_CGROUP_|PIPELINE_V2_|GIT_AUTHOR_|OPENROUTER_API_KEY$|REPOS$|ALLOWED_AUTHORS$|GIT_DEFAULT_BRANCH$|ISSUE_PROVENANCE_CHECK$|LOCK_STALE_MINUTES$)' | grep -vE '^V2_(LOCAL_|CONTROLLER_|DOCKER_SOCKET|BACKEND|HOST_PLATFORM|DEFAULT_BACKEND|CONFIG)' ); do
    set -- "$@" -e "$name"
done

# Démon arm64 : les images épinglées sont amd64. Émulation activée par défaut,
# sauf réglage explicite de l'opérateur (shell ou fichier .env).
case $(docker info --format '{{.Architecture}}') in
    aarch64|arm64)
        if [ -z "${V2_ALLOW_AMD64_EMULATION+set}" ] \
            && ! grep -q '^[[:space:]]*\(export[[:space:]][[:space:]]*\)\{0,1\}V2_ALLOW_AMD64_EMULATION=' "$ENV_FILE"; then
            echo 'Démon arm64 : exécution des images linux/amd64 par émulation.' >&2
            set -- "$@" -e V2_ALLOW_AMD64_EMULATION=true
        fi ;;
esac

docker create --name "$NAME" --platform linux/amd64 --init --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --pids-limit "${V2_CONTROLLER_PIDS:-512}" --memory "${V2_CONTROLLER_MEMORY:-2g}" \
    -v "$SOCKET:/var/run/docker.sock" -v "$VOLUME:$WORK" \
    -e "TMPDIR=$WORK" -e "HOME=$WORK" \
    -e "V2_LOCAL_ISSUE=$ISSUE" -e "V2_LOCAL_DRY_RUN=$DRY_RUN" -e "V2_LOCAL_PUBLISH=$PUBLISH" \
    -e "V2_LOCAL_ENV_FILE=$WORK/operator.env" -e "V2_LOCAL_REPORT_COPY=$WORK/summary.json" \
    "$@" "$IMAGE" >/dev/null || fail controller-create-failed
created=1
# Docker 20.10 refuse « docker cp » vers un conteneur en lecture seule : le
# fichier est écrit par l'entrée standard dans le volume.
docker run --rm -i --platform linux/amd64 --read-only \
    --network none \
    --user 0:0 \
    --cap-drop ALL \
    --security-opt no-new-privileges:true \
    -v "$VOLUME:/work" \
    --entrypoint /bin/sh "$IMAGE" \
    -c 'umask 077; cat > /work/operator.env && chmod 600 /work/operator.env' \
    < "$ENV_FILE" \
    || fail controller-config-copy-failed

status=0
docker start -a "$NAME" || status=$?
report=${V2_CONTROLLER_REPORT:-$ROOT/v2-live-report-issue-$ISSUE.json}
if docker cp "$NAME:$WORK/summary.json" "$report" >/dev/null 2>&1; then
    printf 'Rapport LIVE copié : %s\n' "$report"
fi
exit "$status"

#!/usr/bin/env bash
# Met à jour opencode-ai dans l'image : package.json + package-lock.json (docker/npm-tools) et ARG du
# Dockerfile, puis construit l'image. Reprend la procédure du Dockerfile (lot 14) et le garde-fou de
# Renovate (minimumReleaseAge : 7 jours). Sauvegarde aussi les identifiants/la base d'opencode, et peut
# réserver un dossier d'identifiants au conteneur (la base SQLite n'est alors plus partagée avec l'opencode
# de la machine, dont une autre version casse le schéma : « no such column: replacement_seq »).
#
#   scripts/upgrade-opencode.sh --dry-run            # montre la version choisie et les étapes, ne modifie rien
#   scripts/upgrade-opencode.sh                      # dernière stable âgée d'au moins 7 jours, même version majeure
#   scripts/upgrade-opencode.sh --same-minor         # idem, sans changer de version mineure (1.18.x)
#   scripts/upgrade-opencode.sh --version 1.18.34    # version précise
#   scripts/upgrade-opencode.sh --auth-dir-only --dedicated-auth-dir   # SEULEMENT sauvegarde + dossier dédié
#
# Prérequis : node + npm sur la machine, et docker pour `make npm-lock-check` et `make build RUNTIME=v1`.
# Ce script ne touche pas aux conteneurs en cours : recréer `agent` reste à faire une fois le run terminé.
# Les sauvegardes vont dans ~/.opencode-pipeline-backups (hors dépôt : elles contiennent des secrets).
set -euo pipefail

PKG="opencode-ai"
TOOLS="docker/npm-tools"
MIN_AGE_DAYS=7
SCOPE="major"      # major : même version majeure | minor : même version mineure | any : toute version
TARGET=""
DRY=0
BUILD=1
LOCKCHECK=1
FORCE=0
BACKUP=1
DEDICATED=0
NEW_AUTH_DIR=""
AUTH_ONLY=0
BACKUP_ROOT="${PIPELINE_BACKUP_DIR:-$HOME/.opencode-pipeline-backups}"

usage() {
  awk 'NR>1 && /^set -euo/ {exit} NR>1 {sub(/^# ?/, ""); print}' "$0"
  cat <<'EOF'

Options :
  --version X.Y.Z    version précise (stable uniquement, pas de beta)
  --min-age JOURS    âge minimal de la version choisie (défaut : 7)
  --same-minor       reste dans la même version mineure (ex. 1.18.x)
  --allow-major      autorise un changement de version majeure
  --dry-run          affiche le choix et s'arrête
  --no-build         ne lance pas `make build RUNTIME=v1`
  --skip-lock-check  ne lance pas `make npm-lock-check` (sans docker)
  --force            passe outre l'âge minimal (déconseillé : risque de version compromise)
  --no-backup        ne sauvegarde pas le dossier d'identifiants d'opencode
  --dedicated-auth-dir   réserve ~/.opencode-auth-docker au conteneur (copie auth.json seul) et
                         met OPENCODE_AUTH_DIR dans .env
  --auth-dir CHEMIN  comme --dedicated-auth-dir, avec ce dossier
  --auth-dir-only    ne fait que la sauvegarde et le dossier dédié (pas de mise à jour npm)
  -h, --help         cette aide
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --version) TARGET="${2:?--version attend un numéro}"; shift 2 ;;
    --min-age) MIN_AGE_DAYS="${2:?--min-age attend un nombre de jours}"; shift 2 ;;
    --same-minor) SCOPE="minor"; shift ;;
    --allow-major) SCOPE="any"; shift ;;
    --dry-run) DRY=1; shift ;;
    --no-build) BUILD=0; shift ;;
    --skip-lock-check) LOCKCHECK=0; shift ;;
    --force) FORCE=1; shift ;;
    --no-backup) BACKUP=0; shift ;;
    --dedicated-auth-dir) DEDICATED=1; shift ;;
    --auth-dir) NEW_AUTH_DIR="${2:?--auth-dir attend un chemin}"; DEDICATED=1; shift 2 ;;
    --auth-dir-only) AUTH_ONLY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Option inconnue : $1" >&2; usage >&2; exit 2 ;;
  esac
done

case "$MIN_AGE_DAYS" in ''|*[!0-9]*) echo "--min-age doit être un entier" >&2; exit 2 ;; esac

cd "$(dirname "$0")/.."

stamp() { date +%Y%m%d-%H%M%S; }

# Valeur d'une variable : environnement, sinon .env (lu avec grep, jamais « sourcé »). $HOME est développé.
env_value() {
  local key="$1" val=""
  if [ -n "${!key:-}" ]; then
    val="${!key}"
  elif [ -f .env ]; then
    val="$(grep -E "^[[:space:]]*${key}=" .env | tail -1 | sed -E "s/^[[:space:]]*${key}=//; s/^['\"]//; s/['\"][[:space:]]*\$//" || true)"
  fi
  printf '%s' "$val" | sed -e "s#\${HOME}#$HOME#g" -e "s#\$HOME#$HOME#g"
}

current_auth_dir() {
  local v
  v="$(env_value OPENCODE_AUTH_DIR)"
  printf '%s' "${v:-$HOME/.opencode-auth}"
}

ensure_backup_root() { mkdir -p "$BACKUP_ROOT"; chmod 700 "$BACKUP_ROOT"; }

backup_auth_dir() {
  local src="$1" dest
  if [ ! -d "$src" ]; then
    echo "Sauvegarde      : $src n'existe pas, rien à copier."
    return 0
  fi
  dest="$BACKUP_ROOT/opencode-auth-$(stamp)-$$"
  if [ "$DRY" = "1" ]; then
    echo "(--dry-run) sauvegarde : $src -> $dest"
    return 0
  fi
  ensure_backup_root
  cp -a "$src" "$dest"
  chmod 700 "$dest"
  echo "Sauvegarde      : $dest"
  echo "  (si un run est en cours, la copie de opencode.db peut être incohérente ; auth.json est sans risque)"
}

# Remplace (ou ajoute) CLE=valeur dans .env, après en avoir gardé une copie hors du dépôt.
set_env_key() {
  local key="$1" val="$2" tmp bak
  if [ "$DRY" = "1" ]; then
    echo "(--dry-run) .env : $key=$val"
    return 0
  fi
  if [ ! -f .env ]; then
    printf '%s=%s\n' "$key" "$val" > .env
    chmod 600 .env
    echo ".env créé avec $key"
    return 0
  fi
  ensure_backup_root
  bak="$BACKUP_ROOT/env-$(stamp)-$$"
  cp -p .env "$bak"
  chmod 600 "$bak"
  if grep -qE "^[[:space:]]*${key}=" .env; then
    tmp="$(mktemp)"
    awk -v k="$key" -v v="$val" '
      $0 ~ "^[ \t]*" k "=" { if (!done) { print k "=" v; done = 1 } ; next }
      { print }' .env > "$tmp"
    cat "$tmp" > .env      # cat : garde les droits du fichier
    rm -f "$tmp"
    echo ".env            : $key mis à jour (copie de l'ancien : $bak)"
  else
    printf '\n%s=%s\n' "$key" "$val" >> .env
    echo ".env            : $key ajouté (copie de l'ancien : $bak)"
  fi
}

# Dossier réservé au conteneur : seul auth.json y est copié (jamais opencode.db, recréée par opencode).
setup_dedicated_auth_dir() {
  local cur new
  cur="$(current_auth_dir)"
  new="${NEW_AUTH_DIR:-$HOME/.opencode-auth-docker}"
  if [ "$cur" = "$new" ]; then
    echo "OPENCODE_AUTH_DIR pointe déjà vers $new : rien à faire."
    return 0
  fi
  if [ ! -f "$cur/auth.json" ] && [ ! -f "$new/auth.json" ]; then
    echo "auth.json introuvable dans $cur ni dans $new : dossier dédié non créé." >&2
    return 1
  fi
  if [ "$DRY" = "1" ]; then
    echo "(--dry-run) dossier dédié : $new (copie de $cur/auth.json uniquement)"
  else
    mkdir -p "$new"
    chmod 700 "$new"
    if [ -f "$new/auth.json" ]; then
      echo "Dossier dédié   : $new (auth.json déjà présent, conservé)"
    else
      cp "$cur/auth.json" "$new/auth.json"
      chmod 600 "$new/auth.json"
      echo "Dossier dédié   : $new (auth.json copié ; opencode.db sera recréée)"
    fi
  fi
  set_env_key OPENCODE_AUTH_DIR "$new"
  echo "À faire quand AUCUN run n'est en cours :"
  echo "  docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml up -d --no-deps --force-recreate agent"
}

auth_steps() {
  local cur
  cur="$(current_auth_dir)"
  echo "Dossier d'identifiants actuel : $cur"
  if [ "$BACKUP" = "1" ]; then backup_auth_dir "$cur"; fi
  if [ "$DEDICATED" = "1" ]; then
    setup_dedicated_auth_dir
  elif [ "$cur" = "$HOME/.opencode-auth" ] && command -v opencode >/dev/null 2>&1; then
    echo "Conseil : l'opencode de cette machine et celui du conteneur partagent $cur. Une version différente"
    echo "          peut casser la base SQLite. Relance avec --dedicated-auth-dir pour les séparer."
  fi
}

if [ "$AUTH_ONLY" = "1" ]; then
  auth_steps
  exit 0
fi
for f in "$TOOLS/package.json" "$TOOLS/package-lock.json" "$TOOLS/sync-args.js" Dockerfile; do
  [ -f "$f" ] || { echo "Fichier introuvable : $f (lance le script depuis le projet)" >&2; exit 1; }
done
command -v node >/dev/null || { echo "node est requis" >&2; exit 1; }
command -v npm >/dev/null || { echo "npm est requis" >&2; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

current="$(node -p "require('./$TOOLS/package.json').dependencies['$PKG']")"
echo "Version actuelle : $current"

echo "Lecture des versions publiées sur npm…"
npm view "$PKG" time --json > "$TMP/time.json"

# $1 = fichier time.json, $2 = version actuelle, $3 = portée, $4 = âge minimal (jours)
pick_version() {
  node -e '
    const fs = require("fs");
    const [file, cur, scope, age] = process.argv.slice(1);
    const t = JSON.parse(fs.readFileSync(file, "utf8"));
    const sv = (v) => v.split(".").map(Number);
    const cmp = (a, b) => { for (let i = 0; i < 3; i++) if (a[i] !== b[i]) return a[i] - b[i]; return 0; };
    const c = sv(cur), limit = Date.now() - Number(age) * 864e5;
    const ok = Object.entries(t)
      .filter(([v, d]) => /^\d+\.\d+\.\d+$/.test(v) && new Date(d).getTime() <= limit)
      .map(([v]) => sv(v))
      .filter((x) => scope === "any" || (x[0] === c[0] && (scope !== "minor" || x[1] === c[1])))
      .sort(cmp);
    if (!ok.length) process.exit(3);
    console.log(ok.pop().join("."));
  ' "$@"
}

# $1 = fichier time.json, $2 = version : âge en jours (entier), ou vide si inconnue
age_days() {
  node -e '
    const t = JSON.parse(require("fs").readFileSync(process.argv[1], "utf8"));
    const d = t[process.argv[2]];
    if (d) console.log(Math.floor((Date.now() - new Date(d).getTime()) / 864e5));
  ' "$@"
}

if [ -z "$TARGET" ]; then
  TARGET="$(pick_version "$TMP/time.json" "$current" "$SCOPE" "$MIN_AGE_DAYS")" || {
    echo "Aucune version stable de $PKG âgée d'au moins $MIN_AGE_DAYS jour(s) dans cette portée ($SCOPE)." >&2
    exit 3
  }
  echo "Version retenue  : $TARGET (dernière stable âgée d'au moins $MIN_AGE_DAYS jour(s), portée : $SCOPE)"
else
  case "$TARGET" in
    *[!0-9.]*|''|.*|*.|*..*) echo "Version invalide : $TARGET (attendu X.Y.Z, sans beta)" >&2; exit 2 ;;
  esac
  [ "$(printf '%s' "$TARGET" | tr -cd '.' | wc -c | tr -d ' ')" = "2" ] || { echo "Version invalide : $TARGET (attendu X.Y.Z)" >&2; exit 2; }
  age="$(age_days "$TMP/time.json" "$TARGET")"
  [ -n "$age" ] || { echo "La version $TARGET n'existe pas sur npm." >&2; exit 3; }
  echo "Version demandée : $TARGET (publiée il y a $age jour(s))"
  if [ "$age" -lt "$MIN_AGE_DAYS" ] && [ "$FORCE" != "1" ]; then
    echo "Refusé : moins de $MIN_AGE_DAYS jour(s). Attends, ou ajoute --force en connaissance de cause." >&2
    exit 3
  fi
fi

if [ "$TARGET" = "$current" ]; then
  echo "Déjà à jour ($current) : rien à faire."
  exit 0
fi

integrity="$(npm view "$PKG@$TARGET" dist.integrity)"
[ -n "$integrity" ] || { echo "npm ne renvoie pas d'empreinte pour $PKG@$TARGET" >&2; exit 3; }
echo "Empreinte npm    : $integrity"

if [ "$DRY" = "1" ]; then
  auth_steps
  echo "(--dry-run) rien n'a été modifié."
  exit 0
fi

if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  if [ -n "$(git status --porcelain -- "$TOOLS" Dockerfile)" ]; then
    echo "Attention : $TOOLS ou Dockerfile ont déjà des modifications non commitées (elles seront mélangées au diff)." >&2
  fi
fi

# Sauvegarde, restaurée automatiquement si une étape échoue avant la construction de l'image.
BK="$TMP/backup"; mkdir -p "$BK"
cp "$TOOLS/package.json" "$TOOLS/package-lock.json" Dockerfile "$BK/"
CHANGED=1
restore() {
  if [ "${CHANGED:-0}" = "1" ]; then
    echo "Échec : restauration de package.json, package-lock.json et Dockerfile." >&2
    cp "$BK/package.json" "$BK/package-lock.json" "$TOOLS/"
    cp "$BK/Dockerfile" Dockerfile
  fi
  rm -rf "$TMP"
}
trap restore EXIT

echo "→ package.json et lockfile"
( cd "$TOOLS" \
  && npm pkg set "dependencies.$PKG=$TARGET" \
  && npm install --package-lock-only --ignore-scripts --no-audit --no-fund )

echo "→ ARG du Dockerfile"
node "$TOOLS/sync-args.js" "$TOOLS/package-lock.json" Dockerfile
node "$TOOLS/sync-args.js" --check "$TOOLS/package-lock.json" Dockerfile

if [ "$LOCKCHECK" = "1" ]; then
  echo "→ make npm-lock-check (lockfile recalculé avec le npm de l'image)"
  make npm-lock-check
fi

CHANGED=0   # les fichiers sont validés : on ne restaure plus, même si la construction échoue

echo
if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git --no-pager diff --stat -- "$TOOLS" Dockerfile || true
fi

if [ "$BUILD" = "1" ]; then
  echo "→ make build RUNTIME=v1"
  make build RUNTIME=v1
  BUILT="image construite"
else
  BUILT="image NON construite : lance make build RUNTIME=v1"
fi

echo
auth_steps

cat <<EOF

Terminé : $PKG $current → $TARGET ($BUILT ; conteneurs non touchés).
Quand AUCUN run n'est en cours :
  docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml up -d --no-deps --force-recreate agent
  docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml exec agent opencode --version
  docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml exec agent opencode run "dis bonjour"
Retour arrière : git checkout -- $TOOLS Dockerfile && make build RUNTIME=v1   (identifiants : $BACKUP_ROOT)
EOF

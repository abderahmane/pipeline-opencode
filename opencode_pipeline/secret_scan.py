"""Recherche de secrets dans le diff indexé, juste avant le push (gitleaks, lot 15).

stage_changes() n'écarte des fichiers que d'après leur NOM (.env, clés...). Un token écrit en
dur par l'agent dans un `.ts` ou un `application.yml` partirait dans le push : gitleaks lit le
CONTENU de `git diff --cached`.

- La config du repo est ignorée : un `.gitleaks.toml`, un `.gitleaksignore` ou des commentaires
  `gitleaks:allow` écrits par l'agent ne peuvent pas faire taire le scan (règles par défaut de
  gitleaks, --ignore-gitleaks-allow).
- Secret trouvé : rien n'est poussé, l'issue passe en status::error. Le secret n'est jamais
  recopié (--redact ; seuls la règle, le fichier et la ligne sont cités).
- Scan impossible (binaire absent, erreur, timeout) : bloquant aussi si SECRET_SCAN_BLOCKING=true
  (on échoue « fermé »), simple avertissement sinon.

Lot 71 — angles morts de `gitleaks git --staged` fermés. Le mode `git` de gitleaks lit le TEXTE
du patch produit par git : un fichier contenant un octet nul ou déclaré `binary` dans
.gitattributes n'y apparaît que comme « Binary files ... differ » — son contenu n'est JAMAIS
analysé. Et --staged ne voit QUE la différence index↔HEAD : les commits créés PENDANT le run
(harnais de tests, snapshot à committer...) arrivaient dans l'historique poussé sans aucun scan.
Quand `base_branch` est fourni (le pipeline le passe toujours), le scan est donc étendu :
1. les chemins d'image d'arrivée du diff indexé ET du diff `base...HEAD` (tout ce qui sera
   poussé) sont extraits en OCTETS BRUTS depuis l'objet database (`git cat-file --batch`) ;
2. `gitleaks dir` scanne cette extraction : plus aucun classement « binaire » de git ne peut
   masquer un contenu, et les commits créés pendant le run sont couverts.
Les constats des deux passages sont fusionnés (dédupliqués par règle/fichier/ligne). Un échec
de l'extraction ou du passage dir est un échec fermé (comme le reste du scan).

Lot 84 (bloquant sécurité n°3) — l'image d'arrivée ne suffit pas. Le diff net
`base...HEAD` montre l'état FINAL : un secret ajouté puis supprimé dans un commit
intermédiaire de la plage part quand même sur le serveur (cas reproduit par
l'opérateur), invisible du diff net comme de l'index. `git push` transmet CHAQUE
commit : le scan couvre donc désormais TOUS les blobs de TOUS les commits de la
plage `base..HEAD` (`git rev-list --objects` + `git cat-file --batch`, sous-dossier
`historique/` de l'extraction). Même contrat : échec de l'extraction d'historique
= échec fermé.

Lot 86 (SEC-02) — l'extraction écrit chaque blob sous un NOM NEUTRE (b00001,
b00002… sans extension ni arborescence d'origine) : la config par défaut de
gitleaks (useDefault) ignore certaines EXTENSIONS (.png, .bin, .jpg…) — un
secret en clair dans `assets/logo.png` passait les DEUX passes. La correspondance
nom neutre → chemin publié est conservée (paramètre `mapping`) pour traduire les
constats du rapport vers les vrais chemins.

Lot 86 (SEC-03) — un fichier publié qui n'a pas pu être scanné (> 8 Mo, gitlink,
illisible) REFUSE la publication : jusqu'ici il n'était que tracé (log) — un
artefact de 9 Mo contenant un octet nul passait blob hors du diff et hors du
scan dir. Le principe du projet est « le doute bloque » : sauf exception
EXPLICITE de l'opérateur (`STATE_DIR/.pipeline-scan-exceptions`, un chemin par
ligne, tel que cité dans la note), la publication est refusée."""
from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .config import Config
from .git_ops import GitCommandError, validate_branch_name
from .git_ops import run as run_cmd
from .hardening import untrusted_env

logger = logging.getLogger(__name__)

GITLEAKS_BIN = "gitleaks"
EXIT_LEAKS = 3          # --exit-code : distinct du code 1 des erreurs de gitleaks
_MAX_FINDINGS = 10
_DEFAULT_CONFIG = "[extend]\nuseDefault = true\n"

# --- Liste blanche LOCALE (lot 37, optionnel) -----------------------------------------------
# Fichier STATE_DIR/.pipeline-secret-allowlist : un RuleID gitleaks par ligne (commentaires
# #). Un constat dont la règle y figure est toléré SUR CE DÉPLOIEMENT (faux positif connu,
# ex. fixtures de clés de test) : il est injecté dans [allowlist] de la config passée à
# gitleaks. La config du REPO reste ignorée (un `.gitleaksignore` écrit par l'agent ne pèse
# rien) : seul l'opérateur, depuis STATE_DIR, décide de taire une règle.
_RULE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def allowlist_rules(config: Config) -> list[str]:
    """RuleID tolérés localement (liste blanche optionnelle, lot 37). Fichier absent,
    vide ou illisible : liste vide — comportement strictement identique à l'avant."""
    path = config.secret_allowlist_file
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except OSError:
        return []
    rules: list[str] = []
    for line in text.splitlines():
        token = line.split("#", 1)[0].strip()
        if token and _RULE_ID_RE.fullmatch(token) and token not in rules:
            rules.append(token)
    return rules


def _gitleaks_config(rules: list[str]) -> str:
    if not rules:
        return _DEFAULT_CONFIG
    listed = ", ".join("'" + re.escape(rule) + "'" for rule in rules)
    return _DEFAULT_CONFIG + "\n[allowlist]\nrules = [" + listed + "]\n"


def _env_scan() -> dict[str, str]:
    """Environnement des passages gitleaks (lot 86, SEC-01) : untrusted_env() (sans
    secrets) + GIT_NO_REPLACE_OBJECTS=1 — le passage `git` lit l'objet database :
    des refs `refs/replace/*` posées par l'agent ne doivent rien y substituer non
    plus (le pipeline, lui, les ignore pour TOUTES ses commandes via
    _git_child_env, et substitution_git_detectee refuse leur existence)."""
    env = untrusted_env()
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


# --- Clés en clair dans la config opencode du repo (lot 37) ----------------------------------
# opencode.json (racine ou .opencode/) est lisible — et modifiable — par l'IA : une clé de
# provider posée en clair y serait à la fois exposée à l'agent et poussée dans la MR.
# gitleaks ne voit que le DIFF indexé : une clé déjà committée échapperait au scan — d'où
# une lecture directe du fichier courant, indépendante du diff. Les valeurs ne sont JAMAIS
# citées (ni dans la note, ni dans les logs) : seuls le fichier et le chemin de clé le sont.
_OPENCODE_JSON_NAMES = ("opencode.json", "opencode.jsonc")
_SECRET_FIELD_RE = re.compile(
    r"(?i)(?:api[_-]?key|apikey|token|secret|password|passwd|private[_-]?key"
    r"|client[_-]?secret|bearer|credential)",
)
# Valeurs non secrètes tolérées : référence de variable d'environnement, gabarit de
# template, masque d'exemple (xxx...), valeur vide.
_PLACEHOLDER_RE = re.compile(
    r"^(?:\$\{[^}]*\}|\$[A-Z0-9_]+$|\{\{[^}]*\}\}|<[^>]*>|[x*.\-_]{3,})$", re.IGNORECASE,
)
_MAX_OPENCODE_JSON_BYTES = 2 * 1024 * 1024
_MAX_JSONC_FINDINGS = 10
_JSONC_COMMENTS_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)


def _walk_secret_fields(node: Any, path: str, out: list[str], depth: int) -> None:
    """Chemins des clés ressemblant à des secrets portant une valeur littérale."""
    if depth > 6 or len(out) >= _MAX_JSONC_FINDINGS:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            label = f"{path}.{key}" if path else str(key)
            if isinstance(value, str):
                stripped = value.strip()
                if (stripped and _SECRET_FIELD_RE.search(str(key))
                        and not _PLACEHOLDER_RE.match(stripped)):
                    out.append(label)
            else:
                _walk_secret_fields(value, label, out, depth + 1)
    elif isinstance(node, list):
        for index, item in enumerate(node[:50]):
            _walk_secret_fields(item, f"{path}[{index}]", out, depth + 1)


def scan_opencode_json(repo_dir: Path, config: Config) -> SecretScanOutcome | None:
    """Lot 37 : clés en clair dans la config opencode du repo (opencode.json[.c]).

    None si la recherche de secrets est désactivée (SECRET_SCAN_ENABLED=false) ou si
    aucun fichier de config opencode ne porte de clé littérale. Le JSONC (commentaires)
    est analysé après retrait naïf des commentaires : un fichier illisible est ignoré
    (le scan gitleaks du diff reste en place)."""
    if not config.secret_scan_enabled:
        return None
    findings: list[str] = []
    for name in _OPENCODE_JSON_NAMES:
        for path in (repo_dir / name, repo_dir / ".opencode" / name):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")[:_MAX_OPENCODE_JSON_BYTES]
                data = json.loads(_JSONC_COMMENTS_RE.sub("", text))
            except (OSError, ValueError):
                continue
            found: list[str] = []
            _walk_secret_fields(data if isinstance(data, (dict, list)) else {}, "", found, 0)
            relative = path.relative_to(repo_dir).as_posix()
            findings += [f"{relative}:{item}" for item in found]
    if not findings:
        return None
    count = len(findings)
    logger.error("[secrets] %s : %d clé(s) en clair dans la config opencode", repo_dir.name, count)
    listed = "\n".join(f"- `{item}`" for item in findings[:_MAX_FINDINGS])
    if count > _MAX_FINDINGS:
        listed += f"\n- … et {count - _MAX_FINDINGS} autre(s)"
    blocking = config.secret_scan_blocking
    if blocking:
        verdict = ("⛔ Rien n'a été poussé (SECRET_SCAN_BLOCKING=true). Retire la clé de la config "
                   "(variable d'environnement du provider) et révoque-la si elle est réelle, puis remets "
                   "`status::todo`.")
        blocked = f"{count} clé(s) en clair dans la config opencode"
    else:
        verdict = "⚠️ Push NON bloqué (SECRET_SCAN_BLOCKING=false) : vérifie la MR et révoque la clé si elle est réelle."
        blocked = None
    note = (f"🔑 **Clé(s) en clair dans la config opencode** de `{repo_dir.name}` : {count} constat(s).\n\n"
            f"{listed}\n\n{verdict}")
    return SecretScanOutcome(blocked=blocked, note=note, findings=count, scanned=True)


@dataclass
class SecretScanOutcome:
    blocked: str | None = None   # raison du blocage (None : le push peut continuer)
    note: str | None = None      # Markdown pour l'issue (None : rien à signaler)
    findings: int = 0
    scanned: bool = False        # un rapport a bien été lu


def scan_command(repo_dir: Path, work_dir: Path) -> list[str]:
    """Config et fichier d'exceptions pris dans `work_dir` (dossier temporaire), jamais dans le repo."""
    return [
        GITLEAKS_BIN, "git", "--staged", "--no-banner", "--redact", "--log-level", "error",
        "--config", str(work_dir / "gitleaks.toml"),
        "--gitleaks-ignore-path", str(work_dir),
        "--ignore-gitleaks-allow",
        "--report-format", "json", "--report-path", str(work_dir / "report.json"),
        "--exit-code", str(EXIT_LEAKS),
        str(repo_dir),
    ]


def dir_scan_command(work_dir: Path, scan_root: Path) -> list[str]:
    """Lot 71 : passage `gitleaks dir` sur l'extraction des blobs publiés.

    L'extraction est écrite par le PIPELINE dans un dossier temporaire — aucun
    `.gitleaksignore` ni `gitleaks:allow` ne peut s'y trouver, et la config reste
    dans `work_dir` (hors de la racine scannée) : pas de --gitleaks-ignore-path,
    il n'y a rien à ignorer."""
    return [
        GITLEAKS_BIN, "dir", "--no-banner", "--redact", "--log-level", "error",
        "--config", str(work_dir / "gitleaks.toml"),
        "--ignore-gitleaks-allow",
        "--report-format", "json", "--report-path", str(work_dir / "report-dir.json"),
        "--exit-code", str(EXIT_LEAKS),
        str(scan_root),
    ]


def parse_report(text: str) -> list[dict[str, Any]] | None:
    try:
        data = json.loads(text or "[]")
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    return [f for f in data if isinstance(f, dict)]


def format_findings(findings: list[dict[str, Any]], limit: int = _MAX_FINDINGS) -> str:
    """Règle, fichier, ligne et DESCRIPTION de la règle (texte fixe du ruleset
    gitleaks, jamais du contenu du dépôt) : ni `Secret` ni `Match` (même masqués).
    Lot 81 : le contrat est documenté tel quel — la matrice adversariale (B8)
    promettait « règle, fichier et ligne seulement » et ne décrivait pas le code."""
    lines = []
    for f in findings[:limit]:
        where = str(f.get("File") or "?") + (f":{f['StartLine']}" if f.get("StartLine") else "")
        desc = str(f.get("Description") or "")
        lines.append(f"- 🔑 `{f.get('RuleID') or '?'}` dans `{where}`" + (f" — {desc}" if desc else ""))
    if len(findings) > limit:
        lines.append(f"- … et {len(findings) - limit} autre(s)")
    return "\n".join(lines)


def _unavailable(repo_name: str, reason: str, blocking: bool) -> SecretScanOutcome:
    logger.warning("[secrets] %s : recherche impossible (%s)%s", repo_name, reason,
                   " — push bloqué" if blocking else "")
    head = f"🔑 **Secrets** sur `{repo_name}` : recherche impossible ({reason})."
    if blocking:
        return SecretScanOutcome(
            blocked=f"recherche de secrets impossible ({reason})",
            note=f"{head}\n\n⛔ Rien n'a été poussé (SECRET_SCAN_BLOCKING=true). Remets `status::todo` "
                 "une fois gitleaks disponible (voir `--check-config`).",
        )
    return SecretScanOutcome(note=f"{head} Push non bloqué (SECRET_SCAN_BLOCKING=false).")


# --- lot 71 : extraction en octets bruts de tout ce qui sera poussé ---------------------------
# 8 Mo par blob : au-delà, ce n'est plus un fichier de code (les règles gitleaks
# ne cherchent pas des jetons dans des artefacts volumineux) ; la mémoire de
# l'extraction reste bornée. Le blob sauté est TRACÉ dans la note de scan.
_MAX_BLOB_BYTES = 8 * 1024 * 1024
_BATCH_CHUNK_EXTRACT = 16


def _changed_post_image_paths(repo_dir: Path, base_branch: str) -> tuple[list[str], str | None]:
    """Chemins d'image d'arrivée de tout ce qui sera poussé (lot 71) : diff indexé
    (le travail non commité) UNION diff `base...HEAD` (les commits créés pendant
    le run, invisibles de --staged). Les suppressions n'ont pas de contenu à
    scanner. Retourne (chemins dédupliqués, erreur) — erreur non None : le
    périmètre du push est incalculable, l'appelant échoue fermé."""
    commandes = (
        ["git", "diff", "--cached", "--name-only", "-z", "--no-renames", "--diff-filter=ACMRT"],
        ["git", "diff", "--name-only", "-z", "--no-renames", "--diff-filter=ACMRT", f"{base_branch}...HEAD"],
    )
    chemins: list[str] = []
    for cmd in commandes:
        result = run_cmd(cmd, cwd=repo_dir, may_fail=True)
        if not result.ok:
            detail = (result.stderr or result.stdout or "").strip()[-200:]
            return [], detail or f"`{' '.join(cmd[:3])}…` a échoué"
        tokens = result.stdout.split("\0")
        chemins.extend(t for t in tokens if t)
    # Déduplication en gardant l'ordre (les doublons staged∩range sont normaux).
    return list(dict.fromkeys(chemins)), None


def _index_blob_shas(repo_dir: Path, paths: set[str]) -> dict[str, str] | None:
    """SHA du blob INDEXÉ pour chaque chemin demandé (`git ls-files -s -z`, entrée
    stage 0). None si la lecture échoue — le doute bloque."""
    if not paths:
        return {}
    result = run_cmd(["git", "ls-files", "-s", "-z"], cwd=repo_dir, may_fail=True)
    if not result.ok:
        return None
    shas: dict[str, str] = {}
    for entry in result.stdout.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, chemin = entry.split("\t", 1)
        morceaux = meta.split()
        if len(morceaux) != 3 or morceaux[2] != "0":
            continue   # conflit non résolu (stage 1-3) : pas de contenu publié
        mode, sha = morceaux[0], morceaux[1]
        if chemin in paths and mode != "160000" and sha:
            shas[chemin] = sha
    return shas


# Lot 84 (bloquant sécurité n°3) : borne anti-dérive sur l'historique scanné. Une
# plage normale (travail du run + reprises) compte quelques dizaines de commits ;
# au-delà de ce plafond d'objets uniques, la plage est absurde (branche détournée,
# base aberrante) : le périmètre n'est plus calculable dans un temps borné, échec
# fermé plutôt que scan partiel silencieux.
_MAX_RANGE_BLOBS = 20_000


def _objets_de_la_plage(repo_dir: Path, base_branch: str) -> tuple[list[tuple[str, str]], str | None]:
    """Objets (sha, chemin) de TOUS les commits de la plage `base_branch..HEAD`
    (`git rev-list --objects` — exactement ce que le push va transmettre : les
    objets atteignables depuis HEAD mais pas depuis la base). Le diff net
    (`base...HEAD`) ne montre que l'état final : un secret ajouté puis supprimé
    dans un commit intermédiaire y est invisible, ainsi que dans l'index (lot 84,
    cas reproduit). Retourne (objets, erreur) — erreur non None : périmètre
    incalculable, l'appelant échoue fermé."""
    try:
        validate_branch_name(base_branch)
    except GitCommandError as exc:
        return [], f"nom de branche de base invalide ({exc})"
    result = run_cmd(["git", "rev-list", "--objects", f"{base_branch}..HEAD"],
                     cwd=repo_dir, may_fail=True, timeout=120)
    if not result.ok:
        detail = (result.stderr or result.stdout or "").strip()[-200:]
        return [], detail or "`git rev-list --objects` a échoué"
    objets: list[tuple[str, str]] = []
    for ligne in result.stdout.splitlines():
        ligne = ligne.strip()
        if not ligne:
            continue
        sha, _, chemin = ligne.partition(" ")
        if len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha):
            continue   # ligne hors format (ne devrait pas arriver) : ignorée, pas un objet
        objets.append((sha, chemin))
    return objets, None


def extract_historique_blobs(repo_dir: Path, base_branch: str, dest: Path,
                             mapping: dict[str, str] | None = None) -> tuple[list[str], str | None]:
    """Lot 84 : écrit dans `dest` les BLOBS de CHAQUE commit de la plage
    `base_branch..HEAD` (octets bruts via `git cat-file --batch`, même discipline
    que extract_publication_blobs). Les commits et arbres listés par rev-list
    sont ignorés (seuls les blobs portent du contenu scannable) ; un blob >
    _MAX_BLOB_BYTES est sauté et listé.

    Lot 86 (SEC-02) : chaque blob est écrit sous un NOM NEUTRE (b00001, b00002…)
    sans extension ni arborescence d'origine — la config par défaut de gitleaks
    ignore certaines extensions (.png, .bin…) : un secret y échappait au scan.
    Les noms neutres sont uniques par construction (plus de suffixe de collision,
    plus de réécriture `_objets/` : le chemin n'est plus porté par le système de
    fichiers). Si `mapping` est fourni, il reçoit nom neutre → chemin publié
    d'origine (ou sha quand le chemin manque) pour traduire les constats.

    Retourne (chemins sautés, erreur) — erreur non None : échec fermé (un objet
    listé mais illisible = objet database incohérente, le doute bloque, comme
    partout dans ce module)."""
    objets, erreur = _objets_de_la_plage(repo_dir, base_branch)
    if erreur is not None:
        return [], erreur
    uniques: dict[str, str] = {}
    for sha, chemin in objets:
        uniques.setdefault(sha, chemin)   # premier chemin vu (ordre rev-list, stable)
    if len(uniques) > _MAX_RANGE_BLOBS:
        return [], (f"plage {base_branch}..HEAD trop grande ({len(uniques)} objets uniques "
                    f"> {_MAX_RANGE_BLOBS}) — périmètre non scannable")
    dest.mkdir(parents=True, exist_ok=True)
    sautes: list[str] = []
    index = 0
    for debut in range(0, len(uniques), _BATCH_CHUNK_EXTRACT):
        lot = list(uniques.items())[debut:debut + _BATCH_CHUNK_EXTRACT]
        requete = "".join(f"{sha}\0" for sha, _ in lot)
        result = run_cmd(["git", "cat-file", "--batch", "-z"], cwd=repo_dir, may_fail=True,
                         input=requete.encode("utf-8"), text=False)
        if not result.ok:
            return [], "git cat-file --batch a échoué — objet database illisible"
        raw = result.stdout
        octets = raw if isinstance(raw, bytes) else str(raw).encode("utf-8", errors="replace")
        pos = 0
        try:
            for sha, chemin in lot:
                fin_entete = octets.index(b"\n", pos)
                entete = octets[pos:fin_entete].split()
                pos = fin_entete + 1
                if len(entete) != 3:
                    return [], f"objet `{sha[:12]}` listé par rev-list mais illisible — plage non scannable"
                taille = int(entete[2])
                contenu = octets[pos:pos + taille]
                pos += taille
                if octets[pos:pos + 1] != b"\n":
                    raise ValueError("sortie cat-file incomprise")
                pos += 1
                if entete[1] != b"blob":
                    continue   # commit ou arbre listé par rev-list : normal, rien à scanner
                if taille > _MAX_BLOB_BYTES:
                    sautes.append(chemin or sha)
                    continue
                index += 1
                nom = f"b{index:05d}"
                (dest / nom).write_bytes(contenu)
                if mapping is not None:
                    mapping[nom] = chemin or sha
        except (ValueError, IndexError) as exc:
            return [], f"sortie `git cat-file --batch` incomprise : {exc}"
        except OSError as exc:
            return [], f"écriture de l'extraction d'historique impossible : {exc}"
    return sorted(set(sautes)), None


def extract_publication_blobs(repo_dir: Path, paths: list[str], dest: Path,
                              mapping: dict[str, str] | None = None) -> list[str]:
    """Lot 71 : écrit les BLOBS indexés de `paths` dans `dest`, en octets BRUTS —
    c'est le contenu qui serait poussé, tel que git le stocke, sans aucune
    conversion ni classification « binaire ». Lit par lots
    (`git cat-file --batch -z`), saute (et liste) : blob absent, gitlink,
    chemin non sûr (absolu, « .. », Vide) et blob > _MAX_BLOB_BYTES.
    Retourne les chemins sautés.

    Lot 86 (SEC-02) : chaque blob est écrit sous un NOM NEUTRE (b00001, b00002…)
    sans extension ni arborescence d'origine — la config par défaut de gitleaks
    ignore certaines extensions (.png, .bin…) : un secret en clair dans
    `assets/logo.png` passait les deux passes. Si `mapping` est fourni, il reçoit
    nom neutre → chemin publié d'origine pour traduire les constats du rapport."""
    valides = [p for p in paths
               if p and not p.startswith("/") and ".." not in PurePosixPath(p).parts]
    shas = _index_blob_shas(repo_dir, set(valides))
    if shas is None:
        raise OSError("git ls-files -s a échoué — index illisible")
    # Tout chemin demandé sans blob indexé est signalé : non sûr (absolu, « .. »),
    # absent de l'index, gitlink ou conflit non résolu.
    sautes: list[str] = [p for p in paths if p not in shas]
    presents = [p for p in valides if p in shas]
    dest.mkdir(parents=True, exist_ok=True)
    index = 0
    for debut in range(0, len(presents), _BATCH_CHUNK_EXTRACT):
        lot = presents[debut:debut + _BATCH_CHUNK_EXTRACT]
        requete = "".join(f"{shas[p]}\0" for p in lot)
        result = run_cmd(["git", "cat-file", "--batch", "-z"], cwd=repo_dir, may_fail=True,
                         input=requete.encode("utf-8"), text=False)
        if not result.ok:
            raise OSError("git cat-file --batch a échoué — objet database illisible")
        raw = result.stdout
        octets = raw if isinstance(raw, bytes) else str(raw).encode("utf-8", errors="replace")
        pos = 0
        try:
            for chemin in lot:
                fin_entete = octets.index(b"\n", pos)
                entete = octets[pos:fin_entete].split()
                if len(entete) != 3 or entete[1] != b"blob":
                    sautes.append(chemin)
                    pos = fin_entete + 1
                    continue
                taille = int(entete[2])
                contenu = octets[fin_entete + 1:fin_entete + 1 + taille]
                pos = fin_entete + 1 + taille
                if octets[pos:pos + 1] != b"\n":
                    raise ValueError("sortie cat-file incomprise")
                pos += 1
                if taille > _MAX_BLOB_BYTES:
                    sautes.append(chemin)
                    continue
                index += 1
                nom = f"b{index:05d}"
                (dest / nom).write_bytes(contenu)
                if mapping is not None:
                    mapping[nom] = chemin
        except (ValueError, IndexError) as exc:
            raise OSError(f"sortie `git cat-file --batch` incomprise : {exc}") from exc
    return sorted(set(sautes))


def scan_exceptions(config: Config) -> list[str]:
    """Exceptions de scan explicites de l'OPÉRATEUR (lot 86, SEC-03) : fichier
    `STATE_DIR/.pipeline-scan-exceptions`, un chemin publié par ligne (commentaires
    #), exactement tel que cité par les notes et logs du scan (`assets/gros.bin`,
    `historique/assets/gros.bin`). Un fichier publié non scanné (> 8 Mo, gitlink,
    illisible) bloque la publication SAUF si son chemin figure ici — le choix
    d'accepter un contenu non analysé appartient à l'opérateur seul, jamais à
    l'agent (le fichier vit dans STATE_DIR, hors du dépôt). Lignes invalides
    (chemin absolu, « .. ») ignorées avec avertissement : le fichier ne peut que
    désigner ce qui reste non scanné, jamais élargir le périmètre."""
    path = config.scan_exceptions_file
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except OSError:
        return []
    chemins: list[str] = []
    for line in text.splitlines():
        token = line.split("#", 1)[0].strip()
        if not token:
            continue
        if token.startswith("/") or ".." in PurePosixPath(token).parts:
            logger.warning("[secrets] exception de scan ignorée (chemin non sûr) : %s", token)
            continue
        if token not in chemins:
            chemins.append(token)
    return chemins


def _traduire_chemins(findings: list[dict[str, Any]], mapping: dict[str, str]) -> list[dict[str, Any]]:
    """Lot 86 (SEC-02) : remplace dans chaque constat le nom neutre rapporté par
    gitleaks (`File`) par le CHEMIN PUBLIÉ d'origine via la correspondance de
    l'extraction — la note d'issue reste parlable sans exposer les fichiers à la
    allowlist d'extensions. Correspondance tolérante : exacte, puis suffixe (les
    noms neutres bNNNNN sont uniques, un basename suffit à lever l'ambiguïté du
    préfixe rapporté par gitleaks). Un nom inconnu est laissé tel quel."""
    if not mapping:
        return findings
    for f in findings:
        brut = str(f.get("File") or "").replace("\\", "/").strip()
        if not brut:
            continue
        nettoye = brut[2:] if brut.startswith("./") else brut
        if nettoye in mapping:
            f["File"] = mapping[nettoye]
            continue
        base = nettoye.rsplit("/", 1)[-1]
        for cle, valeur in mapping.items():
            if nettoye.endswith(cle) and cle.rsplit("/", 1)[-1] == base:
                f["File"] = valeur
                break
    return findings


def scan_publication_bytes(repo_dir: Path, config: Config, base_branch: str,
                           repo_name: str, blocking: bool) -> SecretScanOutcome | None:
    """Lot 71 : passage `gitleaks dir` sur les OCTETS BRUTS de tout ce que le push
    emporterait (diff indexé + commits `base...HEAD`), là où `gitleaks git
    --staged` est aveugle (octet nul, attribut `binary`, contenu des commits créés
    pendant le run). Lot 84 : couvre AUSSI les blobs de CHAQUE commit de la plage
    `base..HEAD` (un secret ajouté puis supprimé dans un commit intermédiaire part
    sur le serveur sans être visible du diff net). Lot 86 (SEC-02) : l'extraction
    écrit des NOMS NEUTRES — la allowlist d'extensions de la config gitleaks par
    défaut ne peut plus faire taire le scan d'un fichier parce qu'il s'appelle
    `.png` ou `.bin` — et les constats sont traduits vers les vrais chemins.
    Lot 86 (SEC-03) : un fichier publié NON SCANNÉ (> 8 Mo, gitlink, illisible)
    refuse la publication, sauf exception explicite de l'opérateur
    (`STATE_DIR/.pipeline-scan-exceptions`). Retourne None si aucun constat ;
    un échec d'extraction ou de scan est un échec fermé (_unavailable)."""
    if shutil.which(GITLEAKS_BIN) is None:
        return _unavailable(repo_name, "binaire `gitleaks` introuvable", blocking)
    chemins, erreur = _changed_post_image_paths(repo_dir, base_branch)
    if erreur is not None:
        return _unavailable(repo_name, f"périmètre du push incalculable ({erreur})", blocking)
    with tempfile.TemporaryDirectory(prefix="gitleaks-blobs-") as tmp:
        work = Path(tmp)
        (work / "gitleaks.toml").write_text(_gitleaks_config(allowlist_rules(config)), encoding="utf-8")
        blobs = work / "blobs"
        try:
            blobs.mkdir()
            mapping_post: dict[str, str] = {}
            sautes = extract_publication_blobs(repo_dir, chemins, blobs, mapping_post)
            # Lot 84 (bloquant sécurité n°3) : les blobs de CHAQUE commit de la
            # plage base..HEAD, dans un sous-dossier dédié (aucun choc de chemin
            # avec l'image d'arrivée). Erreur = échec fermé, comme le reste.
            mapping_histo: dict[str, str] = {}
            sautes_histo, erreur_histo = extract_historique_blobs(
                repo_dir, base_branch, blobs / "historique", mapping_histo)
            if erreur_histo is not None:
                return _unavailable(
                    repo_name, f"scan de l'historique de la plage impossible ({erreur_histo})", blocking)
            sautes = sautes + [f"historique/{p}" for p in sautes_histo]
            # Lot 86 (SEC-02) : correspondance complète nom neutre → chemin publié,
            # telle que gitleaks rapporte les fichiers relativement à la racine scannée.
            mapping = {**mapping_post,
                       **{f"historique/{k}": f"historique/{v}" for k, v in mapping_histo.items()}}
            result = run_cmd(dir_scan_command(work, blobs), cwd=repo_dir,
                             timeout=config.secret_scan_timeout_sec, may_fail=True,
                             env=_env_scan())
        except OSError as exc:
            return _unavailable(repo_name, f"extraction des octets publiés impossible ({exc})", blocking)
        rapport = work / "report-dir.json"
        texte = rapport.read_text(encoding="utf-8", errors="replace") if rapport.is_file() else None
    if result.exit_code == 124 and "[timeout dépassé]" in result.stderr:
        return _unavailable(repo_name, f"timeout de {config.secret_scan_timeout_sec}s (scan dir)", blocking)
    if result.exit_code not in (0, EXIT_LEAKS):
        detail = (result.stderr or result.stdout).strip()[-200:]
        return _unavailable(repo_name, f"scan dir : code {result.exit_code}" + (f" : {detail}" if detail else ""), blocking)
    findings = parse_report(texte) if texte is not None else ([] if result.exit_code == 0 else None)
    if findings is None:
        return _unavailable(repo_name, "rapport JSON du scan dir illisible", blocking)
    if result.exit_code == EXIT_LEAKS and not findings:
        findings = [{"RuleID": "?", "Description": "constat signalé par le code de sortie"}]
    findings = _traduire_chemins(findings, mapping)
    # Lot 86 (SEC-03) : tout ce qui sera publié doit avoir été scanné — un fichier
    # non scanné refuse la publication (le doute bloque), sauf exception explicite
    # de l'opérateur. Avant ce lot, les blobs sautés n'étaient que tracés (log).
    raison_non_scan: str | None = None
    note_non_scan: str | None = None
    if sautes:
        logger.info("[secrets] %s : %d blob(s) non extrait(s) (absent/gitlink/>8 Mo) : %s",
                    repo_name, len(sautes), ", ".join(sautes[:10]))
        non_scan = [p for p in sautes if p not in set(scan_exceptions(config))]
        if non_scan:
            cite = ", ".join(f"`{p}`" for p in non_scan[:10])
            reste = f" … et {len(non_scan) - 10} autre(s)" if len(non_scan) > 10 else ""
            raison_non_scan = (f"{len(non_scan)} fichier(s) publié(s) non scanné(s) "
                               f"(trop grands ou illisibles) : {cite}{reste}")
            en_tete = f"🔑 **Fichier(s) publié(s) non scanné(s)** sur `{repo_name}` : {raison_non_scan}."
            if blocking:
                note_non_scan = (
                    f"{en_tete}\n\n"
                    "⛔ Rien n'a été poussé (SECRET_SCAN_BLOCKING=true) : tout ce qui est publié doit être "
                    "analysé (le doute bloque). Réduis le fichier, ou — décision OPÉRATEUR explicite — ajoute "
                    "son chemin, tel que cité ci-dessus, dans `STATE_DIR/.pipeline-scan-exceptions` "
                    "(un chemin par ligne) puis remets `status::todo`.")
            else:
                note_non_scan = (
                    f"{en_tete}\n\n"
                    "⚠️ Push NON bloqué (SECRET_SCAN_BLOCKING=false) : ces contenus n'ont PAS été analysés.")
    if not findings:
        if note_non_scan is not None:
            if blocking:
                logger.error("[secrets] %s : %s — push bloqué", repo_name, raison_non_scan)
                return SecretScanOutcome(blocked=raison_non_scan, note=note_non_scan)
            return SecretScanOutcome(note=note_non_scan)
        return None
    count = len(findings)
    logger.error("[secrets] %s : %d secret(s) détecté(s) dans les octets publiés (scan dir)", repo_name, count)
    verdict = ("⛔ Rien n'a été poussé. Retire le secret du code (variable d'environnement, coffre) puis "
               "remets `status::todo`. S'il est réel, considère-le comme compromis et révoque-le."
               if blocking else
               "⚠️ Push NON bloqué (SECRET_SCAN_BLOCKING=false) : vérifie la MR et révoque le secret "
               "s'il est réel.")
    note = (f"🔑 **Secret(s) détecté(s)** dans les octets publiés de `{repo_name}` : {count} constat(s) "
            f"(gitleaks, scan dir — couvre les fichiers binaires, les commits créés pendant le run, "
            f"chaque commit de la plage base..HEAD [lot 84] et les extensions ignorées par la config "
            f"par défaut [lot 86, noms neutres]).\n\n"
            f"{format_findings(findings)}\n\n{verdict}")
    blocked = f"{count} secret(s) détecté(s) dans les octets publiés" if blocking else None
    if note_non_scan is not None:
        note = f"{note}\n\n{note_non_scan}"
        if blocking and blocked is not None:
            blocked = f"{blocked} ; {raison_non_scan}"
    return SecretScanOutcome(blocked=blocked,
                             note=note, findings=count, scanned=True)


def scan_staged_secrets(repo_dir: Path, config: Config, *, base_branch: str | None = None) -> SecretScanOutcome | None:
    """Scanne le diff indexé de `repo_dir`. None si la recherche est désactivée.

    base_branch (lot 71) : branche de base du push — fourni, le scan est ÉTENDU
    aux octets bruts de tout ce qui sera poussé (extraction + `gitleaks dir`) :
    les fichiers à octet nul ou déclarés `binary` dans .gitattributes et les
    commits créés pendant le run n'échappent plus à la détection. Lot 84 :
    l'extraction couvre désormais les blobs de CHAQUE commit de la plage
    `base..HEAD` — un secret ajouté puis supprimé dans un commit intermédiaire
    part sur le serveur alors qu'il est invisible du diff net et de l'index."""
    if not config.secret_scan_enabled:
        return None
    repo_name = repo_dir.name
    blocking = config.secret_scan_blocking
    if shutil.which(GITLEAKS_BIN) is None:
        return _unavailable(repo_name, "binaire `gitleaks` introuvable", blocking)
    report_text: str | None = None
    with tempfile.TemporaryDirectory(prefix="gitleaks-") as tmp:
        work = Path(tmp)
        # Lot 37 : la liste blanche LOCALE (STATE_DIR) est injectée ici — jamais celle du repo.
        (work / "gitleaks.toml").write_text(_gitleaks_config(allowlist_rules(config)), encoding="utf-8")
        try:
            result = run_cmd(scan_command(repo_dir, work), cwd=repo_dir, timeout=config.secret_scan_timeout_sec,
                             may_fail=True, env=_env_scan())
        except OSError as exc:
            return _unavailable(repo_name, f"{type(exc).__name__}: {exc}", blocking)
        report = work / "report.json"
        if report.is_file():
            report_text = report.read_text(encoding="utf-8", errors="replace")
    if result.exit_code == 124 and "[timeout dépassé]" in result.stderr:
        return _unavailable(repo_name, f"timeout de {config.secret_scan_timeout_sec}s", blocking)
    if result.exit_code not in (0, EXIT_LEAKS):
        detail = (result.stderr or result.stdout).strip()[-200:]
        return _unavailable(repo_name, f"code {result.exit_code}" + (f" : {detail}" if detail else ""), blocking)
    findings = parse_report(report_text) if report_text is not None else ([] if result.exit_code == 0 else None)
    if findings is None:
        return _unavailable(repo_name, "rapport JSON illisible", blocking)
    if result.exit_code == EXIT_LEAKS and not findings:
        findings = [{"RuleID": "?", "Description": "constat signalé par le code de sortie"}]
    if not findings:
        logger.info("[secrets] %s : aucun secret dans le diff", repo_name)
        if base_branch is not None:
            # Lot 71 : le diff --staged est net, mais le push emporte AUSSI les
            # commits créés pendant le run et des contenus que git classe
            # « binaires » — second passage sur les octets bruts (échec fermé).
            dir_outcome = scan_publication_bytes(repo_dir, config, base_branch, repo_name, blocking)
            if dir_outcome is not None:
                return dir_outcome
        return SecretScanOutcome(scanned=True)
    count = len(findings)
    logger.error("[secrets] %s : %d secret(s) détecté(s) dans le diff", repo_name, count)
    if blocking:
        verdict = ("⛔ Rien n'a été poussé. Retire le secret du code (variable d'environnement, coffre) puis "
                   "remets `status::todo`. S'il est réel, considère-le comme compromis et révoque-le.")
    else:
        verdict = ("⚠️ Push NON bloqué (SECRET_SCAN_BLOCKING=false) : vérifie la MR et révoque le secret "
                   "s'il est réel.")
    note = (f"🔑 **Secret(s) détecté(s)** dans le diff de `{repo_name}` : {count} constat(s) (gitleaks).\n\n"
            f"{format_findings(findings)}\n\n{verdict}")
    return SecretScanOutcome(blocked=f"{count} secret(s) détecté(s) dans le diff" if blocking else None,
                             note=note, findings=count, scanned=True)

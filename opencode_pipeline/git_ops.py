"""
Opérations git pour le pipeline.

Contrairement à la version n8n, les commandes sont passées comme listes
d'arguments à subprocess (pas de chaîne shell interpolée) : ça élimine par
construction le risque d'injection de commande via un nom de repo, de branche
ou un message issu d'une issue GitLab.

Lot 72 : les listes d'arguments n'empêchent pas la CONFUSION D'ARGUMENT — un nom
de branche commençant par « - » est lu par git comme une OPTION (`git checkout
--detach` détache HEAD au lieu de créer la branche « --detach »), un nom avec
espace serait découpé en plusieurs arguments. Le nommage du pipeline
(`feat_<slug>_<horodatage>_<hex>`, `feat_resume_issue<N>`) ne produit jamais un
tel nom ; `validate_branch_name` refuse néanmoins toute dérive en entrée des
fonctions publiques (échec fermé, AVANT toute exécution), en appliquant les
règles de nommage de git-check-ref-format(1) utiles ici.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from opencode_pipeline.operational_limits import setting

from .gitlab_url import DEFAULT_GITLAB_URL, normalize_gitlab_url, repo_url
from .hardening import commandes_affichees, untrusted_env
from .output_redaction import redact_known
from .procgroup import run_in_process_group
from .retry import retry

logger = logging.getLogger(__name__)

# Redacte tout token GitLab présent dans une URL de remote (https://oauth2:TOKEN@...)
# avant d'écrire quoi que ce soit dans les logs, même en DEBUG.
_TOKEN_IN_URL_RE = re.compile(r"(oauth2:)[^@]+(@)")


# Lot 1 : un token peut aussi fuiter en clair (variable affichée, entête HTTP, valeur connue).
_GITLAB_TOKEN_RE = re.compile(
    r"\b(?:glpat|gloas|gldt|glrt|glptt|glft|glsoat|glimt|glagent|glcbt|glffct)-[A-Za-z0-9_.-]{8,}"
)
_GITHUB_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|ATATT[A-Za-z0-9_=-]{20,})")
_SECRET_HEADER_RE = re.compile(
    r"(?i)\b((?:private|job)-token\s*:\s*|authorization\s*:\s*(?:bearer|basic)\s+)[^\s'\"]+"
)
_SECRET_ASSIGN_RE = re.compile(
    # Noms de variables d'environnement (MAJUSCULES) : `max_tokens = 5` n'est pas un secret.
    r"\b([A-Z0-9_]*(?:TOKEN|PASSWORD|SECRET)[A-Z0-9_]*\s*=\s*)(?:\"[^\"]*\"|'[^']*'|[^\s'\"]+)"
)
# Valeurs exactes masquées si elles sont présentes dans l'environnement du pipeline.
_SECRET_VALUE_ENV_VARS = (
    "GITLAB_TOKEN", "GITHUB_TOKEN", "BITBUCKET_TOKEN", "GITEA_TOKEN", "AZURE_TOKEN", "JIRA_TOKEN", "PIPELINE_GIT_TOKEN", "TELEGRAM_BOT_TOKEN", "AGENT_RUNNER_TOKEN", "LOG_VIEWER_PASSWORD",
)
_MIN_SECRET_LEN = 8   # en dessous, remplacer la valeur abîmerait du texte ordinaire


def redact_text(text: str) -> str:
    """Masque les secrets dans un texte quelconque (sortie git, message d'erreur...)
    avant de l'écrire dans un log, une note GitLab ou un message Telegram :
    token dans une URL de remote, valeurs connues des secrets du pipeline, jetons
    GitLab (glpat-...), entêtes PRIVATE-TOKEN/Authorization, affectations XXX_TOKEN=..."""
    text = redact_known(text)
    for name in _SECRET_VALUE_ENV_VARS:
        value = os.environ.get(name, "")
        if len(value) >= _MIN_SECRET_LEN:
            text = text.replace(value, "***")
    text = _TOKEN_IN_URL_RE.sub(r"\1***\2", text)
    text = _GITLAB_TOKEN_RE.sub("***", text)
    text = _GITHUB_TOKEN_RE.sub("***", text)
    text = _SECRET_HEADER_RE.sub(r"\1***", text)
    return _SECRET_ASSIGN_RE.sub(r"\1***", text)


def _redact(cmd: list[str]) -> str:
    return " ".join(redact_text(part) for part in cmd)


@dataclass
class CmdResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def _to_text(value: bytes | str | None) -> str:
    """Normalise la sortie partielle d'un TimeoutExpired : selon le contexte
    (capture_output + text=True), subprocess la fournit en bytes, en str ou
    pas du tout."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def run(
    cmd: list[str], cwd: Path, timeout: float | None = None, may_fail: bool = False,
    env: Mapping[str, str] | None = None, stdout: int | None = None,
    input: str | bytes | None = None, text: bool = True,
) -> CmdResult:
    """Exécute une commande git/npm/mvn et logue le résultat.

    Lancement impossible : un CmdResult est renvoyé, jamais d'exception —
    commande introuvable → exit_code 127 (FileNotFoundError), commande
    présente mais non exécutable → 126 (PermissionError, lot 85 ROB-01),
    dépassement → 124 (TimeoutExpired).

    may_fail=True : un exit_code non nul fait partie du flux normal pour cette
    commande précise (ex: `git checkout <branche-pas-encore-créée>`, ou
    `git diff --quiet` qui retourne 1 quand il y a des changements — c'est la
    façon dont on détecte les changements, pas une erreur). Dans ce cas
    l'échec est encore loggé, mais en DEBUG plutôt qu'en WARNING, pour ne pas
    laisser croire à un vrai problème en lisant les logs au niveau INFO/WARNING.

    env : environnement du sous-processus (None = celui du pipeline). Les
    commandes qui exécutent du code non fiable (npm test, mvn test...) reçoivent
    hardening.untrusted_env(), sans les secrets.

    timeout : au-delà, tout le groupe de processus est tué, et pas seulement la commande
    elle-même (npm → karma → ChromeHeadless, mvn → JVM forkée par surefire...).

    stdout : descripteur de fichier (lot 29, R7) où écrire la sortie de la commande,
    à la place d'un tube. Réservé aux commandes qui produisent une sortie volumineuse
    immédiatement suivie de process.exit() (AgentShield) : Node tronque alors sa sortie
    au tampon du tube, un fichier ne perd rien. Le descripteur est fermé par l'appelant ;
    CmdResult.stdout vaut alors "" (la sortie va dans le fichier, pas dans le résultat).

    input (lot 46) : données passées sur l'entrée standard, comme subprocess.run —
        str en mode texte, bytes en mode binaire (text=False). None : inchangé.
    text (lot 46) : False pour lire la sortie en BYTES, sans aucun décodage —
        réservé aux lectures dont le découpage dépend d'une taille en octets
        (`git cat-file --batch` : l'en-tête donne une taille en octets, un décodage
        préalable décalerait la lecture du contenu). CmdResult.stdout contient alors
        des bytes malgré son annotation str : l'appelant fait la conversion."""
    # Même les appels Git secondaires (config, index, commit) sont bornés.
    if cmd and cmd[0] == "git" and timeout is None:
        timeout = max(1, int(os.environ.get("GIT_TIMEOUT_SEC", "300")))
    ligne_cmd = _redact(cmd)
    if commandes_affichees():   # lot 30 : débogage opt-in, déjà redigé par _redact
        logger.info("[cmd] %s (cwd=%s)", ligne_cmd, cwd)
    logger.debug("[git] Exec: %s (cwd=%s)", ligne_cmd, cwd)
    started_at = time.monotonic()
    try:
        if stdout is None:
            proc = run_in_process_group(
                cmd,
                cwd=cwd,
                timeout=timeout,
                capture_output=True,
                text=text,
                input=input,
                env=_git_child_env(cmd, env),
            )
        else:
            # Redirection gérée par le pipeline (lot 29, R7) : forme en liste, sans
            # shell — stdout va dans le descripteur fourni, stderr reste capturé.
            proc = run_in_process_group(
                cmd,
                cwd=cwd,
                timeout=timeout,
                text=text,
                input=input,
                stdout=stdout,
                stderr=subprocess.PIPE,
                env=_git_child_env(cmd, env),
            )
        result = CmdResult(proc.returncode, proc.stdout or "", proc.stderr)
    except subprocess.TimeoutExpired as exc:
        result = CmdResult(124, _to_text(exc.stdout), _to_text(exc.stderr) + "\n[timeout dépassé]")
    except FileNotFoundError as exc:
        result = CmdResult(127, "", str(exc))
    except PermissionError as exc:
        # Lot 85 (ROB-01) : commande PRÉSENTE mais non exécutable (EACCES) —
        # convention Unix 126. Avant ce lot, l'exception se propageait et
        # interrompait le pipeline par un traceback au lieu d'un CmdResult.
        result = CmdResult(126, "", str(exc))

    duration = time.monotonic() - started_at
    if result.ok:
        logger.debug("[git] OK (%.2fs) : %s", duration, _redact(cmd))
    elif may_fail:
        logger.debug(
            "[git] échec attendu (%.2fs, exit_code=%s) : %s — %s",
            duration, result.exit_code, _redact(cmd), redact_text(redact_known(_to_text(result.stderr) or _to_text(result.stdout), env or {})).strip()[:300],
        )
    else:
        logger.warning(
            "[git] ÉCHEC (%.2fs, exit_code=%s) : %s — %s",
            duration, result.exit_code, _redact(cmd), redact_text(redact_known(_to_text(result.stderr) or _to_text(result.stdout), env or {})).strip()[:300],
        )
    return result


def _remote_url(namespace: str, repo_name: str, base_url: str = DEFAULT_GITLAB_URL) -> str:
    """URL du remote SANS identifiants : le token passe par _git_auth_env(), jamais par argv.
    Un argument de commande est lisible par TOUS les utilisateurs de la machine
    (/proc/<pid>/cmdline, `ps aux`) ; l'environnement, seulement par le même utilisateur."""
    if base_url == "https://dev.azure.com":
        # Azure clone : /organization/project/_git/repository, SANS suffixe .git.
        from .azure_repos_client import valid_project_name, valid_segment
        parts = namespace.split("/")
        if (len(parts) != 3 or parts[2] != "_git" or not valid_segment(parts[0])
                or not valid_project_name(parts[1]) or not valid_segment(repo_name)):
            raise ValueError("Chemin de dépôt Azure invalide")
        return "https://dev.azure.com/" + "/".join(quote(v, safe="") for v in (*parts, repo_name))
    return repo_url(base_url, namespace, repo_name)


# Variable interne qui porte le token jusqu'au credential helper ci-dessous.
_TOKEN_ENV_VAR = "PIPELINE_GIT_TOKEN"
# Helper évalué par git (via sh) au moment où il a besoin d'un mot de passe : le token n'est ni
# dans argv, ni dans .git/config, ni dans l'URL (donc ni dans les messages d'erreur de git).
_CREDENTIAL_HELPER = f'!f() {{ echo "username=${{PIPELINE_GIT_USERNAME:-oauth2}}"; echo "password=${_TOKEN_ENV_VAR}"; }}; f'
_BITBUCKET_CREDENTIAL_HELPER = f'!f() {{ echo username=x-token-auth; echo "password=${_TOKEN_ENV_VAR}"; }}; f'


def _git_auth_env(token: str, base_url: str = DEFAULT_GITLAB_URL) -> dict[str, str]:
    """Environnement des SEULES commandes git qui parlent à GitLab (pull, push).

    GIT_CONFIG_COUNT/KEY_n/VALUE_n (git >= 2.31) injecte la config sans fichier ni argument.
    La première valeur vide vide la liste des helpers déjà configurés (store, cache...), qui
    pourraient sinon écrire le token sur le disque. GIT_TERMINAL_PROMPT=0 : jamais d'invite
    interactive qui bloquerait un run cron si le token est refusé."""
    base_url = normalize_gitlab_url(base_url)
    env = dict(os.environ)
    # Gitea/Forgejo exige le nom d'utilisateur de son jeton pour Git HTTPS.
    # L'identifiant et le jeton passent par l'environnement, jamais l'URL Git.
    gitea_url = os.environ.get("GITEA_URL", "")
    is_gitea = bool(gitea_url) and base_url == normalize_gitlab_url(gitea_url)
    username = os.environ.get("GITEA_USERNAME", "") if is_gitea else "oauth2"
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", username):
        raise ValueError("GITEA_USERNAME invalide pour Git HTTPS")
    env.update({
        _TOKEN_ENV_VAR: token,
        "PIPELINE_GIT_USERNAME": username,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
        "GIT_HTTP_LOW_SPEED_TIME": "30",
        "GIT_CONFIG_COUNT": "4",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": f"credential.{base_url}.helper",
        "GIT_CONFIG_VALUE_1": _BITBUCKET_CREDENTIAL_HELPER if base_url == "https://bitbucket.org" else _CREDENTIAL_HELPER,
        "GIT_CONFIG_KEY_2": "credential.useHttpPath",
        "GIT_CONFIG_VALUE_2": "true",
        "GIT_CONFIG_KEY_3": "http.followRedirects",
        "GIT_CONFIG_VALUE_3": "false",
    })
    return env


# ---------------------------------------------------------------------------
# Lot 16 : hooks et config git posés par l'agent.
# L'agent écrit dans le repo, donc aussi dans .git/. Un hook (.git/hooks/pre-commit...), un filtre
# `filter.x.clean`, un `url.X.insteadOf` ou un credential helper posé par lui serait ensuite
# exécuté ou suivi par git lancé PAR LE PIPELINE, qui détient le token GitLab.
# - hooks : neutralisés pour TOUTES les commandes git (core.hooksPath=/dev/null via GIT_CONFIG_*,
#   prioritaire sur .git/config) ; PIPELINE_GIT_HOOKS=true les garde ;
# - clés multivaluées ou par sous-section (filtres, url, include...) : impossibles à écraser par
#   l'environnement, donc lues dans .git/config et refusées avant pull, git add et push.
# ---------------------------------------------------------------------------

_HOOKS_ENV_VAR = "PIPELINE_GIT_HOOKS"
_ALLOWED_KEYS_ENV_VAR = "PIPELINE_GIT_ALLOWED_KEYS"
_TRUE = ("1", "true", "yes", "on")
# core.hooksPath / core.fsmonitor ne sont pas listés : déjà écrasés par l'environnement (et husky
# pose core.hooksPath dans .git/config : ce ne serait qu'un faux positif).
_UNSAFE_GIT_KEYS = re.compile(
    r"^(include\.|includeif\.|filter\.|credential\.|url\.|http\.|gpg\."
    r"|diff\.external$|diff\..+\.(textconv|command)$|merge\..+\.driver$"
    r"|remote\..+\.(pushurl|proxy|receivepack|uploadpack|vcs)$"
    r"|core\.(sshcommand|gitproxy|askpass|worktree)$"
    r"|(commit|tag)\.gpgsign$|submodule\.recurse$|extensions\.worktreeconfig$)"
)


class GitCommandError(RuntimeError):
    """Lot 1 (F) : commande git en échec là où continuer reviendrait à pousser un état inconnu."""


class UnsafeGitConfig(RuntimeError):
    """.git/config contient une clé qui ferait exécuter du code par git (ou fuir le token)."""


# Lot 40 : le contenu à publier ne correspond plus au contenu validé (empreinte).
class PublicationMismatch(RuntimeError):
    pass


def safe_git_settings(environ: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
    env = os.environ if environ is None else environ
    if env.get(_HOOKS_ENV_VAR, "").strip().lower() in _TRUE:
        return []
    # Lot 71 : core.autocrlf=false pour TOUTES les commandes git du pipeline —
    # avec autocrlf=true/input, `git add` réécrivait les fins de ligne dans les
    # blobs : les octets commités (LF) différaient des octets testés (ceux de
    # l'arbre de travail, CRLF compris). Le contrat « publier exactement ce qui
    # a été testé » exige que le staging stocke les octets BRUTS du disque ; la
    # vérification par octets du publish_gate (lot 71) complète la garantie pour
    # les conversions restantes, celles pilotées par .gitattributes (text/eol/
    # ident), que la config ne peut pas neutraliser.
    return [("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false"), ("core.autocrlf", "false")]


def with_safe_git_config(env: Mapping[str, str], settings: list[tuple[str, str]]) -> dict[str, str]:
    """Ajoute `settings` à la suite des GIT_CONFIG_KEY_n/VALUE_n déjà présents (token, helpers)."""
    out = dict(env)
    try:
        n = int(out.get("GIT_CONFIG_COUNT", "0") or "0")
    except ValueError:
        n = 0
    for i, (key, value) in enumerate(settings, start=n):
        out[f"GIT_CONFIG_KEY_{i}"] = key
        out[f"GIT_CONFIG_VALUE_{i}"] = value
    out["GIT_CONFIG_COUNT"] = str(n + len(settings))
    return out


def _git_child_env(cmd: list[str], env: Mapping[str, str] | None) -> dict[str, str] | None:
    """Environnement passé au sous-processus : celui demandé, plus, pour git, les réglages
    ci-dessus (même quand env=None : un hook hériterait sinon de l'environnement du pipeline).

    Lot 86 (SEC-01) : GIT_NO_REPLACE_OBJECTS=1 pour TOUTES les commandes git du pipeline.
    L'agent a accès en écriture à `.git/` : des refs `refs/replace/*` peuvent substituer un
    objet à un autre pour TOUTES les lectures git (diff, cat-file, rev-parse, write-tree…).
    Les contrôles du pipeline (classification du diff, empreintes, extraction du scan de
    secrets, commit-tree) lisent alors le contenu SUBSTITUÉ pendant que le push transmet le
    VRAI. La variable force git à ignorer les replace refs (et les grafts) — le détecteur
    `substitution_git_detectee` refuse en plus toute publication quand de tels mécanismes
    existent. gitleaks reçoit la même variable par son propre chemin (secret_scan._env_scan)."""
    if not (cmd and cmd[0] == "git"):
        return dict(env) if env is not None else None
    out = dict(os.environ if env is None else env)
    out["GIT_NO_REPLACE_OBJECTS"] = "1"
    settings = safe_git_settings() if cmd and cmd[0] == "git" else []
    if settings:
        out = with_safe_git_config(out, settings)
    return out


def substitution_git_detectee(repo_dir: Path) -> list[str]:
    """Mécanismes Git de SUBSTITUTION d'objets ou d'aveuglement des lectures, posables par
    l'agent qui écrit dans `.git/` (lot 86, SEC-01) :

    - `refs/replace/*` : un objet en masque un autre pour toutes les lectures git — les
      contrôles verraient le faux, le push enverrait le vrai. Neutralisé pour les lectures
      du pipeline par GIT_NO_REPLACE_OBJECTS=1, mais l'existence même de ces refs n'a AUCUN
      usage légitime ici (le pipeline est le seul committer) ;
    - `.git/info/grafts` : précurseur des replace refs, même effet ;
    - `.git/info/attributes` : peut déclarer un fichier « binary » ou brancher un diff
      externe/textconv — les lectures via diff montrent alors autre chose que le contenu.

    Le doute bloque : chaque mécanisme présent renvoie une raison (publication refusée) ;
    une lecture impossible est aussi une raison. Retourne la liste des raisons (vide = rien
    de suspect)."""
    raisons: list[str] = []
    refs = run(["git", "for-each-ref", "refs/replace/", "--format=%(refname)"],
               cwd=repo_dir, may_fail=True)
    if not refs.ok:
        raisons.append(
            "`git for-each-ref refs/replace/` a échoué — vérification de substitution "
            "d'objets impossible, publication refusée par précaution"
        )
    else:
        lignes = [x.strip() for x in refs.stdout.splitlines() if x.strip()]
        if lignes:
            citees = ", ".join(f"`{x}`" for x in lignes[:3])
            reste = f" … et {len(lignes) - 3} autre(s)" if len(lignes) > 3 else ""
            raisons.append(
                f"{len(lignes)} ref(s) refs/replace/* présente(s) ({citees}{reste}) — "
                "substitution d'objets git possible, publication refusée"
            )
    for info in ("info/grafts", "info/attributes"):
        chemin = run(["git", "rev-parse", "--git-path", info], cwd=repo_dir, may_fail=True)
        if not chemin.ok:
            raisons.append(
                f"`git rev-parse --git-path {info}` a échoué — vérification du mécanisme "
                "impossible, publication refusée par précaution"
            )
            continue
        cible = chemin.stdout.strip()
        if not cible:
            continue
        path = Path(cible)
        if not path.is_absolute():
            path = repo_dir / path
        if path.is_file():
            nom = ".git/" + info
            raisons.append(
                f"`{nom}` présent — mécanisme git de substitution ou d'aveuglement des "
                "lectures (grafts/attributes), publication refusée"
            )
    return raisons


def allowed_git_keys(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    env = os.environ if environ is None else environ
    return frozenset(k.strip().lower() for k in env.get(_ALLOWED_KEYS_ENV_VAR, "").split(",") if k.strip())


def find_unsafe_git_keys(listing: str, allowed: frozenset[str] = frozenset()) -> list[str]:
    """Clés à risque dans la sortie de `git config --list -z` (entrées « clé\nvaleur\0 »)."""
    keys = set()
    for entry in listing.split("\0"):
        key = entry.split("\n", 1)[0].strip()
        low = key.lower()
        if key and low not in allowed and _UNSAFE_GIT_KEYS.match(low):
            keys.add(key)
    return sorted(keys)


# Lot 1 (F) : pseudo-clé renvoyée quand .git/config est illisible — refusée comme les autres.
UNREADABLE_GIT_CONFIG = "<.git/config illisible>"


def unsafe_git_config_keys(repo_dir: Path) -> list[str]:
    """Clés à risque de .git/config (fichier local seul : --local ne suit pas include.*)."""
    res = run(["git", "-c", f"safe.directory={repo_dir.resolve()}", "config", "--local", "--list", "-z"],
              cwd=repo_dir, may_fail=True)
    if not res.ok:
        # Lot 1 (F) : avant, [] signifiait « aucune clé à risque » alors que rien n'avait été lu.
        logger.error("[git] %s : lecture de .git/config impossible (exit %s) : %s", repo_dir.name,
                     res.exit_code, redact_text(res.stderr or "")[-300:])
        return [UNREADABLE_GIT_CONFIG]
    return find_unsafe_git_keys(res.stdout or "", allowed_git_keys())


def _unsafe_message(repo_dir: Path, keys: list[str]) -> str:
    if UNREADABLE_GIT_CONFIG in keys:
        return (f"{repo_dir.name} : .git/config illisible ou invalide — refusé (impossible de vérifier "
                "les clés à risque). Corrigez le fichier : `git config --local --list` doit réussir.")
    return (f"{repo_dir.name} : .git/config contient {', '.join(keys[:10])} — refusé (git exécuterait du code "
            f"ou enverrait le token ailleurs). Retirez ces clés (git config --local --unset-all <clé>) ou, si "
            f"elles sont voulues, listez-les dans {_ALLOWED_KEYS_ENV_VAR}.")


def assert_safe_git_config(repo_dir: Path) -> None:
    keys = unsafe_git_config_keys(repo_dir)
    if keys:
        raise UnsafeGitConfig(_unsafe_message(repo_dir, keys))


@retry(max_tries=3, wait_seconds=2)
def _ensure_safe_directory(repo_dir: Path) -> CmdResult:
    """Ajoute repo_dir à safe.directory seulement s'il n'y figure pas déjà.

    Avant, `git config --global --add` empilait une entrée de plus à chaque run."""
    wanted = str(repo_dir)
    current = run(["git", "config", "--global", "--get-all", "safe.directory"], cwd=repo_dir, may_fail=True)
    if current.ok and wanted in (line.strip() for line in current.stdout.splitlines()):
        return current
    return run(["git", "config", "--global", "--add", "safe.directory", wanted], cwd=repo_dir)


def check_clean_worktree(repo_dir: Path, timeout: float = 300) -> CmdResult:
    """Refuse les changements indexés, non indexés et non suivis ; échoue fermé."""
    result = run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"],
        cwd=repo_dir, timeout=timeout,
    )
    if not result.ok:
        return CmdResult(result.exit_code, "", "Impossible de vérifier la propreté du dépôt ; préparation refusée.")
    if result.stdout:
        return CmdResult(1, "", "Dépôt sale : modifications locales ou fichiers non suivis. "
                         "Sauvegardez-les hors du dépôt ou commitez-les avant de relancer. Rien n'a été effacé.")
    return CmdResult(0, "", "")


# Lot 72 : caractères interdits dans un nom de ref (git-check-ref-format(1)) —
# espace (un argument serait découpé en deux), contrôle, et méta-caractères de
# révision (`git rev-list main~2`, `branch^`, `a:b`...) qu'un nom ne doit jamais
# porter quand il transite comme ARGUMENT de commande.
_REF_FORBIDDEN_RE = re.compile(r"[\s~^:?*\[\\\x00-\x1f\x7f]")


def validate_branch_name(name: str) -> str:
    """Valide un nom de branche AVANT toute exécution git ; le retourne, ou lève
    GitCommandError.

    Lot 72 : un nom commençant par « - » est interprété comme une OPTION par git
    (`git checkout --no-overwrite-ignore --detach` détache HEAD au lieu de basculer
    sur la branche « --detach » ; `git push origin --delete` supprimerait autre
    chose) — l'injection de commande était déjà impossible (listes d'arguments,
    jamais de shell), la confusion d'argument, elle, ne l'était pas. Les autres
    règles reprennent git-check-ref-format(1) : un nom invalide serait de toute
    façon refusé par git APRÈS avoir pu être mal interprété ; ici le refus est
    local, immédiat et explicite. Aucun faux positif : tout nom de branche git
    valide passe (dossiers `release/2.0`, points internes, `@` interne...)."""
    if (
        not name
        or name.startswith("-")
        or _REF_FORBIDDEN_RE.search(name)
        or ".." in name
        or "@{" in name
        or name == "@"
        or name.startswith(("/", "."))
        or name.endswith(("/", ".", ".lock"))
        or "//" in name
        or any(not part or part.startswith(".") or part.endswith(".lock") for part in name.split("/"))
    ):
        raise GitCommandError(
            f"nom de branche invalide ou ambigu pour git : {redact_text(name)!r} — refusé avant "
            "toute exécution (un nom commençant par « - » serait lu comme une option)"
        )
    return name


def create_or_checkout_branch(
    repo_dir: Path, branch: str, namespace: str, repo_name: str, token: str, base_branch: str = "main", timeout: float = 300, *, gitlab_url: str = DEFAULT_GITLAB_URL,
    start_from_remote: bool = False,
) -> CmdResult:
    """Refuse un dépôt sale, met à jour base_branch et prépare la branche sans effacement local.

    start_from_remote=True : `branch` existe déjà sur le remote (poussée par un run précédent, MR refusée puis
    fermée) et le travail REPART de ses commits : récupérée par `git fetch`, créée localement depuis FETCH_HEAD
    ou avancée en fast-forward si elle existe déjà. Branche absente du remote, ou copie locale divergente : échec
    explicite (jamais de repli silencieux sur la branche principale, qui referait tout le travail de zéro)."""
    logger.info("[git] Préparation de la branche '%s' sur %s (%s, base %s)", branch, repo_name, repo_dir, base_branch)
    try:   # lot 72 : un nom option-like (« -… ») serait lu comme une option par git
        validate_branch_name(branch)
        validate_branch_name(base_branch)
    except GitCommandError as exc:
        logger.error("[git] %s : %s", repo_name, exc)
        return CmdResult(1, "", str(exc))
    if not repo_dir.is_dir():
        logger.error("[git] Dossier introuvable : %s", repo_dir)
        return CmdResult(1, "", f"le dossier {repo_dir} n'existe pas")

    result = _ensure_safe_directory(repo_dir)
    if not result.ok:
        logger.error("[git] Échec sur %s lors de la configuration de safe.directory", repo_name)
        return result

    unsafe = unsafe_git_config_keys(repo_dir)   # lot 16 : avant reset/pull (filtres smudge, token)
    if unsafe:
        msg = _unsafe_message(repo_dir, unsafe)
        logger.error("[git] %s", msg)
        return CmdResult(1, "", msg)

    result = check_clean_worktree(repo_dir, timeout)
    if not result.ok:
        return result

    remote = _remote_url(namespace, repo_name, gitlab_url)
    steps: list[tuple[list[str], dict[str, str] | None]] = [
        (["git", "checkout", "--no-overwrite-ignore", base_branch], None),
        # fetch séparé du merge : pull ne supporte pas --no-overwrite-ignore.
        # Seul appel réseau de la séquence : seul à recevoir le token.
        (["git", "fetch", remote, base_branch], _git_auth_env(token, gitlab_url)),
        (["git", "merge", "--no-overwrite-ignore", "--no-edit", "FETCH_HEAD"], None),
    ]
    for step, step_env in steps:
        result = run(step, cwd=repo_dir, env=step_env, timeout=timeout)
        if not result.ok:
            logger.error("[git] Échec sur %s lors de '%s'", repo_name, _redact(step))
            return result

    if start_from_remote:
        result = run(["git", "fetch", remote, branch], cwd=repo_dir, env=_git_auth_env(token, gitlab_url), timeout=timeout)
        if not result.ok:
            logger.error("[git] Branche de départ '%s' introuvable sur le remote de %s", branch, repo_name)
            return CmdResult(result.exit_code or 1, result.stdout,
                             f"branche de départ '{branch}' introuvable sur le remote de {repo_name} : "
                             + (result.stderr or "").strip()[-300:])
        local = run(["git", "checkout", "--no-overwrite-ignore", branch], cwd=repo_dir, may_fail=True, timeout=timeout)
        if local.exit_code == 124:
            return local
        if local.ok:
            result = run(["git", "merge", "--ff-only", "FETCH_HEAD"], cwd=repo_dir, timeout=timeout)
            if not result.ok:
                logger.error("[git] Copie locale de '%s' divergente du remote sur %s", branch, repo_name)
                return CmdResult(result.exit_code or 1, result.stdout,
                                 f"la copie locale de la branche '{branch}' a divergé du remote de {repo_name} : "
                                 "fast-forward impossible. " + (result.stderr or "").strip()[-300:])
        else:
            result = run(["git", "checkout", "--no-overwrite-ignore", "-b", branch, "FETCH_HEAD"],
                         cwd=repo_dir, timeout=timeout)
            if not result.ok:
                logger.error("[git] Impossible de créer '%s' depuis le remote sur %s", branch, repo_name)
                return result
        logger.info("[git] Branche de départ '%s' reprise depuis le remote sur %s", branch, repo_name)
    else:
        # Réutilise la branche si elle existe déjà (utile pour rejouer un run sur le
        # même groupe de tâches), sinon la crée.
        result = run(["git", "checkout", "--no-overwrite-ignore", branch], cwd=repo_dir, may_fail=True, timeout=timeout)
        if result.exit_code == 124:
            return result  # un timeout ne prouve pas que la branche est absente
        if not result.ok:
            logger.info("[git] Branche '%s' inexistante sur %s, création", branch, repo_name)
            result = run(["git", "checkout", "--no-overwrite-ignore", "-b", branch], cwd=repo_dir, timeout=timeout)
            if not result.ok:
                logger.error("[git] Impossible de créer la branche '%s' sur %s", branch, repo_name)
                return result
        else:
            logger.info("[git] Branche '%s' existante réutilisée sur %s", branch, repo_name)

    result = run(["git", "merge", "--no-overwrite-ignore", base_branch, "--no-edit"], cwd=repo_dir, timeout=timeout)
    if result.ok:
        logger.info("[git] Branche '%s' prête sur %s (%s mergé)", branch, repo_name, base_branch)
    return result


# ---------------------------------------------------------------------------
# Garde-fou de commit : un .gitignore incomplet ne doit pas faire partir dans la MR
# des artefacts de build ou des secrets (git add -A ajoute tout ce qui n'est pas ignoré).
# Seuls les fichiers NOUVEAUX sont concernés : ce qui est déjà suivi par le repo reste
# commité normalement (c'est un choix du repo, pas de l'IA).
# ---------------------------------------------------------------------------

# Dossiers écartés où qu'ils soient dans l'arborescence...
_UNWANTED_DIRS_ANYWHERE = frozenset({
    "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".angular",
    ".gradle", ".venv", ".next", ".nuxt", ".parcel-cache", ".dart_tool",
})
# ... et seulement à la racine du repo (src/app/build/ peut être du vrai code).
_UNWANTED_TOP_DIRS = frozenset({"dist", "build", "target", "coverage"})
_UNWANTED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".log")
_UNWANTED_NAMES = frozenset({"id_rsa", "id_ecdsa", "id_ed25519", ".DS_Store"})
_ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")

_EXCLUDE_PATHSPECS = (
    [f":(exclude,glob)**/{d}/**" for d in sorted(_UNWANTED_DIRS_ANYWHERE)]
    + [f":(exclude,glob){d}/**" for d in sorted(_UNWANTED_TOP_DIRS)]
)


def _exclude_pathspecs(repo_dir: Path) -> list[str]:
    """Exclusions du `git add` du garde-fou de commit.

    Git refuse le `git add` (« The following paths are ignored by one of your .gitignore files », code 1)
    quand un pathspec d'exclusion ancré à la racine (`dist/**`, `coverage/**`...) désigne un dossier qui existe ET
    que .gitignore ignore déjà. Ce dossier est alors déjà écarté par .gitignore : on n'ajoute pas l'exclusion.
    Un dossier absent, ou présent mais non ignoré (.gitignore incomplet), reste exclu."""
    specs = [f":(exclude,glob)**/{d}/**" for d in sorted(_UNWANTED_DIRS_ANYWHERE)]
    for d in sorted(_UNWANTED_TOP_DIRS):
        if (repo_dir / d).is_dir() and run(["git", "check-ignore", "-q", "--", d], cwd=repo_dir,
                                           may_fail=True).exit_code == 0:
            continue
        specs.append(f":(exclude,glob){d}/**")
    return specs


def is_unwanted_path(path: str) -> bool:
    """True pour un chemin (relatif au repo, « dir/ » pour un dossier) qui ressemble à un
    artefact de build ou à un secret : .env, .env.local, *.key, node_modules/, dist/..."""
    is_dir = path.endswith("/")
    parts = [p for p in path.strip("/").split("/") if p]
    if not parts:
        return False
    dirs = parts if is_dir else parts[:-1]
    if any(d in _UNWANTED_DIRS_ANYWHERE for d in dirs) or (dirs and dirs[0] in _UNWANTED_TOP_DIRS):
        return True
    if is_dir:
        return False
    name = parts[-1]
    low = name.lower()
    if name == ".env" or (name.startswith(".env.") and not low.endswith(_ENV_TEMPLATE_SUFFIXES)):
        return True
    return low.endswith(_UNWANTED_SUFFIXES) or name in _UNWANTED_NAMES


def _require_ok(result: CmdResult, repo_dir: Path, what: str) -> CmdResult:
    """Lot 1 (F) : un échec git lève GitCommandError au lieu de laisser supposer l'état de l'index."""
    if not result.ok:
        detail = redact_text((result.stderr or result.stdout or "").strip())[-300:]
        raise GitCommandError(f"{repo_dir.name} : {what} a échoué (exit {result.exit_code}) : {detail}")
    return result


def stage_changes(repo_dir: Path) -> list[str]:
    """`git add -A` sans les dossiers de build, puis retire de l'index les NOUVEAUX
    fichiers indésirables (.env, clés...). Ils restent sur le disque. Retourne ceux retirés."""
    assert_safe_git_config(repo_dir)   # lot 16 : git add exécute les filtres clean
    _require_ok(run(["git", "add", "-A", "--", ".", *_exclude_pathspecs(repo_dir)], cwd=repo_dir), repo_dir, "git add")
    added = run(["git", "diff", "--cached", "--name-only", "--diff-filter=A", "-z"], cwd=repo_dir, may_fail=True)
    # Lot 1 (F) : sans cette liste, des .env/clés nouvellement ajoutés partiraient dans le commit.
    _require_ok(added, repo_dir, "git diff --cached (nouveaux fichiers)")
    unwanted = sorted(p for p in added.stdout.split("\0") if p and is_unwanted_path(p))
    for i in range(0, len(unwanted), 200):
        _require_ok(run(["git", "rm", "--cached", "-q", "--ignore-unmatch", "--", *unwanted[i:i + 200]],
                        cwd=repo_dir), repo_dir, "git rm --cached (fichiers indésirables)")
    if unwanted:
        logger.warning("[git] %s : %d fichier(s) indésirable(s) laissé(s) hors du commit : %s",
                       repo_dir.name, len(unwanted), ", ".join(unwanted[:10]))
    return unwanted


def excluded_untracked_files(repo_dir: Path) -> list[str]:
    """Fichiers/dossiers non suivis et non ignorés qui ne seront pas commités par le garde-fou
    (à signaler : il faut compléter le .gitignore). Un dossier est listé une fois (« dist/ »)."""
    res = run(["git", "status", "--porcelain", "-z", "--untracked-files=normal"], cwd=repo_dir, may_fail=True)
    if not res.ok:
        return []
    return sorted(e[3:] for e in res.stdout.split("\0") if e.startswith("?? ") and is_unwanted_path(e[3:]))


def has_changes(repo_dir: Path) -> bool:
    stage_changes(repo_dir)
    result = run(["git", "diff", "--cached", "--quiet"], cwd=repo_dir, may_fail=True)
    # Lot 1 (F) : 1 = changements, 0 = rien ; tout autre code (128...) est une erreur, pas « des changements ».
    if result.exit_code not in (0, 1):
        _require_ok(result, repo_dir, "git diff --cached --quiet")
    changed = result.exit_code == 1
    logger.info("[git] %s : %s", repo_dir.name, "changements détectés" if changed else "aucun changement")
    return changed


def _push(repo_dir: Path, remote: str, branch: str, sha: str, env: Mapping[str, str] | None = None,
          timeout: float = 300) -> CmdResult:
    """Un seul essai de push. La reprise éventuelle est gérée par l'appelant :
    lot 42, SEULES les erreurs transitoires (réseau) sont rejouées, avec
    temporisation progressive — un rejet (conflit), une erreur d'authentification
    ou une erreur permanente échoue immédiatement, sans boucle inutile.

    Lot 84 (bloquant sécurité n°2) : le SHA vérifié est poussé EXPLICITEMENT
    (`<sha>:refs/heads/<branche>`). Pousser le NOM de branche publie ce que la
    branche locale pointe AU MOMENT du push — un processus survivant de l'agent
    (voir bloquant n°4) qui avance la branche dans la fenêtre entre la validation
    et le push fait publier un commit jamais testé (cas reproduit sur un dépôt
    local). Avec le refspec explicite, les octets envoyés sont exactement ceux du
    commit validé : si la branche locale a divergé, git rejette le non-fast-forward
    ou livre le SHA vérifié, jamais autre chose."""
    return run(["git", "push", remote, f"{sha}:refs/heads/{branch}"], cwd=repo_dir, env=env, timeout=timeout)


# Trace des commits automatiques quand le sujet ne porte pas le préfixe "Auto: ".
COMMIT_TRAILER = "Generated-by: opencode-pipeline"


# --- Lot 42 : classification des échecs de push -----------------------------------------
# Le push est la SEULE écriture distante de git. Une reprise doit distinguer ce
# qui vaut la peine d'être retenté (panne réseau) de ce qui échouera toujours
# (authentification) ou doit être arbitré (rejet non fast-forward, branche
# protégée) — relancer aveuglément ne corrige ni l'un ni l'autre.
_PUSH_CONFLICT_RE = re.compile(
    r"(?i)(\[rejected\]|non-fast-forward|fetch first|cannot lock ref"
    r"|pre-receive hook declined|remote rejected|protected branch|failed to push some refs)"
)
_PUSH_AUTH_RE = re.compile(
    r"(?i)(authentication failed|http 40[13]|401 unauthorized|403 forbidden"
    r"|access denied|permission denied|invalid credentials)"
)
_PUSH_TRANSIENT_RE = re.compile(
    r"(?i)(could not resolve host|temporary failure|connection (refused|reset|closed)"
    r"|timed? ?out|unreachable|network|early eof|the remote end hung up|rpc failed"
    r"|failed to connect|ssl|tls|reset by peer)"
)


def classify_push_failure(stderr: str) -> str:
    """Lot 42 (point 4) : classe la sortie d'erreur d'un push entre quatre familles —

    - ``conflict`` : rejet par le serveur (non fast-forward, branche protégée,
      hook pre-receive) — une répétition donnera le même résultat ; décision
      humaine requise sur la branche ;
    - ``auth`` : 401/403, authentification — une répétition ne corrige jamais un
      jeton expiré ;
    - ``transient`` : réseau, DNS, TLS, connexion coupée — le push peut être
      retenté ; et comme il a PU aboutir côté serveur avant la perte de la
      réponse, la réconciliation (existence + SHA de la branche distante)
      doit précéder toute conclusion ;
    - ``permanent`` : tout le reste (remote inexistant...) — échec immédiat."""
    text = redact_text(stderr or "")
    # Auth AVANT conflit : un rejet d'authentification s'accompagne aussi de
    # « failed to push some refs », qui est ambigu — les marqueurs d'auth sont
    # plus spécifiques.
    if _PUSH_AUTH_RE.search(text):
        return "auth"
    if _PUSH_CONFLICT_RE.search(text):
        return "conflict"
    if _PUSH_TRANSIENT_RE.search(text):
        return "transient"
    return "permanent"


# Borne d'essais et temporisation du push : uniquement après une erreur
# transitoire, avec temporisation progressive plafonnée (lot 42).
_PUSH_MAX_ATTEMPTS = setting('git_ops.push_max_attempts', 3)
_PUSH_RETRY_WAIT_SEC = setting('git_ops.push_retry_wait_sec', 2.0)
_PUSH_RETRY_MAX_SEC = setting('git_ops.push_retry_max_sec', 30.0)


def commits_beyond(repo_dir: Path, base_branch: str, branch: str) -> int | None:
    """Lot 71 : nombre de commits de `branch` inatteignables depuis `base_branch`
    — le travail déjà commité sur la branche de travail, poussé ou non.
    None si git ne répond pas, la référence manque ou le nom est invalide
    (lot 72 : échec fermé) : l'appelant ne doit JAMAIS conclure « rien à publier »
    sur None (échec fermé du côté reprise)."""
    try:   # lot 72 : `f"{base}..{branch}"` avec un nom option-like ne serait pas une révision
        validate_branch_name(branch)
        validate_branch_name(base_branch)
    except GitCommandError:
        return None
    result = run(["git", "rev-list", "--count", f"{base_branch}..{branch}"],
                 cwd=repo_dir, may_fail=True, timeout=60)
    out = result.stdout.strip() if result.ok else ""
    return int(out) if out.isdigit() else None


def merge_base_tree(repo_dir: Path, base_branch: str, branch: str) -> str | None:
    """Lot 84 (bloquant sécurité n°5) : arbre du POINT DE DÉPART de `branch` —
    merge-base avec `base_branch`, puis `rev-parse <sha>^{tree}`. La politique de
    publication classe désormais le diff depuis CE point (et non plus depuis la
    photo post-préparation de branche, prise après réutilisation : un commit déjà
    sur la branche avant une interruption échappait au classement alors qu'il
    apparaît dans la MR). None si un nom est invalide, si git ne répond pas ou si
    la merge-base n'existe pas — l'appelant garde alors la photo de repli (le
    classement est réduit au diff du run, avec warning tracé).
    Fusionner est impossible : un `merge-base` refusé ne doit jamais devenir
    « départ = pointe de branche » (ce serait l'angle mort d'origine)."""
    try:
        validate_branch_name(branch)
        validate_branch_name(base_branch)
    except GitCommandError:
        return None
    base = run(["git", "merge-base", base_branch, branch], cwd=repo_dir, may_fail=True, timeout=60)
    sha = base.stdout.strip() if base.ok else ""
    if not base.ok or not sha:
        return None
    tree = run(["git", "rev-parse", "--verify", "-q", f"{sha}^{{tree}}"],
               cwd=repo_dir, may_fail=True, timeout=60)
    if not tree.ok:
        return None
    return tree.stdout.strip() or None


# --- Lot 32 : résumé du travail déjà présent sur la branche (mode reprise) -----------------
def branch_work_summary(
    repo_dir: Path, base_branch: str, branch: str, max_commits: int = 15, max_stat_lines: int = 40,
) -> str | None:
    """Décris le travail déjà fait sur `branch` depuis `base_branch`, pour que
    l'IA REPRENNE le travail existant au lieu de repartir de zéro (lot 32,
    `--issue N --resume`).

    Retourne une section markdown prête à coller à la fin du prompt de la
    tâche, ou None si la branche n'a pas encore de commit au-delà de la base
    (première reprise), si git ne répond pas ou si un nom est invalide
    (lot 72, même sémantique « résumé indisponible ») : dans ce cas le prompt
    reste inchangé. Les deux git sont en may_fail : un repo bancal ne doit pas
    faire échouer la tâche pour un simple résumé.
    """
    try:   # lot 72 : noms option-like refusés avant exécution, comme partout
        validate_branch_name(branch)
        validate_branch_name(base_branch)
    except GitCommandError:
        return None
    log = run(
        ["git", "log", "--oneline", "--no-color", f"--max-count={max_commits}", f"{base_branch}..{branch}"],
        cwd=repo_dir, may_fail=True, timeout=60,
    )
    if not log.ok or not log.stdout.strip():
        return None
    lines = [
        "## Reprise (lot 32)",
        "",
        f"La branche `{branch}` contient DÉJÀ du travail pour cette tâche (liste des commits ci-dessous). "
        "Continue et ajuste ce travail existant : ne repars pas de zéro, ne refais pas ce qui est déjà fait, "
        "ne recrée pas les fichiers qui existent déjà sur la branche.",
        "",
        "Commits déjà présents sur la branche :",
        "```",
        log.stdout.strip(),
        "```",
    ]
    stat = run(
        ["git", "diff", "--stat", "--no-color", f"{base_branch}...{branch}"],
        cwd=repo_dir, may_fail=True, timeout=60,
    )
    if stat.ok and stat.stdout.strip():
        stat_lines = stat.stdout.strip().splitlines()
        if len(stat_lines) > max_stat_lines:
            stat_lines = stat_lines[:max_stat_lines] + [f"… ({len(stat_lines) - max_stat_lines} lignes de plus)"]
        lines += [
            "",
            "État actuel des modifications (git diff --stat) :",
            "```",
            *stat_lines,
            "```",
        ]
    return "\n".join(lines)


def commit_and_push(
    repo_dir: Path, branch: str, message: str, namespace: str, repo_name: str, token: str,
    dry_run: bool = False, conventional: bool = False, timeout: float = 300, *, gitlab_url: str = DEFAULT_GITLAB_URL,
    expected_tree: str | None = None, push: bool = True,
) -> CmdResult:
    """conventional=True : `message` est déjà au format Conventional Commits (généré par ECC).
    Il est utilisé tel quel — un préfixe "Auto: " le rendrait illisible pour commitlint /
    semantic-release — et la traçabilité passe par un trailer git (COMMIT_TRAILER).

    expected_tree (lot 40) : empreinte (`git write-tree`) du contenu validé après les tests.
    Si le contenu indexé a changé depuis, la validation est invalidée : PublicationMismatch
    est levée AVANT tout commit et tout push — le pipeline ne publie jamais autre chose
    que ce qui a été testé.

    Lot 71 : le commit est construit directement sur l'arbre VÉRIFIÉ (`git commit-tree`)
    et la branche est avancée par un update-ref ATOMIQUE (CAS sur le SHA courant) — le
    commit ne relit plus un index qui pourrait encore changer entre la vérification et
    l'écriture. Les octets publiés sont exactement ceux de l'arbre comparé à
    expected_tree. Quand l'arbre indexé égale déjà l'arbre de la branche (reprise d'un
    run interrompu entre commit et push), aucun commit n'est recréé : la fonction
    poursuit vers le push des commits existants. HEAD doit être sur `branch`, sinon le
    commit est refusé (échec fermé).

    push=False (lot interne 49, L41-0) : livraison locale — le commit est créé sur la
    branche de travail, AUCUN push n'est tenté (l'authentification n'est pas utilisée).
    Distinct de dry_run, qui reste l'option « rien de mutant nulle part ».

    Lot 72 : le nom de branche est validé AVANT tout staging (`validate_branch_name`) —
    un nom lu comme une option par git ne doit jamais atteindre ni `checkout`, ni
    `update-ref`, ni `push` ; refus en CmdResult, même contrat que les autres refus.

    Lot 84 (bloquant sécurité n°2) : le push envoie le SHA VÉRIFIÉ par refspec
    explicite (`<sha>:refs/heads/<branche>`) — le commit créé ici, ou la pointe de
    branche lue dans la branche « aucun changement » (dont l'arbre égale l'arbre
    vérifié). Un processus resté actif qui avance la branche locale dans la fenêtre
    entre validation et push ne peut plus faire publier un commit jamais testé ;
    l'écart éventuel entre le pointeur local et le SHA vérifié est tracé en warning
    (tracé, pas refusé : refuser jetterait le travail validé au lieu de publier le
    bon contenu).
    """
    try:
        validate_branch_name(branch)
    except GitCommandError as exc:
        logger.error("[git] %s : %s", repo_name, exc)
        return CmdResult(1, "", str(exc))
    remote = _remote_url(namespace, repo_name, gitlab_url)
    try:
        stage_changes(repo_dir)  # même garde-fou que has_changes()
    except (GitCommandError, UnsafeGitConfig) as exc:   # lot 1 (F) : pas de commit sur un index incertain
        logger.error("[git] %s", redact_text(str(exc)))
        return CmdResult(1, "", str(exc))
    if expected_tree is not None:
        tree = run(["git", "write-tree"], cwd=repo_dir, may_fail=True)
        current = tree.stdout.strip() if tree.ok else ""
        if not tree.ok or not current:
            detail = redact_text((tree.stderr or tree.stdout or "").strip()[-200:])
            raise PublicationMismatch(
                "empreinte du contenu incalculable juste avant la publication"
                + (f" : {detail}" if detail else "") + " — rien n'est commité ni poussé"
            )
        if current != expected_tree:
            raise PublicationMismatch(
                f"contenu modifié depuis la validation (empreinte attendue {expected_tree[:12]}, "
                f"actuelle {current[:12]}) — validation invalidée, rien n'est commité ni poussé"
            )
    else:
        tree_now = run(["git", "write-tree"], cwd=repo_dir, may_fail=True)
        current = tree_now.stdout.strip() if tree_now.ok else ""
        if not tree_now.ok or not current:
            return CmdResult(1, "", "empreinte du contenu incalculable — commit refusé (échec fermé)")
    # Lot 71 : le commit ne relit PLUS un index mutable. L'arbre vérifié juste
    # ci-dessus est un objet git IMMUABLE : le commit est construit directement
    # dessus (`git commit-tree`), puis la branche est avancée par un update-ref
    # ATOMIQUE (compare-and-swap sur le SHA courant de la branche). Une mutation
    # du dépôt entre la vérification et l'écriture ne peut plus se glisser dans
    # le commit, et les octets publiés sont exactement ceux de l'arbre comparé à
    # expected_tree. `git commit` relisait l'index au moment du commit : un
    # fichier modifié dans cette fenêtre aurait été publié sans avoir été testé.
    head_ref = run(["git", "symbolic-ref", "-q", "HEAD"], cwd=repo_dir, may_fail=True)
    ref_name = head_ref.stdout.strip() if head_ref.ok else ""
    if ref_name != f"refs/heads/{branch}":
        detail = redact_text(ref_name) or "HEAD détachée"
        logger.error("[git] %s : HEAD n'est pas sur la branche %s — commit refusé", repo_name, branch)
        return CmdResult(1, "", f"HEAD n'est pas sur la branche `{branch}` ({detail}) — commit refusé")
    head = run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=repo_dir, may_fail=True)
    head_sha = head.stdout.strip() if head.ok else ""
    if not head.ok or not head_sha:
        logger.error("[git] %s : branche %s introuvable — commit refusé", repo_name, branch)
        return CmdResult(1, "", f"branche `{branch}` introuvable ou git indisponible — commit refusé")
    head_tree = run(["git", "rev-parse", f"{head_sha}^{{tree}}"], cwd=repo_dir, may_fail=True)
    if head_tree.ok and current == head_tree.stdout.strip():
        # Lot 71 (reprise) : rien de neuf à committer MAIS la branche porte peut-
        # être des commits non publiés (run interrompu entre commit et push) —
        # on poursuit vers le push au lieu d'échouer sur « nothing to commit ».
        # (L'appelant ne passe ici qu'après has_changes() OU en reprise avec des
        # commits en attente : un push « Everything up-to-date » est sans effet.)
        # Lot 84 : l'arbre de head_sha égale l'arbre vérifié (contrôle juste
        # au-dessus) — c'est LUI le SHA à pousser explicitement.
        logger.info("[git] %s : aucun changement à committer — poursuite avec les commits existants de `%s`",
                    repo_name, branch)
        push_sha = head_sha
    else:
        if conventional:
            commit_cmd = ["git", "commit-tree", current, "-p", head_sha, "-m", message, "-m", COMMIT_TRAILER]
        else:
            commit_cmd = ["git", "commit-tree", current, "-p", head_sha, "-m", f"Auto: {message}"]
        result = run(commit_cmd, cwd=repo_dir, timeout=timeout)
        if not result.ok:
            logger.error("[git] Échec du commit sur %s", repo_name)
            return result
        commit_sha = result.stdout.strip()
        if not commit_sha:
            return CmdResult(1, "", "git commit-tree n'a pas renvoyé de SHA — commit refusé (échec fermé)")
        moved = run(["git", "update-ref", "-m", "opencode-pipeline", f"refs/heads/{branch}", commit_sha, head_sha],
                    cwd=repo_dir, may_fail=True)
        if not moved.ok:
            detail = redact_text((moved.stderr or moved.stdout or "").strip()[-200:])
            raise PublicationMismatch(
                f"la branche `{branch}` a changé pendant la publication (update-ref atomique refusé"
                + (f" : {detail}" if detail else "") + ") — rien n'est commité sur la branche ni poussé"
            )
        logger.info("[git] Commit créé sur %s (branche %s)", repo_name, branch)
        push_sha = commit_sha
    if dry_run:
        logger.info("[DRY RUN] git push ignoré pour %s (branche %s)", repo_name, branch)
        return CmdResult(0, "[DRY RUN] push simulé, rien envoyé", "")
    if not push:
        logger.info("[git] Livraison locale : push non tenté pour %s (branche %s)", repo_name, branch)
        return CmdResult(0, "[LIVRAISON LOCALE] commit conservé sans push", "")
    env = _git_auth_env(token, gitlab_url)
    tip = run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=repo_dir, may_fail=True)
    tip_sha = tip.stdout.strip() if tip.ok else ""
    if tip_sha != push_sha:
        # Lot 84 : la branche locale a bougé entre la validation et le push (processus
        # survivant, intervention manuelle). Le refspec explicite reste correct — le
        # push livre EXACTEMENT le SHA vérifié — mais l'écart est tracé : ce n'est
        # PAS un motif de refus (refuser jetterait le travail validé à la place de
        # publier le bon contenu).
        logger.warning(
            "[git] %s : la branche %s a bougé depuis la validation (%s → %s) — le SHA vérifié %s "
            "est poussé explicitement, le pointeur local n'est pas suivi",
            repo_name, branch, push_sha[:12], tip_sha[:12] or "(illisible)", push_sha[:12],
        )
    push_result: CmdResult | None = None
    for attempt in range(1, _PUSH_MAX_ATTEMPTS + 1):
        # Le commit n'est JAMAIS refait : chaque tentative de push repart du
        # MÊME SHA vérifié (lot 84 : refspec `<sha>:refs/heads/<branche>` —
        # rejouer un push identique est sans effet si le premier a abouti —
        # « Everything up-to-date »).
        push_result = _push(repo_dir, remote, branch, push_sha, env=env, timeout=timeout)
        if push_result.ok:
            logger.info("[git] Push réussi sur %s (branche %s)", repo_name, branch)
            return push_result
        kind = classify_push_failure(push_result.stderr or push_result.stdout or "")
        if kind != "transient":
            logger.error("[git] Échec du push sur %s (branche %s) : erreur %s, pas de nouvel essai",
                         repo_name, branch, kind)
            return push_result
        if attempt >= _PUSH_MAX_ATTEMPTS:
            break
        wait = min(_PUSH_RETRY_WAIT_SEC * (2 ** (attempt - 1)), _PUSH_RETRY_MAX_SEC)
        logger.warning("[git] Push sur %s : erreur transitoire (tentative %d/%d) — nouvel essai dans %.0fs",
                       repo_name, attempt, _PUSH_MAX_ATTEMPTS, wait)
        time.sleep(wait)
    logger.error("[git] Échec du push sur %s (branche %s)", repo_name, branch)
    assert push_result is not None  # la boucle a au moins un essai
    return push_result


def write_local_patch(repo_dir: Path, branch: str, base_ref: str) -> bytes | None:
    """Lot interne 49 (L41-0) : `git format-patch <base>..<branche> --stdout` pour
    la livraison locale. Retourne les octets BRUTS (text=False : aucune perte
    d'encodage dans un diff), ou None si la branche n'a aucun commit au-dessus de
    base. Lève GitCommandError en cas d'échec git ou de nom invalide (lot 72 :
    `f"{base}..{branch}"` avec un nom option-like ne serait pas une révision —
    appelant responsable du message)."""
    validate_branch_name(branch)
    validate_branch_name(base_ref)
    result = run(["git", "format-patch", f"{base_ref}..{branch}", "--stdout"],
                 cwd=repo_dir, text=False)
    if not result.ok:
        detail = _to_text(result.stderr) or _to_text(result.stdout)
        raise GitCommandError(
            f"{repo_dir.name} : git format-patch {base_ref}..{branch} a échoué "
            f"(exit {result.exit_code}) : {detail.strip()[-300:]}"
        )
    payload = result.stdout if isinstance(result.stdout, bytes) else result.stdout.encode()
    if not payload.strip():
        return None
    return payload


# --- Lot 20 : commits et changements de branche de l'IA annulés ---------------------------
def git_position(repo_dir: Path) -> tuple[str | None, str] | None:
    """(branche courante ou None si HEAD détachée, sha de HEAD), ou None si git ne répond pas."""
    try:
        head = run(["git", "rev-parse", "HEAD"], cwd=repo_dir, may_fail=True)
        if not head.ok or not head.stdout.strip():
            return None
        ref = run(["git", "symbolic-ref", "-q", "HEAD"], cwd=repo_dir, may_fail=True)
        return (ref.stdout.strip() or None, head.stdout.strip())
    except Exception:  # noqa: BLE001 — la vérification ne doit jamais faire planter la tâche
        return None


def undo_agent_git_writes(repo_dir: Path, before: tuple[str | None, str] | None) -> str | None:
    """Revient à `before` si l'IA a commité ou changé de branche. Les fichiers restent dans
    l'arbre de travail (`reset --soft`) : ils passeront par le commit du pipeline, donc par gitleaks.
    Renvoie un message si quelque chose a été annulé (préfixe « ÉCHEC » si le retour a échoué)."""
    if before is None:
        return None
    after = git_position(repo_dir)
    if after is None or after == before:
        return None
    ref, head = before
    try:
        if ref and after[0] != ref:
            run(["git", "symbolic-ref", "HEAD", ref], cwd=repo_dir, may_fail=True)
        run(["git", "reset", "-q", "--soft", head], cwd=repo_dir, may_fail=True)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning("[git] retour au point de départ impossible : %s", exc)
    if git_position(repo_dir) != before:
        return (f"ÉCHEC : l'IA a commité ou changé de branche ({after[1][:10]}) et le pipeline "
                f"n'a pas pu revenir à {head[:10]}")
    what = []
    if ref and after[0] != ref:
        what.append(f"changé de branche ({after[0] or 'HEAD détachée'})")
    if after[1] != head:
        what.append("commité")
    return ("L'IA a " + (" et ".join(what) or "déplacé HEAD") + " : annulé. Ses modifications restent "
            "dans les fichiers et passent par le commit du pipeline (gitleaks compris).")


# --- Lot 70 : état d'entrée du dépôt restauré entre tentatives -----------------
# Écart lot 69 : après un timeout ou une erreur serveur AU MILIEU d'un appel,
# les fichiers déjà modifiés restent en place et la tentative suivante (reprise
# technique ou modèle de secours) démarre sur un dépôt à moitié travaillé, sans
# remise à zéro ni signalisation. Ici : remise à l'état d'entrée VÉRIFIÉE quand
# elle est possible ; l'appelant (opencode_runner) ajoute sinon une note au
# prompt pour que le modèle sache qu'il repart peut-être d'un travail partiel.
# Lot 74 : ces commandes tournent APRÈS une tentative de l'IA, qui a pu poser
# `filter.<nom>.smudge` dans .git/config — `reset --hard` applique les filtres
# smudge et `git status` peut lancer les filtres clean : le garde du lot 16
# (assert_safe_git_config) est donc appelé AVANT, et chaque commande reçoit un
# environnement SANS secrets (untrusted_env) — même si le garde était contourné
# un jour, le filtre exécuté ne verrait aucun token du pipeline.
def worktree_est_propre(repo_dir: Path) -> bool | None:
    """True si l'arbre de travail est propre (aucune modification suivie, aucun
    fichier non suivi), False s'il est sale, None si git ne répond pas (dossier
    non versionné, dépôt cassé) — l'appelant ne doit JAMAIS conclure sur None
    (on ne restaure qu'à partir d'un état connu et propre).

    Lot 74 : None aussi quand .git/config contient une clé à risque
    (UnsafeGitConfig) — `git status` peut lancer les filtres clean d'un fichier
    modifié : une config posée par l'IA est refusée avant, jamais exécutée,
    et la conclusion reste « je ne conclus rien » (contrat existant)."""
    try:
        assert_safe_git_config(repo_dir)   # lot 74 : status peut lancer un filtre clean
    except (UnsafeGitConfig, GitCommandError) as exc:
        logger.error("[git] %s : propreté indécidable — %s", repo_dir.name, redact_text(str(exc)))
        return None
    except Exception:  # noqa: BLE001 — l'état du dépôt ne doit jamais faire planter l'appel
        return None
    try:
        result = run(["git", "status", "--porcelain=v1", "--untracked-files=normal"],
                     cwd=repo_dir, may_fail=True, timeout=60, env=untrusted_env())
    except Exception:  # noqa: BLE001 — l'état du dépôt ne doit jamais faire planter l'appel
        return None
    if not result.ok:
        return None
    return not result.stdout.strip()


def restaure_etat_initial(repo_dir: Path, position: tuple[str | None, str] | None) -> bool:
    """Remet le dépôt dans l'état `position` (un retour de git_position pris à
    l'ENTRÉE de l'appel, lot 70) : branche réancrée, `reset --hard` sur le sha
    d'entrée, fichiers non suivis apparus depuis supprimés (`git clean -fd` —
    les fichiers IGNORÉS sont préservés : un .env ignoré n'est jamais effacé).
    Les commits éventuels de la tentative perdue sont abandonnés avec elle :
    ils seraient de toute façon annulés par le lot 20 en fin d'appel échoué.
    Retourne True si l'état d'entrée est VÉRIFIÉ retrouvé (position ET
    propreté), False sinon — l'appelant doit alors prévenir le modèle plutôt
    que de lui faire confiance. Ne s'applique qu'à un dépôt qui était PROPRE à
    l'entrée : c'est la garantie que tout ce qui est annulé vient de la
    tentative perdue, jamais de l'utilisateur.

    Lot 74 : `reset --hard` applique les filtres smudge et la vérification
    finale lance `git status` (filtres clean) — une tentative perdue a pu poser
    `filter.<nom>.*` dans .git/config : le garde du lot 16 est appelé AVANT
    toute commande git (refus → rien n'est lancé, False, clés journalisées
    redigées) et TOUTES les commandes reçoivent un environnement sans secrets
    (`untrusted_env`, HOME/PATH conservés) — défense en profondeur : même un
    garde contourné ne montrerait aucun token à un filtre."""
    if position is None:
        return False
    ref, head = position
    try:
        assert_safe_git_config(repo_dir)   # lot 74 : reset --hard applique les filtres smudge
    except (UnsafeGitConfig, GitCommandError) as exc:
        logger.error("[git] %s : restauration refusée — %s", repo_dir.name, redact_text(str(exc)))
        return False
    except Exception:  # noqa: BLE001 — la restauration ne doit jamais faire planter l'appel
        return False
    env = untrusted_env()   # lot 74 : aucun secret du pipeline visible d'un éventuel filtre
    try:
        if ref:
            run(["git", "symbolic-ref", "HEAD", ref], cwd=repo_dir, may_fail=True, env=env)
        reset = run(["git", "reset", "-q", "--hard", head], cwd=repo_dir, may_fail=True, env=env)
        clean = run(["git", "clean", "-qfd"], cwd=repo_dir, may_fail=True, env=env)
    except Exception:  # noqa: BLE001 — la restauration ne doit jamais faire planter l'appel
        return False
    if not (reset.ok and clean.ok):
        return False
    return git_position(repo_dir) == position and worktree_est_propre(repo_dir) is True

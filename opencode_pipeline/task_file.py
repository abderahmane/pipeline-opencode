"""Tâche fichier (L41-0, lot interne 49) : chargement et validation stricte de
`main.py --task-file CHEMIN`.

Format (identique à celui de la source files L41-2) :

    ---
    repos: todo-backend, todo-frontend
    groupe: demo
    ---
    ## Description
    ...

    ## Prompt
    ...

Règles de validation (toutes AVANT tout démarrage d'agent, toute opération git) :
- chemin résolu SOUS le répertoire courant ou sous TASKS_DIR — règle de
  résolution : un chemin relatif est résolu contre le CWD ; les chemins
  absolus ne sont acceptés que s'ils tombent sous les mêmes racines (aucune
  exception) ;
- fichier RÉGULIER uniquement (lien symbolique refusé, lstat + O_NOFOLLOW),
  lisible, non vide, UTF-8 STRICT, taille ≤ TASK_FILE_MAX_BYTES (défaut 64 Kio) ;
- en-tête entre deux lignes `---` : clés reconnues `repos` et `groupe` seules
  (toute autre clé est refusée, doublons refusés) ; `repos` requis — sinon
  refus, sauf `--repo NOM` fourni ;
- chaque repo passe par `_repo_dir_problem` (nom simple, présent dans
  GITLAB_REPOS, dossier direct de DATA_DIR, pas un lien) ET doit être déjà
  cloné (la livraison locale n'utilise jamais GITLAB_TOKEN pour cloner) ;
- Description/Prompt : sections `## Description` / `## Prompt` via
  `_extract_section` (réutilisée telle quelle, SANS déplacement — le
  déplacement en module commun est listé pour L41-2), mêmes replis que pour
  les issues : description = section ou première ligne du corps (équivalent
  du titre d'issue, qui n'existe pas dans un fichier), prompt = section ou
  corps entier. Le PROMPT extrait part vers le fournisseur IA — jamais un
  chemin : refuser tout fichier hors des dossiers autorisés est précisément
  la barrière anti-exfiltration.

La confiance repose sur les droits du dossier (décision de la spécification) :
ALLOWED_AUTHORS ne s'applique pas à cette source ; Author vaut la constante
`local-file`.
"""
from __future__ import annotations

import logging
import os
import re
import stat
from pathlib import Path

from .config import Config

logger = logging.getLogger(__name__)

_TASK_FILE_AUTHOR = "local-file"
_HEADER_KEY_RE = re.compile(r"(repos|groupe|design)\s*:\s*(.*)")
_REPO_SPLIT_RE = re.compile(r"\s*,\s*")


class TaskFileError(Exception):
    """Refus d'un fichier de tâche — message destiné à l'opérateur, sans détail
    secret (les chemins sont affichés tels quels, ils ne sont pas des secrets)."""


def _read_strictly(path: Path, max_bytes: int) -> str:
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise TaskFileError(f"fichier absent : {path}") from exc
    except OSError as exc:
        raise TaskFileError(f"fichier illisible : {path} ({exc})") from exc
    if stat.S_ISLNK(info.st_mode):
        raise TaskFileError("lien symbolique refusé (fichier régulier attendu)")
    if not stat.S_ISREG(info.st_mode):
        raise TaskFileError("fichier régulier attendu")
    if info.st_size == 0:
        raise TaskFileError("fichier vide")
    if info.st_size > max_bytes:
        raise TaskFileError(
            f"fichier trop gros : {info.st_size} octets > TASK_FILE_MAX_BYTES ({max_bytes})"
        )
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, os.O_RDONLY | nofollow)
    except OSError as exc:
        raise TaskFileError(f"fichier illisible : {path} ({exc})") from exc
    try:
        data = os.read(fd, max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:   # course : taille re-vérifiée APRÈS lecture
        raise TaskFileError(f"fichier trop gros : > TASK_FILE_MAX_BYTES ({max_bytes})")
    if not data:
        raise TaskFileError("fichier vide")
    try:
        text = data.decode("utf-8")   # UTF-8 STRICT
    except UnicodeDecodeError as exc:
        raise TaskFileError(f"encodage refusé : UTF-8 strict requis ({exc})") from exc
    if not text.strip():
        raise TaskFileError("fichier vide (aucun contenu utile)")
    return text


def design_flag(text: str) -> bool:
    """`design: oui` dans l'en-tête : demande la revue de conception de la tâche."""
    from .design_review import is_flag
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---" or "---" not in lines[1:]:
        return False
    for raw in lines[1:lines.index("---", 1)]:
        match = _HEADER_KEY_RE.fullmatch(raw.strip())
        if match and match.group(1) == "design":
            return is_flag(match.group(2))
    return False


def _parse_header(text: str, extra_repos: list[str] | None) -> tuple[list[str], str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise TaskFileError("format attendu : première ligne « --- » (en-tête repos/groupe)")
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise TaskFileError("en-tête non fermé : deuxième ligne « --- » attendue") from exc
    repos: list[str] = []
    groupe = ""
    for raw in lines[1:end]:
        stripped = raw.strip()
        if not stripped:
            continue
        match = _HEADER_KEY_RE.fullmatch(stripped)
        if not match:
            raise TaskFileError(
                f"clé d'en-tête inconnue ou mal formée : {stripped[:80]!r} (clés reconnues : repos, groupe, design)"
            )
        key, value = match.group(1), match.group(2).strip()
        if key == "design":
            continue   # lu par design_flag() (revue de conception demandée pour cette tâche)
        if key == "repos":
            if repos:
                raise TaskFileError("clé d'en-tête dupliquée : repos")
            repos = [seen for seen in dict.fromkeys(v for v in _REPO_SPLIT_RE.split(value) if v)]
        else:
            if groupe:
                raise TaskFileError("clé d'en-tête dupliquée : groupe")
            groupe = value
    if not repos:
        if extra_repos:
            repos = list(dict.fromkeys(extra_repos))
        else:
            raise TaskFileError(
                "aucun repo indiqué : en-tête « repos: a, b » attendu, ou option --repo NOM"
            )
    body = "\n".join(lines[end + 1:])
    return repos, groupe, body


def load_task_file(config: Config, raw_path: str | Path,
                   extra_repos: list[str] | None = None) -> dict:
    """Valide `--task-file CHEMIN` et retourne la tâche (même dictionnaire que
    `issue_to_task`). Lève `TaskFileError` avec un message clair pour tout refus ;
    AUCUN effet de bord avant validation complète (agent non démarré, git intact)."""
    path = Path(raw_path)
    resolved = path.resolve()
    # Règle de résolution (documentée) : un chemin relatif est résolu contre le
    # répertoire courant ; le résultat doit tomber sous le CWD ou TASKS_DIR —
    # sans exception pour les chemins absolus.
    allowed_roots = [Path.cwd().resolve(), config.tasks_dir.resolve()]
    if not any(resolved == root or root in resolved.parents for root in allowed_roots):
        raise TaskFileError(
            f"chemin hors des dossiers autorisés (répertoire courant ou TASKS_DIR="
            f"{config.tasks_dir}) : {raw_path}"
        )
    task_id = resolved.stem
    if not task_id or task_id.startswith("."):
        raise TaskFileError(f"identifiant de tâche invalide (nom de fichier) : {resolved.name!r}")

    text = _read_strictly(path, config.task_file_max_bytes)
    repos, groupe, body = _parse_header(text, extra_repos)

    # Import tardif : _repo_dir_problem vit dans pipeline (déplacement listé pour
    # un autre sous-lot uniquement) ; l'import à l'intérieur de la fonction évite
    # tout cycle d'import.
    from .pipeline import _repo_dir_problem
    for repo in repos:
        problem = _repo_dir_problem(config, repo)
        if problem:
            raise TaskFileError(f"repo {repo!r} refusé : {problem}")
        if not (config.data_dir / repo / ".git").exists():
            raise TaskFileError(
                f"repo {repo!r} non cloné dans {config.data_dir} — la livraison locale "
                "n'utilise jamais GITLAB_TOKEN : clonez le dépôt avant --task-file"
            )

    from .gitlab_client import (
        _extract_section,  # réutilisée telle quelle (pas de déplacement)
        extract_acceptance_criteria,
    )
    description = _extract_section(body, "Description")
    if not description and body.strip():
        description = body.strip().splitlines()[0][:200]
    prompt = _extract_section(body, "Prompt") or body
    if not prompt.strip():
        raise TaskFileError("prompt vide : section « ## Prompt » ou corps du fichier attendus")

    task = {
        "row_number": task_id,
        "Repo": ",".join(repos),
        "Groupe": groupe,
        "Description": description,
        "Prompt": prompt,
        "Author": _TASK_FILE_AUTHOR,
        **({"Criteres": extract_acceptance_criteria(body)} if extract_acceptance_criteria(body) else {}),
        **({"Design": True} if design_flag(text) else {}),
    }
    logger.info("[TÂCHE FICHIER] %s acceptée : repos=%s, groupe=%r", task_id, repos, groupe)
    return task

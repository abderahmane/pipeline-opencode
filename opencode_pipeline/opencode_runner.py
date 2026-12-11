"""
Appels à `opencode run` — équivalent des nodes n8n "Générer nom de branche (IA)"
et "Exécuter OpenCode".
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
import tempfile
import time
import unicodedata
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import agent_runner, devmode, env_flags, host_slots, origin_runtime
from .agent_permissions import OPENCODE_INLINE_CONFIG, agent_permission_env
from .bounded_log import BoundedLog, output_limits, read_tail
from .git_ops import (
    git_position,
    redact_text,
    restaure_etat_initial,
    worktree_est_propre,
)
from .hardening import (
    INTERNAL_SECRET_ENV_VARS,
    SECRET_ENV_VARS,
    commandes_affichees,
    untrusted_env,
)
from .parallel_slots import SlotError
from .procgroup import run_in_process_group
from .runtime_guard import require_v1

if TYPE_CHECKING:  # lot 69 : annotation seule — model_fallback importe ce module
    from .model_fallback import FallbackPolicy


def _build_cmd(prompt: str, modele: str, command: str | None) -> list[str]:
    """Commande `opencode run` pour UN modèle (lot 69 : reconstruite par tentative,
    le modèle change le long de la chaîne de fallback).

    Lot 82 (audit IA-07) : le prompt passe EN DERNIER, APRÈS « -- » — aucun
    contenu (même un texte commençant par « - », jamais neutralisé par
    sanitize_prompt, qui préserve l'original) ne peut plus être interprété comme
    une option par le parseur d'opencode. Les options sont posées AVANT « -- » :
    tout ce qui suit le séparateur est positionnel."""
    cmd = ["opencode", "run", "--model", modele, "--print-logs", "--log-level", "DEBUG",
       *effort_arguments()]
    if command:
        cmd += ["--command", command]
    cmd += ["--", prompt]
    return cmd


# Lot 69 : segment de sortie DEPUIS le dernier marqueur de tentative. Le split
# historique ne connaissait que « === [RETRY] » ; le fallback ajoute
# « === [FALLBACK] » (mêmes délimiteurs, aucun mot-clé d'erreur dans le texte du
# marqueur : la classification ne doit jamais se contaminer elle-même).
_SEGMENT_RE = re.compile(r"=== \[(?:RETRY|FALLBACK)\]")

# Lot 70 (écart 3) : note ajoutée au prompt de toute tentative APRÈS la
# première. Texte SANS aucun mot-clé d'erreur (aucun code HTTP, ni « rate
# limit », ni « server »… : la classification du segment suivant ne doit jamais
# se contaminer elle-même — même discipline que les marqueurs ci-dessus). Elle
# couvre le cas général — restauration effectuée ou impossible — car les
# fichiers ignorés par git ne sont jamais restaurés (reset --hard et clean -fd
# ne les touchent pas) : le modèle doit vérifier l'état réel avant de travailler.
_NOTE_ETAT_DEPOT = (
    "\n\nNote du pipeline : une tentative précédente a été arrêtée en cours "
    "d'exécution et le dépôt a pu être modifié à moitié. L'état d'entrée a été "
    "restauré quand c'était possible, mais des restes partiels (notamment des "
    "fichiers ignorés par git) peuvent subsister : commence par vérifier l'état "
    "du dépôt, puis réalise intégralement la tâche décrite ci-dessus.\n\n"
)


def _segment_depuis_marqueur(log_file: Path, taille: int) -> str:
    """Fin du log depuis le DERNIER marqueur de tentative ([RETRY] ou [FALLBACK]).

    Sans marqueur (première tentative) : le log entier. Comportement identique
    à l'ancien `.split("=== [RETRY]")[-1]` tant qu'aucun fallback n'a eu lieu."""
    return _SEGMENT_RE.split(read_tail(log_file, taille, marker=False))[-1]


def _run_ai(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """Lot 16 : opencode dans le service agent si AGENT_RUNNER_URL est posé (README « Conteneur IA séparé »).
    Lot 84 (bloquant sécurité n°4) : en exécution locale, le cgroup est OBLIGATOIRE
    (require_cgroup=True) — un opencode sans filet qui repart un descendant peut
    avancer la branche pendant la publication ; le service agent distant applique
    la même exigence côté serveur (agent_server._execute)."""
    gate = host_slots.current()
    if gate is not None:
        # Host recipe only: no environment switch enables this path. The
        # trusted adapter owns containment and verifies termination independently.
        def dispatch(remaining: float) -> subprocess.CompletedProcess[Any]:
            options = {**kwargs, 'timeout': remaining}
            if gate.dispatcher is not None:
                return gate.dispatcher(cmd, **options)
            if agent_runner.agent_url():
                return agent_runner.run_remote(cmd, **options)
            return run_in_process_group(cmd, require_cgroup=True, **options)

        timeout = kwargs.get('timeout')
        if isinstance(timeout, bool) or not isinstance(timeout, (float, int)):
            raise SlotError('délai IA explicite requis')
        return gate.run(dispatch, timeout)
    if agent_runner.agent_url():
        return agent_runner.run_remote(cmd, **kwargs)
    return run_in_process_group(cmd, require_cgroup=True, **kwargs)


def _commande_affichable(cmd: list[str], limite_arg: int = 160) -> str:
    """Lot 30 : commande opencode pour affichage de débogage (SHOW_COMMANDS).

    Redigée d'abord (un prompt collé depuis une issue peut contenir un motif de
    token), puis tronquée : le prompt est un argument potentiellement très long
    et l'affichage doit rester lisible. Les secrets réels ne passent de toute
    façon jamais par argv (env assainie via untrusted_env)."""
    parties: list[str] = []
    for partie in cmd:
        texte = redact_text(partie)
        if len(texte) > limite_arg:
            texte = texte[:limite_arg] + f"…({len(texte)} car.)"
        parties.append(texte)
    return " ".join(parties)

logger = logging.getLogger(__name__)

# Erreur renvoyée par la passerelle IA de test quand son jeton amont est refusé. opencode peut
# alors terminer avec le code 0 : on la détecte dans la sortie pour déclencher le retry borné
# (OPENCODE_MAX_TRIES) puis l'arrêt, au lieu de valider une tâche qui n'a rien fait.
UPSTREAM_AUTH_MARKER = "Upstream authentication failed"
EXIT_UPSTREAM_AUTH = 75


# --- Tri des échecs : réessayer ne sert à rien pour une limite de débit ou une erreur permanente ---------
# Une limite de débit ne se lève pas en 5 s (et opencode a déjà patienté de son côté), une clé refusée ou un
# modèle inconnu ne se corrigent pas en rejouant. Le reste (500, « Unexpected server error », « Bad Request »
# intermittent des modèles gratuits, passerelle instable...) reste réessayé comme avant.
# Contexte exigé pour les codes HTTP (« status 429 », « HTTP 401 », « Error: 404 ») : un nombre isolé dans la
# sortie de l'IA ne suffit pas. Seule la fin de la tentative en échec est examinée.
_STATUS = r"(?:status(?:[ _]?code)?|http|error)\D{0,12}"
_RATE_LIMIT_RE = re.compile(
    _STATUS + r"429\b|rate[ _-]?limit|too many requests|quota (?:exceeded|exhausted)|resource[ _]exhausted",
    re.IGNORECASE,
)
_PERMANENT_RE = re.compile(
    _STATUS + r"(?:401|403|404)\b|unauthori[sz]ed|forbidden|invalid[ _]api[ _]key|incorrect api key"
    r"|model[ _]not[ _]found|unknown model|required to use the free tier",
    re.IGNORECASE,
)


# --- Lot 76 : la classification lit le MESSAGE D'ERREUR FINAL, pas tout le log ----------------------
# Quand opencode arrête une tâche sur une erreur du fournisseur (402 crédits, 429, 5xx...),
# cette erreur est rendue à la TOUTE FIN de la tentative. Tout le reste du log est le CONTENU
# produit par l'IA : code écrit, extraits repris par les tests en échec, résumés. Les motifs
# textuels de classification (« HTTP 402 », « quota exceeded », « rate limit »...) peuvent donc
# se trouver dans ce contenu sans qu'aucune erreur fournisseur n'ait eu lieu — et décidaient à
# tort d'un changement de modèle, d'une remise en status::todo ou d'un arrêt de lot. Deux
# garde-fous, appliqués par final_error_text() à toute classification textuelle :
#   1. fenêtre : seuls les FINAL_ERROR_WINDOW_CHARS derniers caractères sont lus (l'erreur
#      réelle est la dernière chose écrite avant l'arrêt) ;
#   2. forme : les lignes qui ressemblent à du code (indentées, guillemets, syntaxe, diff,
#      préfixes pytest, URL) sont écartées.
# Coût assumé et documenté : une vraie erreur fournisseur rendue en JSON, entre guillemets ou
# noyée dans une ligne de code n'est plus reconnue — l'échec rejoint « unknown »/None :
# réessai même modèle (sémantique historique), JAMAIS de bascule automatique. Le faux positif
# (une bascule/décision injustifiée) coûtait plus cher que ce faux négatif borné.
FINAL_ERROR_WINDOW_CHARS = 400

_CODE_LIKE_LINE_RE = re.compile(
    r"^\s"                                    # indenté : code, docstring, contexte de diff
    r"|^[+\-*]"                               # ligne de diff (+/-) ou puce markdown
    r"|^E\s"                                  # préfixe pytest
    r"|[]{};=<>|*`]|\#"                       # syntaxe de code courante
    r"|['\"]"                                 # littéral de chaîne
    r"|//|/\*"                                # commentaires C/JS
    r"|\b(?:raise|throw|return|assert|expect|def |function |const |let |var |class )"
    r"|https?://",                            # URL : prose ou markdown, pas un message d'erreur
    re.IGNORECASE,
)


def final_error_text(text: str | None) -> str:
    """Région du message d'erreur final, débarrassée des lignes ressemblant à du code.

    Voir le bloc « Lot 76 » en tête de section : la classification des échecs IA ne doit
    plus être leurrée par le contenu produit par l'IA lui-même (code écrit citant
    « HTTP 402 … quota exceeded », sortie de test recopiant la ligne...). Retourne les
    dernières lignes plausibles d'un message d'erreur fournisseur — chaîne vide si rien
    ne ressemble à un message d'erreur (aucun motif ne pourra alors correspondre)."""
    if not text:
        return ""
    fin = text.rstrip()[-FINAL_ERROR_WINDOW_CHARS:]
    if "\n" in fin:
        # Ne pas commencer au milieu d'une ligne (coupe à la fenêtre) : repartir
        # au début de la première ligne complète.
        fin = fin[fin.index("\n") + 1:]
    return "\n".join(ligne for ligne in fin.splitlines()
                     if not _CODE_LIKE_LINE_RE.search(ligne))


def classify_failure(text: str) -> str | None:
    """'rate_limit', 'permanent', ou None (transitoire ou inconnu : on réessaie).

    Lot 76 : la lecture se borne au message d'erreur FINAL (final_error_text) —
    un motif repris du code produit par l'IA ne déclenche plus la décision."""
    texte = final_error_text(text)
    if not texte:
        return None
    if _RATE_LIMIT_RE.search(texte):
        return "rate_limit"
    if _PERMANENT_RE.search(texte):
        return "permanent"
    return None


# Indisponibilité du fournisseur (lot 43) : erreurs serveur transitoires qui,
# répétées tâche après tâche, signalent une panne du provider et non un bug de
# code — le déclencheur de la dégradation contrôlée (budgets/provider).
_PROVIDER_TRANSIENT_RE = re.compile(
    _STATUS + r"5\d\d\b|unexpected server error|internal server error|bad gateway"
    r"|service unavailable|upstream (?:server )?error|connection (?:reset|refused|timed? out)",
    re.IGNORECASE,
)


def classify_provider_failure(exit_code: int, text: str) -> bool:
    """Vrai si l'échec ressemble à une INDISPONIBILITÉ du fournisseur IA — et pas
    à un problème du code ni à une mauvaise configuration :

    - code 124 : notre timeout local a tué l'appel (le provider n'a pas répondu) ;
    - code 75 : la passerelle IA signale « Upstream authentication failed » (son
      jeton amont est refusé — le service est indisponible pour nous) ;
    - limite de débit (429/quota — classify_failure 'rate_limit') ;
    - erreur serveur transitoire (5xx, « Unexpected server error », passerelle...).

    Les erreurs PERMANENTES (401/403/404, modèle inconnu — classify_failure
    'permanent') valent False : c'est une configuration à corriger, pas une panne
    à attendre — la dégradation contrôlée ne doit pas masquer une config fausse.

    Lot 76 : la lecture textuelle se borne au message d'erreur FINAL
    (final_error_text) — le contenu produit par l'IA ne compte plus comme
    une indisponibilité du fournisseur."""
    if exit_code in (124, EXIT_UPSTREAM_AUTH):
        return True
    if classify_failure(text) == "rate_limit":
        return True
    return bool(_PROVIDER_TRANSIENT_RE.search(final_error_text(text)))


def _fail_fast_enabled() -> bool:
    """OPENCODE_FAIL_FAST (défaut true) : false rétablit « réessayer tout échec ».

    Lot 50 : lecture stricte (env_flags, dialecte 1/true/yes/on et 0/false/no/off).
    Config() a déjà validé la variable ; une valeur malformée lève ici aussi
    (fail-closed) au lieu d'être interprétée par le dialecte local — l'ancien
    « non » accepté en marge disparaît au profit du dialecte unique documenté."""
    return env_flags.env_bool("OPENCODE_FAIL_FAST", True)


# --- Effort de raisonnement de l'IA (lot 36) -----------------------------------------------------
# opencode (1.18.34 épinglé, comme les 1.19.x) n'a ni --effort ni --reasoning-effort :
# l'effort de raisonnement passe par --variant (« provider-specific reasoning effort,
# e.g. high, max, minimal », voir `opencode run --help`). Le drapeau reste
# surchargable (OPENCODE_EFFORT_FLAG) pour un build d'opencode qui exposerait
# l'effort sous un autre nom (--effort, --reasoning-effort).
DEFAULT_EFFORT_FLAG = "--variant"
DEFAULT_EFFORT_VALUE = "high"
_effort_warnings: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _effort_warnings:
        _effort_warnings.add(key)
        logger.warning("%s", message)


def effort_arguments() -> list[str]:
    """Arguments [drapeau, valeur] de l'effort de raisonnement, ou [] si désactivé.

    OPENCODE_REASONING_EFFORT (défaut high) : valeur transmise telle quelle à
    l'IA (provider-specific : minimal/low/medium/high/max/xhigh). Vide : le
    drapeau n'est pas transmis — comportement antérieur, effort par défaut du
    fournisseur. OPENCODE_EFFORT_FLAG (défaut --variant) : nom du drapeau CLI ;
    un nom mal formé est ignoré une fois pour toutes (repli sur le défaut)."""
    value = os.environ.get("OPENCODE_REASONING_EFFORT", DEFAULT_EFFORT_VALUE).strip()
    if not value:
        return []
    flag = os.environ.get("OPENCODE_EFFORT_FLAG", DEFAULT_EFFORT_FLAG).strip()
    if not (flag.startswith("--") and len(flag) > 2 and "=" not in flag and " " not in flag):
        _warn_once(
            "effort_flag",
            f"[IA] OPENCODE_EFFORT_FLAG={flag!r} ignoré (drapeau attendu, ex. --variant) : "
            f"repli sur {DEFAULT_EFFORT_FLAG}",
        )
        flag = DEFAULT_EFFORT_FLAG
    return [flag, value]


def probe_model(model: str, timeout: int) -> tuple[bool, str]:
    """Sonde minimale d'un modèle (lot 37, précontrôle opt-in MODEL_PROBE_ENABLED=true).

    Un appel « réponds OK » dans un dossier temporaire : aucun dépôt, aucun fichier du
    pipeline à portée. Retourne (ok, cause). La réponse n'est pas recopiée (au-delà de
    son existence) : elle contiendrait potentiellement des citations du prompt."""
    prompt = "Réponds uniquement par le mot OK."
    # Lot 124 : en mode agent, la sonde part dans le service agent, qui refuse tout cwd hors de son espace de travail
    # (« cwd hors de /data », HTTP 400) — un dossier temporaire du conteneur `pipeline` n'existe d'ailleurs pas chez
    # lui. Le dossier jetable est donc créé SOUS l'espace partagé (DATA_DIR, /data par défaut) : caché, vide,
    # supprimé en sortie ; aucun dépôt n'est son cwd.
    base = (os.environ.get("DATA_DIR", "").strip() or "/data") if agent_runner.agent_url() else None
    if base is not None and not Path(base).is_dir():
        # Sans ce garde-fou, FileNotFoundError serait lu plus bas comme « commande opencode introuvable ».
        return False, f"lancement impossible : espace de travail introuvable ({base}, DATA_DIR)"
    try:
        with tempfile.TemporaryDirectory(prefix=".opencode-probe-", dir=base) as tmp:
            proc = _run_ai(
                # Lot 82 (audit IA-07) : prompt EN DERNIER, après « -- » (voir _build_cmd).
                ["opencode", "run", "--model", model, *effort_arguments(), "--", prompt],
                cwd=Path(tmp), capture_output=True, text=True, timeout=timeout,
                stdin=subprocess.DEVNULL, env=untrusted_env(),
            )
    except subprocess.TimeoutExpired:
        return False, f"aucune réponse en {timeout}s (timeout)"
    except FileNotFoundError:
        return False, "commande 'opencode' introuvable"
    except OSError as exc:
        return False, f"lancement impossible : {type(exc).__name__}: {exc}"
    if proc.returncode == 0 and (proc.stdout or "").strip():
        return True, "le modèle a répondu"
    text = ((proc.stderr or "") + (proc.stdout or "")).strip()
    return False, redact_text(text[-200:]) or f"code de sortie {proc.returncode}"


def _has_upstream_auth_error(text: str) -> bool:
    return UPSTREAM_AUTH_MARKER in (text or "")


# Caractères de contrôle (hors \n et \t) qui n'ont rien à faire dans un prompt texte.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Commentaires HTML/Markdown (<!-- ... -->) — typiquement des instructions de
# template d'issue GitLab laissées par erreur dans le corps ("<!-- Décris le
# bug ici -->"). Sans rapport avec la tâche réelle, et provoquaient une erreur
# générique côté serveur OpenCode.
# Lot 76 : le retrait n'est PLUS une regex DOTALL — « <!--.*?--> » repartait pour
# chaque « <!-- » non fermé et rescanait tout le reste : 64 000 caractères de
# marqueurs ≈ 5 s (quasi-quadratique) et un prompt géant bloquait le lancement.
# _retire_commentaires_html() fait le même travail en un seul parcours (str.find).

# Caractères typographiques "smart" (souvent introduits par un copier-coller
# depuis Word/Notion/GitLab) remplacés par leur équivalent ASCII simple.
_SMART_CHARS_MAP = {
    "\u2018": "'", "\u2019": "'",   # apostrophes courbes
    "\u201c": '"', "\u201d": '"',   # guillemets courbes
    "\u2013": "-", "\u2014": "-",   # tirets demi/cadratin
    "\u2026": "...",                 # points de suspension
    "\u00a0": " ",                   # espace insécable
}


# Lot 76 : plafond de taille d'un prompt passé en ligne de commande. Linux refuse
# un ARGUMENT unique de plus de 131 072 octets (MAX_ARG_STRLEN) : une issue très
# longue (150 000 caractères...) faisait échouer le LANCEMENT même d'opencode
# (E2BIG → code 126 « impossible de lancer ») et la tâche était perdue à chaque
# essai. Le prompt est tronqué à une limite sûre (octets UTF-8), avec une note
# explicite en fin : l'IA sait que la suite du texte n'a pas été transmise.
PROMPT_ARG_MAX_OCTETS = 100_000
_NOTE_PROMPT_TRONQUE = (
    "\n\n[Note du pipeline : le texte de la tâche dépassait la taille maximale "
    "transmissible en ligne de commande et a été TRONQUÉ à cet endroit ; tout ce "
    "qui suivait dans l'issue d'origine n'a pas été transmis. Travaille avec le "
    "texte ci-dessus et signale explicitement toute décision prise sur une "
    "information manquante.]"
)


def _retire_commentaires_html(text: str) -> str:
    """Retire les commentaires <!-- ... --> FERMÉS, en un seul parcours linéaire.

    Sémantique identique à l'ancienne regex non-greedy : du premier « <!-- » au
    premier « --> » qui le suit ; un commentaire jamais fermé laisse le texte
    tel quel (rien n'est retiré derrière lui)."""
    if "<!--" not in text:
        return text
    out: list[str] = []
    pos = 0
    while True:
        start = text.find("<!--", pos)
        if start < 0:
            out.append(text[pos:])
            break
        end = text.find("-->", start + 4)
        if end < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        pos = end + 3
    return "".join(out)


def sanitize_prompt(text: str) -> str:
    """Nettoie un prompt avant de l'envoyer à OpenCode.

    Certains caractères (de contrôle, ou typographiques "smart" issus d'un
    copier-coller depuis Word/Notion/GitLab) provoquaient une erreur générique
    côté serveur OpenCode ("UnknownError" / "Unexpected server error") sans
    aucun détail utile dans les logs — normaliser le texte en amont évite le
    problème à la source plutôt que d'essayer de deviner quel caractère précis
    posait souci à chaque nouvelle tâche.

    Lot 76 : (1) les commentaires HTML sont retirés en un parcours linéaire
    (l'ancienne regex était quasi-quadratique sur des marqueurs non fermés) ;
    (2) le prompt est borné à PROMPT_ARG_MAX_OCTETS octets UTF-8 — au-delà,
    l'argument unique dépassait MAX_ARG_STRLEN (131 072) et le lancement
    d'opencode échouait (E2BIG) : la troncature, signalée par une note en fin
    de prompt, garantit que l'appel part toujours."""
    if not text:
        return text
    text = unicodedata.normalize("NFC", text)
    text = _retire_commentaires_html(text)
    for smart, plain in _SMART_CHARS_MAP.items():
        text = text.replace(smart, plain)
    text = _CONTROL_CHARS_RE.sub("", text)
    octets = text.encode("utf-8")
    if len(octets) > PROMPT_ARG_MAX_OCTETS:
        note = _NOTE_PROMPT_TRONQUE.encode("utf-8")
        text = octets[:PROMPT_ARG_MAX_OCTETS - len(note)].decode("utf-8", errors="ignore") \
            + _NOTE_PROMPT_TRONQUE
        logger.warning(
            "[IA] prompt tronqué à %d octets (limite de ligne de commande) — la fin du "
            "texte n'est pas transmise, une note le signale à l'IA",
            PROMPT_ARG_MAX_OCTETS,
        )
    return text


def slugify(text: str, max_len: int = 50) -> str:
    text = unicodedata.normalize("NFD", text or "")
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")  # retire les accents
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    return text.strip("_")[:max_len]


def generate_local_branch_name(resume_text: str) -> str:
    """Nomme une branche sans IA, avec suffixe unique par run."""
    import uuid
    slug = slugify(sanitize_prompt(resume_text)) or "tache"
    stamp = datetime.now(UTC).strftime("%y%m%d%H%M%S")
    return f"feat_{slug}_{stamp}_{uuid.uuid4().hex[:8]}"


def resume_branch_name(issue_iid: int) -> str:
    """Nom de branche DÉTERMINISTE pour la reprise d'une issue (lot 32).

    Sans horodatage ni uuid : toutes les reprises d'une même issue (--issue N
    --resume) tombent sur la MÊME branche, donc réutilisent les commits déjà
    poussés et la MR déjà ouverte. Dérivée uniquement de l'IID (stable) — pas
    de la description ni du titre, que l'utilisateur peut modifier entre deux
    reprises pour ajouter des instructions.
    """
    return f"feat_resume_issue{int(issue_iid)}"


def generate_branch_name(
    repo_dir: Path, resume_text: str, model: str, timeout: int = 120,
    max_tries: int = 1, retry_wait: float = 5,
) -> str:
    """Demande à l'IA un slug court pour nommer la branche ; repli sur un slugify
    manuel du résumé si l'appel échoue ou renvoie un résultat vide.

    max_tries > 1 : rejoue LE MÊME appel (même prompt, même modèle) jusqu'à
    max_tries fois en cas d'échec, pour absorber une erreur transitoire du
    serveur IA, avant de basculer sur le repli local.

    NOTE — divergence assumée par rapport au workflow n8n d'origine : là où n8n
    replie sur la Description/Groupe de la SEULE première tâche du lot, on replie
    ici sur `resume_text` (déjà le résumé joint de toutes les tâches du lot,
    voir pipeline.py). Sur un lot multi-tâches avec des Groupe différents, la
    branche reflète alors mieux tout le contenu poussé dessus. Sur un lot d'une
    seule tâche (cas le plus courant), le résultat est strictement identique.
    """
    prompt = sanitize_prompt(
        "Genere UNIQUEMENT un slug court (3 a 5 mots, minuscules, separes par des "
        "underscores, sans accents, sans ponctuation, sans phrase, juste le slug et "
        f"rien d'autre) qui resume cette/ces tache(s) : {resume_text}"
    )
    logger.info(
        "[IA] Génération du nom de branche — modèle=%s, cwd=%s, timeout=%ss, max_tries=%d, prompt(%d car.)=%r",
        model, repo_dir, timeout, max_tries, len(prompt), prompt[:200],
    )
    slug = ""
    for attempt in range(1, max_tries + 1):
        try:
            proc = _run_ai(
                # Lot 82 (audit IA-07) : prompt EN DERNIER, après « -- » (voir _build_cmd).
                ["opencode", "run", "--model", model, *effort_arguments(), "--", prompt],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                # Lot 73 : liste blanche sur l'environnement AMBIANT ; le contenu
                # injecté par le pipeline (permissions opencode) est de confiance
                # et passe après coup, sans être filtré.
                env={**untrusted_env(), **agent_permission_env()},
            )
            logger.debug(
                "[IA] Réponse brute (tentative %d/%d) — exit_code=%s, stdout=%r, stderr=%r",
                attempt, max_tries, proc.returncode, proc.stdout, proc.stderr,
            )
            if _has_upstream_auth_error(f"{proc.stdout}\n{proc.stderr}"):
                logger.warning(
                    "[IA] Nom de branche : %s (tentative %d/%d)", UPSTREAM_AUTH_MARKER, attempt, max_tries,
                )
            elif proc.returncode == 0 and proc.stdout.strip():
                slug = slugify(proc.stdout.strip().splitlines()[0])
                logger.info("[IA] Slug généré avec succès (tentative %d/%d) : %r", attempt, max_tries, slug)
                break
            logger.warning(
                "[IA] Échec génération du nom de branche (tentative %d/%d, exit_code=%s) : %s",
                attempt, max_tries, proc.returncode,
                (proc.stderr or proc.stdout or "réponse vide").strip()[:500],
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "[IA] Échec génération du nom de branche (tentative %d/%d) : timeout dépassé (%ss)",
                attempt, max_tries, timeout,
            )
        except FileNotFoundError as exc:
            logger.error("[IA] Échec génération du nom de branche : commande 'opencode' introuvable (%s)", exc)
            break  # inutile de rejouer : le binaire n'existe pas, ça ne changera pas
        except OSError as exc:
            logger.error("[IA] Échec génération du nom de branche : lancement impossible (%s: %s)", type(exc).__name__, exc)
            break  # même raisonnement : on bascule sur le repli local

        if attempt < max_tries:
            logger.info("[IA] Nouvel essai dans %.0fs (erreur possiblement transitoire)...", retry_wait)
            time.sleep(retry_wait)

    if not slug:
        slug = slugify(resume_text) or "tache"
        logger.info("[IA] Repli sur un slug généré localement (sans IA) : %r", slug)

    timestamp = datetime.now(UTC).strftime("%y%m%d%H%M%S")
    branch_name = f"feat_{slug}_{timestamp}"
    logger.info("[IA] Nom de branche final : %s", branch_name)
    return branch_name


def _merge_opencode_config(
    base: Mapping[str, Any], overlay: Mapping[str, Any], path: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Fusionne un overlay de confiance sans affaiblir les politiques existantes.

    Les blocs de permissions des agents planner et build sont remplacés
    intégralement : leur ordre est significatif dans OpenCode. Les autres objets
    sont fusionnés récursivement pour conserver,
    notamment, `permission.bash` et `instructions` injectés par le pipeline.
    """
    replace_paths = {
        ("agent", "planner", "tools"),
        ("agent", "planner", "permission"),
        ("agent", "build", "tools"),
        ("agent", "build", "permission"),
    }
    if path in replace_paths:
        return dict(overlay)

    merged: dict[str, Any] = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = _merge_opencode_config(current, value, (*path, str(key)))
        elif isinstance(value, Mapping):
            merged[key] = _merge_opencode_config({}, value, (*path, str(key)))
        else:
            merged[key] = value
    return merged


def run_task(
    repo_dir: Path, prompt: str, model: str, timeout: int, log_file: Path,
    max_tries: int = 1, retry_wait: float = 5,
    extra_env: Mapping[str, str] | None = None,
    config_overlay: Mapping[str, Any] | None = None,
    command: str | None = None,
    on_attempt: Callable[[int, int, int, float, str], None] | None = None,
    fallback: FallbackPolicy | None = None,
    fallback_report: dict[str, Any] | None = None,
    deadline_monotonic: float | None = None,
) -> tuple[int, str]:
    """Exécute une tâche OpenCode en streamant stdout+stderr directement dans le
    fichier de log (lu en direct par log-viewer.js). Capture drainée et bornée ;
    retourne (exit_code, fin_du_log_bornée). Exit 122 si capture tronquée/pleine,
    sans retry ni succès ambigu. Les petits logs restent retournés intégralement.

    Au timeout, TOUT le groupe de processus d'opencode est tué, et pas seulement le
    processus `opencode` : serveur local, LSP, npm/mvn lancés par l'agent...
    Voir procgroup.run_in_process_group.

    max_tries > 1 : rejoue LE MÊME appel (même prompt, même modèle) jusqu'à
    max_tries fois en cas d'échec, pour absorber une erreur transitoire du
    serveur IA (ex: "UnknownError"/"Unexpected server error") avant d'abandonner
    définitivement. Distinct de la boucle d'auto-correction des tests
    (pipeline._test_with_autocorrect) qui, elle, modifie le prompt avec l'erreur
    des tests et peut changer de modèle — ici on ne change RIEN, on réessaie
    juste le même appel tel quel.

    extra_env : variables à ajouter à l'environnement d'opencode (ex. le profil de
    hooks ECC). Elles passent par untrusted_env() comme tout le reste : impossible
    de réintroduire un secret du pipeline par ce biais.

    config_overlay : surcharge OpenCode de confiance, fusionnée dans
    OPENCODE_CONFIG_CONTENT APRÈS les permissions globales du pipeline. Les
    permissions `agent.planner.*` et `agent.build.*` sont remplacées
    intégralement afin de préserver leur ordre de priorité ; les autres objets
    sont fusionnés récursivement. None : comportement historique inchangé.

    command : commande opencode à invoquer RÉELLEMENT (`--command`, ex. la commande ECC
    `security`) ; le prompt devient alors ses arguments ($ARGUMENTS). Sans elle, le prompt
    est un simple message : écrire « utilise /code-review » dedans ne lance rien.

    on_attempt (lot 43) : callback optionnel appelé APRÈS CHAQUE tentative —
    (numéro, max_tries, code de sortie, durée en secondes mesurée, MODÈLE
    réellement utilisé pour cette tentative). Lot 70 (écart 2) : le modèle est
    passé explicitement — avec le fallback, la tentative N peut tourner sur un
    modèle de secours et le registre de consommation ne doit plus supposer le
    modèle principal. Sert à la traçabilité de la consommation (registre
    budgets, reprises techniques comptées séparément des corrections). None
    (défaut) : strictement aucun changement.

    deadline_monotonic (lot 70, écart 1) : échéance ABSOLUE (horloge
    time.monotonic — la même que budgets.now()) au-delà de laquelle AUCUNE
    nouvelle tentative n'est lancée. Vérifiée avant chaque tentative APRÈS la
    première (la première reste sous la garde de l'appelant, qui contrôle déjà
    le budget avant l'appel — sémantique historique du lot 43 inchangée) ; le
    délai de la tentative suivante est en plus PLAFONNÉ au temps restant, pour
    qu'un appel ne déborde jamais de l'échéance. Encadre les reprises
    techniques COMME les bascules de fallback : sans lui, une chaîne de 3
    modèles × 2 essais × TIMEOUT_DEV_SEC pouvait tenir ~3 h contre le budget
    d'une tâche. None (défaut) : aucun contrôle supplémentaire — les plafonds
    par étape existants restent seuls actifs.

    État du dépôt entre tentatives (lot 70, écart 3) : une tentative tuée au
    milieu (timeout, erreur serveur) peut avoir laissé des fichiers à moitié
    modifiés. Avant chaque nouvelle tentative, le dépôt est remis à l'état
    d'ENTRÉE (git_ops.restaure_etat_initial : reset --hard + clean -fd,
    fichiers ignorés préservés) quand il était propre à l'entrée — garantie
    que tout ce qui est annulé vient de la tentative perdue. Dans tous les
    cas, le prompt des tentatives suivantes porte _NOTE_ETAT_DEPOT : le modèle
    sait qu'un travail partiel a pu exister et vérifie l'état réel avant de
    travailler.

    fallback (lot 69) : politique de bascule automatique de modèles (model_fallback.
    FallbackPolicy), ou None. None (défaut) : comportement STRICTEMENT inchangé —
    la boucle ci-dessus rejoue le même modèle. Avec une politique : la requête est
    rejetée le long de la chaîne [model, *fallback.models] selon la catégorie de
    l'échec (credits/429/5xx/timeout/auth/modèle indisponible/inconnu — voir
    model_fallback.classify_model_failure) ; max_tries et retry_wait sont alors
    SUPERSEDÉS par les budgets de la politique (max_attempts_per_model,
    max_retries_transient, backoffs). Chaque bascule est tracée dans le log
    (marqueur « === [FALLBACK] ») et journalisée ; le nombre total de tentatives
    est borné par len(chaîne) × max_attempts_per_model — aucune boucle infinie.
    Les erreurs de lancement (122/126/127) ne sont ni rejouées ni basculées.

    fallback_report (lot 69) : dict rempli quand fallback est fourni — résultat
    structuré (success, modèle final, nombre de tentatives, trace par tentative
    {model, exit_code, duration_sec, category}, dernière erreur avec extrait
    redigé, budget_stop rempli si une échéance de temps a arrêté la chaîne —
    lot 70). Simple trace : la logique de décision ne le lit pas. L'appelant
    (pipeline) le transmet à ses journaux sans changer le contrat de retour
    (exit_code, output) — output reste la fin PURE du log de l'IA (jamais
    augmentée d'aucune annotation, la classification pipeline en dépend)."""
    try:
        require_v1()
        require_v1({**os.environ, **dict(extra_env or {})})
    except RuntimeError as exc:
        return 126, str(exc)
    maximum, return_maximum = output_limits()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    # permissions opencode (refus des commandes dangereuses) avant extra_env : voir agent_permissions
    # Lot 73 : liste blanche (untrusted_env) sur l'environnement AMBIANT seulement ;
    # le contenu injecté par le pipeline (permissions, extra_env : réglages ECC,
    # OPENCODE_CONFIG_CONTENT, contrôles E2E...) est de confiance par construction
    # et passe après coup sans être filtré. Garde redondante : les secrets du pipeline
    # n'y ont JAMAIS leur place, même injectés par erreur via extra_env.
    child_env = {**untrusted_env(), **agent_permission_env(), **dict(extra_env or {})}
    if config_overlay is not None:
        raw_inline = child_env.get(OPENCODE_INLINE_CONFIG, "")
        if raw_inline:
            try:
                parsed_inline = json.loads(raw_inline)
            except ValueError as exc:
                raise ValueError(
                    f"{OPENCODE_INLINE_CONFIG} doit contenir un objet JSON pour appliquer config_overlay"
                ) from exc
            if not isinstance(parsed_inline, dict):
                raise ValueError(
                    f"{OPENCODE_INLINE_CONFIG} doit contenir un objet JSON pour appliquer config_overlay"
                )
        else:
            parsed_inline = {}
        merged_inline = _merge_opencode_config(parsed_inline, config_overlay)
        child_env[OPENCODE_INLINE_CONFIG] = json.dumps(merged_inline, ensure_ascii=False)
    for secret_name in (*SECRET_ENV_VARS, *INTERNAL_SECRET_ENV_VARS):
        child_env.pop(secret_name, None)
    prompt = sanitize_prompt(prompt)

    # Lot 70 (écart 3) : état d'entrée du dépôt, pris UNE fois — la restauration
    # entre tentatives ne s'applique qu'à un dépôt propre à l'entrée (garantie
    # que rien d'utilisateur n'est annulé) ; None partout ailleurs (dossier non
    # versionné, git cassé) → pas de restauration, la note au prompt suffit.
    position_initiale = git_position(repo_dir)
    propre_a_l_entree = worktree_est_propre(repo_dir)
    head_initial = (position_initiale[1] if position_initiale else "") or ""

    # --- lot 69 : chaîne de modèles (un seul modèle si fallback est None) -----
    if fallback is not None:
        chaine = [model, *fallback.models]
        if fallback.timeout_sec:
            # Lot 70 (écart 1) : le remplacement est ANNONCÉ — cette variable
            # écrase le délai de l'appelant (TIMEOUT_DEV_SEC...) pour TOUTES les
            # tentatives de la chaîne, l'opérateur doit le voir dans les logs.
            logger.warning(
                "[IA][FALLBACK] MODEL_FALLBACK_TIMEOUT_SEC=%d remplace le délai de "
                "l'appelant (%ds) pour TOUTES les tentatives de cette chaîne",
                fallback.timeout_sec, timeout,
            )
            timeout = fallback.timeout_sec
        borne_globale = len(chaine) * fallback.max_attempts_per_model
        logger.info(
            "[IA][FALLBACK] activé — chaîne=%s, max %d essai(s)/modèle, catégories=%s",
            " -> ".join(chaine), fallback.max_attempts_per_model, ",".join(sorted(fallback.categories)),
        )
    else:
        chaine = [model]
        borne_globale = max_tries
    if command:
        logger.info("[IA] Commande opencode invoquée : %s", command)
    logger.info(
        "[IA] Exécution de la tâche — modèle=%s, cwd=%s, timeout=%ss, max_tries=%d, log=%s, prompt(%d car.)",
        model, repo_dir, timeout, max_tries, log_file, len(prompt),
    )
    logger.debug("[IA] Prompt complet envoyé : %r", "[prompt non journalisé]")
    # DEV_MODE : le prompt envoyé à l'IA est écrit en entier (masqué) ; sinon il reste hors des logs.
    devmode.log_prompt(f"envoyé à opencode (modèle {model}{', commande ' + command if command else ''})", prompt)
    if commandes_affichees():   # lot 30 : débogage opt-in, redigé et tronqué
        logger.info("[IA] Commande exécutée : %s (cwd=%s)",
                    _commande_affichable(_build_cmd(prompt, chaine[0], command)), repo_dir)

    exit_code = 1
    captured_bytes = 0
    tentative_globale = 0
    derniere_categorie: str | None = None

    def _tentative(modele_courant: str, append: bool, marker: str | None,
                   delai: float) -> tuple[int, float]:
        """UNE tentative : commande reconstruite pour le modèle courant et le
        prompt de CETTE tentative (note d'état du dépôt lot 70 à partir de la
        2e), capture bornée, marqueur écrit en tête de segment, gestion des
        exceptions de lancement. delai : timeout de CETTE tentative (plafonné
        au budget restant, lot 70). Retourne (exit_code, durée mesurée)."""
        nonlocal captured_bytes
        started_at = time.monotonic()
        with BoundedLog(log_file, maximum, append=append, secret_env=dict(extra_env or {}), raw_start=captured_bytes) as f:
            if marker:
                f.write(marker)
            try:
                proc = _run_ai(
                    _build_cmd(prompt_tentative, modele_courant, command),
                    cwd=repo_dir,
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    timeout=delai,
                    stdin=subprocess.DEVNULL,
                    env=child_env,
                )
                code = proc.returncode
                if getattr(proc, "output_truncated", False):
                    f.write("\n[OUTPUT_LIMIT] sortie distante tronquée ; execution refusee\n")
                    code = 122
            except subprocess.TimeoutExpired:
                f.write("\n[TIMEOUT] la tâche a dépassé le délai imparti\n")
                code = 124
            except FileNotFoundError as exc:
                f.write(f"\n[ERREUR] commande 'opencode' introuvable : {exc}\n")
                code = 127
            except OSError as exc:
                # Ex. E2BIG (prompt trop long pour la ligne de commande), EACCES... :
                # le lancement lui-même a échoué, rejouer à l'identique ne changera rien.
                f.write(f"\n[ERREUR] impossible de lancer 'opencode' : {type(exc).__name__}: {exc}\n")
                code = 126

        captured_bytes = f.raw_size
        if code == 0 and not f.error and not f.overflow:
            # Seul le segment de la tentative courante compte (le log est en append entre essais).
            if _has_upstream_auth_error(_segment_depuis_marqueur(log_file, 8192)):
                code = EXIT_UPSTREAM_AUTH
        if f.error:
            logger.error("[IA] capture de sortie impossible : %s", f.error)
            code = 126
        elif f.overflow:
            code = 122
        return code, time.monotonic() - started_at

    for index_modele, modele_courant in enumerate(chaine):
        essais_modele = 0
        basculer = False   # True seulement pour « next_model » : sinon tout break est un arrêt
        while True:
            # --- lot 70 (écart 1) : budgets vérifiés avant chaque NOUVELLE
            # tentative (tentative_globale = tentatives DÉJÀ LANCÉES ; la
            # première reste sous la garde de l'appelant, qui contrôle déjà le
            # budget avant l'appel — sémantique historique). Sans ce contrôle,
            # une chaîne de fallback (ou de simples reprises) multipliait les
            # fenêtres de timeout SANS reconsulter le budget de la tâche ni
            # celui du run.
            delai_tentative: float = timeout
            if tentative_globale > 0 and deadline_monotonic is not None:
                restant = deadline_monotonic - time.monotonic()
                if restant <= 0:
                    logger.error(
                        "[IA][BUDGET] échéance de temps dépassée : tentative %d non lancée "
                        "(budgets TASK_BUDGET_TOTAL_SEC / RUN_BUDGET_TOTAL_SEC) — aucune "
                        "nouvelle tentative",
                        tentative_globale + 1,
                    )
                    if fallback_report is not None:
                        fallback_report["budget_stop"] = (
                            f"budget de temps épuisé avant la tentative {tentative_globale + 1}"
                        )
                    break   # exit_code reste celui du dernier échec réel
                if restant < delai_tentative:
                    delai_tentative = max(1, int(restant))
                    logger.warning(
                        "[IA][BUDGET] tentative %d plafonnée à %ds (temps restant avant échéance)",
                        tentative_globale + 1, delai_tentative,
                    )
            tentative_globale += 1   # compté APRÈS le contrôle : une tentative bloquée par le budget n'existe pas
            essais_modele += 1
            # --- lot 70 (écart 3) : ne JAMAIS démarrer une nouvelle tentative
            # sur un dépôt à moitié modifié par la précédente — remise à l'état
            # d'entrée quand elle est possible (dépôt propre à l'entrée), note
            # au prompt dans tous les cas (les fichiers ignorés ne sont pas
            # restaurés ; dépôt non versionné → pas de restauration du tout).
            prompt_tentative = prompt
            if tentative_globale > 1:
                restaure = False
                if position_initiale is not None and propre_a_l_entree:
                    restaure = restaure_etat_initial(repo_dir, position_initiale)
                if restaure:
                    logger.info(
                        "[IA] tentative %d : dépôt remis à l'état d'entrée (%s)",
                        tentative_globale, head_initial[:10],
                    )
                else:
                    logger.info(
                        "[IA] tentative %d : restauration de l'état d'entrée non applicable — "
                        "le prompt signale les modifications partielles possibles",
                        tentative_globale,
                    )
                prompt_tentative = prompt + _NOTE_ETAT_DEPOT
            marker = None
            if tentative_globale > 1:
                if essais_modele == 1:
                    # Bascule vers un modèle de secours : marqueur SANS mot-clé
                    # d'erreur (ni nom de modèle) — la classification du segment
                    # suivant ne doit jamais lire le texte du marqueur.
                    marker = "\n\n=== [FALLBACK] essai suivant sur le modèle de secours ===\n\n"
                else:
                    budget_affiche = (fallback.budget_pour(derniere_categorie)
                                      if fallback is not None and derniere_categorie else max_tries)
                    marker = f"\n\n=== [RETRY] Tentative {essais_modele}/{budget_affiche} après échec transitoire ===\n\n"
            if host_slots.current() is not None and deadline_monotonic is not None:
                remaining = deadline_monotonic - time.monotonic()
                if not math.isfinite(remaining) or remaining <= 0:
                    raise SlotError('échéance de tâche atteinte avant tentative IA')
                delai_tentative = min(delai_tentative, remaining)
            reservation = origin_runtime.reserve_attempt(tentative_globale, delai_tentative)
            exit_code, duration = _tentative(
                modele_courant, append=tentative_globale > 1, marker=marker,
                delai=delai_tentative)
            origin_runtime.settle_attempt(reservation, duration)
            if on_attempt is not None:
                try:
                    on_attempt(tentative_globale, borne_globale, exit_code, duration,
                               modele_courant)
                except Exception:  # noqa: BLE001 — la traçabilité ne doit jamais casser l'appel
                    logger.exception("[IA] callback on_attempt en échec (tentative %d)", tentative_globale)
            if exit_code == 0:
                logger.info(
                    "[IA] Tâche terminée avec succès (tentative %d/%d) en %.1fs",
                    tentative_globale, borne_globale, duration,
                )
                if fallback is not None and fallback_report is not None:
                    fallback_report["per_attempt"].append(
                        {"model": modele_courant, "exit_code": 0,
                         "duration_sec": round(duration, 3), "category": None})
                break

            output_tail = read_tail(log_file, 2048, marker=False)[-500:].strip()
            logger.error(
                "[IA] Tâche en échec (tentative %d/%d, exit_code=%s) après %.1fs — extrait : %s",
                tentative_globale, borne_globale, exit_code, duration, output_tail,
            )
            if exit_code in (122, 126, 127):
                break  # lancement impossible/capture : le problème n'est pas le modèle — ni retry ni fallback
            if fallback is None:
                # --- sémantique historique (fallback désactivé) : inchangée ---
                if _fail_fast_enabled() and exit_code not in (124, EXIT_UPSTREAM_AUTH):
                    kind = classify_failure(_segment_depuis_marqueur(log_file, 2048))
                    if kind:
                        logger.error(
                            "[IA] Échec non transitoire (%s) : pas de nouvel essai (tentative %d/%d)",
                            "limite de débit" if kind == "rate_limit" else "erreur permanente",
                            tentative_globale, borne_globale,
                        )
                        break
                if essais_modele < max_tries:
                    logger.info("[IA] Nouvel essai dans %.0fs (erreur possiblement transitoire)...", retry_wait)
                    time.sleep(retry_wait)
                    continue
                break
            # --- lot 69 : décision de fallback (classification + plan pur) ---
            from .model_fallback import (  # import tardif : cycle évité
                classify_model_failure,
                plan_next,
            )
            categorie = classify_model_failure(exit_code, _segment_depuis_marqueur(log_file, 2048))
            derniere_categorie = categorie
            if fallback_report is not None:
                fallback_report["attempts"] = tentative_globale
                fallback_report["model"] = modele_courant
                fallback_report["per_attempt"].append(
                    {"model": modele_courant, "exit_code": exit_code,
                     "duration_sec": round(duration, 3), "category": categorie})
                fallback_report["error"] = {
                    "category": categorie, "exit_code": exit_code,
                    "extrait": redact_text(output_tail[:200]),
                }
            action, attente, raison = plan_next(categorie, essais_modele, fallback)
            if action == "stop":
                logger.error("[IA][FALLBACK] arrêt : %s (modèle %s, tentative %d/%d)",
                             raison, modele_courant, tentative_globale, borne_globale)
                break
            if action == "next_model":
                if index_modele + 1 >= len(chaine):
                    logger.error(
                        "[IA][FALLBACK] chaîne de secours épuisée : %s (dernier modèle %s, tentative %d/%d)",
                        raison, modele_courant, tentative_globale, borne_globale)
                    break
                logger.warning(
                    "[IA][FALLBACK] %s — passage du modèle %s au modèle %s (tentative %d/%d)",
                    raison, modele_courant, chaine[index_modele + 1], tentative_globale, borne_globale)
                if commandes_affichees():
                    logger.info("[IA] Commande exécutée : %s (cwd=%s)",
                                _commande_affichable(_build_cmd(prompt, chaine[index_modele + 1], command)), repo_dir)
                basculer = True
                break  # le for passe au modèle suivant
            logger.warning(
                "[IA][FALLBACK] %s — nouvel essai dans %.0fs (essai %d/%d sur %s)",
                raison, attente, essais_modele, fallback.budget_pour(categorie), modele_courant)
            time.sleep(attente)
        if exit_code == 0 or not basculer:
            break  # succès, arrêt ou erreur de lancement : aucun modèle suivant

    # Un verdict ECC/rapport de commande ne doit pas être validé sur une fenêtre partielle.
    if command and log_file.stat().st_size > return_maximum and exit_code == 0:
        exit_code = 122
        logger.error("[IA] rapport de commande au-delà de la fenêtre retournée : succès refusé")
    if fallback is not None and fallback_report is not None:
        # Résultat structuré (lot 69) : la clé « success » reflète le verdict FINAL
        # (y compris le refus 122 ci-dessus) ; output reste la fin pure du log.
        fallback_report["success"] = exit_code == 0
        fallback_report["attempts"] = tentative_globale
        fallback_report["model"] = modele_courant
    output = read_tail(log_file, return_maximum)
    return exit_code, output

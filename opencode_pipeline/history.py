"""
Historique des runs — stockage JSONL append-only.

Un enregistrement par run (`.pipeline-history.jsonl`, une ligne JSON par run),
peu importe l'issue (succès, échec, verrou déjà pris, aucune tâche...).
Permet de répondre à des questions comme "quel est le taux de succès sur les
7 derniers jours" ou "combien de temps dure une tâche en moyenne" avec de
vraies données plutôt qu'une estimation sur un seul run.

Écriture toujours best-effort : un souci d'écriture de l'historique ne doit
jamais faire échouer un run (même logique que le heartbeat).
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
import time
from collections import deque
from collections.abc import Iterator

from .config import Config

logger = logging.getLogger(__name__)


def _bounded_lines(config: Config) -> Iterator[bytes]:
    """Lecture bornée par ligne ; une ligne surdimensionnée est drainée sans l'allouer."""
    fd = os.open(config.history_file, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        while True:
            line = f.readline(config.history_record_max_bytes + 1)
            if not line:
                break
            if len(line) > config.history_record_max_bytes:
                while line and not line.endswith(b"\n"):
                    line = f.readline(config.history_record_max_bytes + 1)
                logger.warning("Ligne historique surdimensionnée ignorée")
                continue
            yield line


def append_record(config: Config, record: dict) -> None:
    """Sérialise append/compactage : les runs refusés par le verrou principal
    peuvent eux aussi écrire une entrée. Le lock reste local, non distribué.
    Attente limitée à deux secondes, puis abandon best-effort avec erreur.
    """
    lock_fd = None
    try:
        config.history_file.parent.mkdir(parents=True, exist_ok=True)
        lock_path = config.history_file.with_name(config.history_file.name + ".lock")
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    logger.error("Historique occupé : enregistrement abandonné")
                    return
                time.sleep(0.01)
        encoded = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        if len(encoded) > config.history_record_max_bytes:
            logger.error("Enregistrement historique trop volumineux : non écrit (%d octets)", len(encoded))
            return
        fd = os.open(config.history_file, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a+b") as f:
            # Ne pas concaténer une nouvelle ligne JSON à une fin ancienne incomplète.
            f.seek(0, os.SEEK_END)
            if f.tell():
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            f.write(encoded)
            f.flush()
        _prune_if_needed(config)
    except OSError as exc:
        logger.error("Impossible d'écrire l'historique (%s) : %s", config.history_file, exc)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def _prune_if_needed(config: Config) -> None:
    kept: deque[bytes] = deque()
    size = 0
    count = 0
    try:
        for line in _bounded_lines(config):
            kept.append(line)
            size += len(line)
            count += 1
            while kept and (size > config.history_max_bytes or (
                    config.history_max_records > 0 and len(kept) > config.history_max_records)):
                size -= len(kept.popleft())
        if count == len(kept) and config.history_file.stat().st_size == size:
            return
        # temp dans le même dossier, fsync et replace : un lecteur obtient l'ancien
        # ou le nouveau fichier complet, pas un fichier tronqué à moitié.
        fd, temp_name = tempfile.mkstemp(prefix=".history-", dir=config.history_file.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                for line in kept:
                    f.write(line)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_name, config.history_file)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
    except OSError as exc:
        logger.error("Impossible de compacter l'historique : %s", exc)


def read_records(config: Config, limit: int | None = None) -> list[dict]:
    if not config.history_file.exists():
        return []
    records: deque[dict] = deque(maxlen=limit if limit is not None and limit > 0 else None)
    try:
        for raw in _bounded_lines(config):
            try:
                record = json.loads(raw)
                if isinstance(record, dict):
                    records.append(record)
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("Ligne historique corrompue ignorée")
    except OSError as exc:
        logger.warning("Lecture historique impossible : %s", exc)
    return list(records)


# Lot 75 : outcomes qui prouvent que RIEN n'a tourné pour l'issue — le run a été
# refusé avant toute action. Un enregistrement « locked » (verrou déjà pris,
# _blank_outcome("locked") côté pipeline) n'est pas une tentative de travail : il
# ne doit pas consommer le budget de reprises.
_NON_ATTEMPT_OUTCOMES = frozenset({"locked"})


def count_runs_for_issue(config: Config, issue_iid: int) -> int:
    """Nombre de runs antérieurs ayant traité cette issue (lot 43, budget de
    reprises). Même lien que find_branch_for_issue : `target_issue` pour les
    runs ciblés, `issues` pour les lots. Les archives « interrupted » du lot 41
    comptent comme des tentatives : un crash est une tentative, pas un silence.
    Le run COURANT n'est jamais compté : son enregistrement n'est écrit qu'à la
    fin (best-effort, dans un finally).

    Lot 75 : le comptage compte des TENTATIVES et non des enregistrements —
    - un run refusé par le verrou (outcome « locked ») ne compte PAS : rien
      n'a été exécuté, il ne doit pas consommer le budget de reprise ;
    - une tentative interrompue laissait DEUX enregistrements pour UN seul
      travail (le sien propre, écrit dans le finally du run tué, ET l'archive
      « interrupted » de récupération écrite par le run suivant) : ils portent
      le même `run_id` — dédupliqués, la tentative compte une seule fois."""
    vus: set[str] = set()
    count = 0
    for record in read_records(config):
        if record.get("outcome") in _NON_ATTEMPT_OUTCOMES:
            continue   # lot 75 : verrou refusé = rien n'a tourné, pas une tentative
        if record.get("target_issue") is not None:
            rows = [record["target_issue"]]
        else:
            rows = record.get("issues") or []
        if issue_iid not in rows:
            continue
        run_id = record.get("run_id")
        if isinstance(run_id, str) and run_id:
            if run_id in vus:
                continue   # lot 75 : archive de récupération du MÊME run (même run_id)
            vus.add(run_id)
        count += 1
    return count


def find_branch_for_issue(config: Config, issue_iid: int) -> str | None:
    """Retrouve la branche de travail du run le plus récent d'une issue (lot 32,
    mode reprise `--issue N --resume`).

    Une issue est reliée à un enregistrement d'historique par :
    - `target_issue` : runs ciblés (`--issue N`, tous les lots) ;
    - `issues` : liste des IIDs du lot, enregistrée par les runs du lot 32+.

    Le premier enregistrement (du plus récent au plus ancien) qui matche ET qui
    porte une branche gagne. Retourne None si l'historique ne connaît pas
    l'issue (purge, run antérieur au lot 32, ou aucun run) : l'appelant utilise
    alors un nom de branche de reprise déterministe.
    """
    for record in reversed(read_records(config)):
        if record.get("target_issue") is not None:
            rows = [record["target_issue"]]
        else:
            rows = record.get("issues") or []
        if issue_iid not in rows:
            continue
        branch = record.get("branch_name")
        if branch:
            return str(branch)
    return None


def compute_stats(records: list[dict]) -> dict:
    """Statistiques agrégées sur une liste d'enregistrements (déjà filtrée par
    l'appelant si besoin, ex: sur une fenêtre de temps)."""
    if not records:
        return {
            "total_runs": 0,
            "completed_runs": 0,
            "success_rate": None,
            "avg_duration_sec": None,
            "total_tasks_ok": 0,
            "total_tasks_ko": 0,
            "total_mr_created": 0,
            **_memory_stats([]),
            **_shield_stats([]),
        }

    completed = [r for r in records if r.get("outcome") == "completed"]
    full_success = [
        r for r in completed
        if r.get("tasks_ko", 0) == 0
        and all(rr.get("status") in ("mr_created", "no_changes") for rr in r.get("repo_results", []))
    ]
    durations = [r["duration_sec"] for r in records if r.get("duration_sec") is not None]
    total_mr = sum(
        1 for r in records for rr in r.get("repo_results", []) if rr.get("status") == "mr_created"
    )

    return {
        "total_runs": len(records),
        "completed_runs": len(completed),
        "success_rate": (len(full_success) / len(completed) * 100) if completed else None,
        "avg_duration_sec": (sum(durations) / len(durations)) if durations else None,
        "total_tasks_ok": sum(r.get("tasks_ok", 0) for r in records),
        "total_tasks_ko": sum(r.get("tasks_ko", 0) for r in records),
        "total_mr_created": total_mr,
        **_memory_stats(records),
        **_shield_stats(records),
    }



def _memory_stats(records: list[dict]) -> dict:
    """Pic mémoire (max et moyenne, runs qui l'ont enregistré) et nombre de repos dont les tests
    ont été tués faute de mémoire."""
    peaks = [
        r["memory_peak_bytes"] for r in records
        if isinstance(r.get("memory_peak_bytes"), int) and r["memory_peak_bytes"] > 0
    ]
    oom = sum(1 for r in records for rr in r.get("repo_results", []) if rr.get("status") == "tests_oom")
    return {
        "max_memory_peak_bytes": max(peaks) if peaks else None,
        "avg_memory_peak_bytes": int(sum(peaks) / len(peaks)) if peaks else None,
        "total_tests_oom": oom,
    }



def _shield_stats(records: list[dict]) -> dict:
    """Totaux AgentShield sur les runs qui l'ont enregistré."""
    shields = [r["agentshield"] for r in records if isinstance(r.get("agentshield"), dict)]

    def total(key: str) -> int:
        return sum(int(s.get(key) or 0) for s in shields)

    return {
        "shield_runs": len(shields),
        "total_shield_critical": total("critical"),
        "total_shield_high": total("high"),
        "total_shield_blocked": total("blocked"),
    }

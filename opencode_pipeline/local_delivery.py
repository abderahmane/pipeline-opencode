"""Livraison locale (L41-0, lot interne 49) : adaptateur qui se substitue au
client GitLab quand une tâche fichier est exécutée avec `main.py --task-file`.

Contrat du sous-lot : AUCUN push, AUCUNE MR, AUCUN appel au client GitLab. Le
moteur du pipeline est réutilisé sans duplication : chaque retour qui partirait
en note d'issue GitLab (bilan des tests, AgentShield, revues ECC, E2E,
avertissements) est ENREGISTRÉ par cet adaptateur, dans l'ordre d'appel, puis
écrit horodaté et masqué (redact_text) dans `results/<id>/report.md`. Les
captures E2E vont dans `results/<id>/attachments/` et le patch de livraison
dans `results/<id>/<branche>.patch`.

Discipline de sécurité du dépôt : fichiers écrits en 0600, dossiers créés en
0700, jamais de lien symbolique suivi (O_NOFOLLOW sur les écritures, lstat sur
les dossiers), secrets masqués par redact_text dans tout rapport.

Méthodes qui n'ont PAS de sens en livraison locale (lecture du fil GitLab :
collecte de tâches, diagnostic --issue, orphelins) lèvent explicitement : les
portes du moteur les empêchent d'être appelées ; si l'une l'est quand même,
c'est un bug et il doit être bruyant.
"""
from __future__ import annotations

import logging
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path

from .config import Config
from .git_ops import redact_text

logger = logging.getLogger(__name__)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_SAFE_FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")
_MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024   # même plafond que l'upload GitLab


class LocalDelivery:
    """Adaptateur canard du client GitLab pour la livraison locale.

    `local_delivery = True` est le marqueur lu par le moteur (pipeline) pour
    désactiver le push et la création de MR ; `dry_run = False` parce que la
    livraison locale persiste de VRAIS artefacts (contrairement à DRY_RUN,
    qui n'en persiste aucun utile — deux options distinctes par la spec)."""

    local_delivery = True
    dry_run = False

    def __init__(self, config: Config, task_id: str, publish: bool = False) -> None:
        self.config = config
        self.task_id = task_id
        # publish=True (`--task-file ... --publish`) : l'adaptateur ne sert plus que de « tracker » local (notes,
        # statuts, captures -> report.md) ; le code est poussé et la MR/PR ouverte par la forge du repo
        # (ForgeRouter construit par le pipeline). Les méthodes de code ci-dessous ne sont alors jamais appelées.
        self.publish = publish
        self.results_dir = config.data_dir / "results" / task_id
        self.entries: list[str] = []        # sections du rapport, ordre d'appel
        self.deliveries: list[dict] = []    # {repo_name, branch, patch}
        self._patch_names: set[str] = set()

    # ------------------------------------------------------------------
    # Écritures privées (0600 / 0700 / O_NOFOLLOW) — même discipline que
    # hardening.write_state_file, étendue aux dossiers et aux octets.
    # ------------------------------------------------------------------
    def _ensure_private_dir(self, path: Path) -> None:
        """Crée `path` (et ce qui manque jusqu'à DATA_DIR) en 0700. Un composant
        existant qui serait un lien symbolique est REFUSÉ (jamais suivi)."""
        root = self.config.data_dir.resolve()
        missing: list[Path] = []
        cur = path
        while not cur.exists():
            missing.append(cur)
            cur = cur.parent
            if cur == cur.parent:
                break
        for component in reversed(missing):
            os.mkdir(component, 0o700)
        # Vérification des composants existants sous DATA_DIR (anti-symlink)
        cur = path
        while cur != root and root in cur.parents:
            info = os.lstat(cur)
            if stat.S_ISLNK(info.st_mode):
                raise RuntimeError(f"lien symbolique inattendu dans le chemin des résultats : {cur}")
            os.chmod(cur, 0o700)
            cur = cur.parent

    def _write_private(self, path: Path, data: str | bytes) -> Path:
        self._ensure_private_dir(path.parent)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        cloexec = getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | nofollow | cloexec, 0o600)
        try:
            os.fchmod(fd, 0o600)
            payload = data.encode("utf-8") if isinstance(data, str) else data
            os.write(fd, payload)
        finally:
            os.close(fd)
        return path

    def _timestamp(self) -> str:
        return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")

    def _record(self, heading: str, body: str) -> None:
        self.entries.append(f"### {self._timestamp()} — {heading}\n\n{redact_text(body)}\n")

    # ------------------------------------------------------------------
    # Interface miroir du client GitLab (moteur inchangé)
    # ------------------------------------------------------------------
    def post_note(self, project: str, iid: int, body: str) -> None:
        self._record(f"note (tâche `{iid}`)", body)

    def post_merge_request_note(self, project: str, mr_iid: int, body: str) -> None:
        self._record(f"note de MR (`{mr_iid}`)", body)

    def set_status(self, project: str, iid: int, add_label: str, remove_labels: list[str]) -> None:
        self._record(
            "transition de statut",
            f"Statut de `{iid}` → +`{add_label}` -`{','.join(remove_labels)}` "
            "(enregistré localement, aucun label GitLab modifié)",
        )

    def set_status_confirmed(self, project: str, iid: int, add_label: str,
                             remove_labels: list[str], expected_text_fingerprint: str | None = None) -> None:
        # expected_text_fingerprint (lot 73) : sans objet en livraison locale — le texte
        # vient du fichier validé par main.py (droits du dossier), pas d'une issue GitLab.
        self._record(
            "transition de statut (confirmée)",
            f"Statut de `{iid}` → +`{add_label}` -`{','.join(remove_labels)}` "
            "(enregistré localement, aucun label GitLab modifié)",
        )

    def upload_png(self, project: str, filename: str, data: bytes) -> str:
        """Capture E2E → `results/<id>/attachments/<fichier>` (0600). Retourne
        le chemin RELATIF (référence locale, équivalent de l'URL GitLab)."""
        if (not isinstance(data, bytes) or not 0 < len(data) <= _MAX_ATTACHMENT_BYTES
                or not data.startswith(_PNG_MAGIC)
                or not _SAFE_FILENAME_RE.fullmatch(filename)):
            raise ValueError("capture PNG invalide")
        rel = f"attachments/{filename}"
        self._write_private(self.results_dir / "attachments" / filename, data)
        self._record("pièce jointe E2E", f"`{rel}` ({len(data)} octets)")
        return rel

    # Lectures du fil GitLab : n'ont AUCUN sens en livraison locale.
    def list_todo_issues(self, project: str) -> list[dict]:
        raise RuntimeError("list_todo_issues appelé en livraison locale (bug : porte du moteur manquante)")

    def get_issue(self, project: str, iid: int) -> dict | None:
        raise RuntimeError("get_issue appelé en livraison locale (bug : porte du moteur manquante)")

    def list_issues_by_label(self, project: str, label: str, updated_before: str | None = None) -> list[dict]:
        raise RuntimeError("list_issues_by_label appelé en livraison locale (bug : porte du moteur manquante)")

    def branch_head(self, project: str, branch: str) -> tuple[str, str | None]:
        raise RuntimeError("branch_head appelé en livraison locale (bug : aucun push à réconcilier)")

    # Jamais appelés dans le chemin local ; inertes pour complétude de l'interface.
    def list_label_events(self, project: str, iid: int) -> list[dict]:
        return []

    def list_system_notes(self, project: str, iid: int) -> list[dict]:
        return []

    def current_username(self) -> str:
        return "local-file"

    def create_merge_request(self, project: str, source_branch: str, target_branch: str,
                             title: str, description: str, draft: bool) -> dict:
        raise RuntimeError("create_merge_request appelé en livraison locale (bug : porte du moteur manquante)")

    # ------------------------------------------------------------------
    # Livraison et rapport
    # ------------------------------------------------------------------
    def record_patch(self, repo_name: str, branch_name: str, patch: bytes) -> str:
        """Écrit le patch de livraison. `<branche>.patch` pour un repo seul ;
        si le nom est déjà pris (plusieurs repos sur la même branche), le nom
        du repo est inséré : `<branche>.<repo>.patch`."""
        name = f"{branch_name}.patch"
        if name in self._patch_names:
            name = f"{branch_name}.{repo_name}.patch"
        self._patch_names.add(name)
        self._write_private(self.results_dir / name, patch)
        delivery = {"repo_name": repo_name, "branch": branch_name, "patch": name}
        self.deliveries.append(delivery)
        self._record(
            "livraison locale",
            f"Repo `{repo_name}` : branche `{branch_name}` conservée en local, "
            f"patch `{name}` ({len(patch)} octets). Aucun push, aucune MR.",
        )
        return name

    def finalize(self) -> dict:
        """Écrit `report.md` (une seule fois par run) et retourne les chemins."""
        self._ensure_private_dir(self.results_dir)
        lines = [
            "# Rapport de livraison locale",
            "",
            f"- Tâche : `{self.task_id}`",
            f"- Date : {self._timestamp()}",
            "- Source : fichier de tâche (`--task-file`, auteur `local-file`)",
            ("- Livraison : publication — branche poussée et MR/PR ouverte sur la forge du repo "
             "(retours d'issue enregistrés ici, aucun tracker contacté)" if self.publish else
             "- Livraison : locale — branche(s) conservée(s) sans push, sans MR, "
             "aucun appel au client GitLab"),
            "",
            f"{len(self.deliveries)} livraison(s) : "
            + (", ".join(f"`{d['repo_name']}` → {d['patch']}" for d in self.deliveries) or "aucune")
            + "",
            "",
            "---",
            "",
        ]
        lines.extend(self.entries if self.entries else ["(aucun retour enregistré)\n"])
        report = self._write_private(self.results_dir / "report.md", "\n".join(lines))
        logger.info("[LOCAL] Rapport écrit : %s", report)
        return {"report": str(report), "results_dir": str(self.results_dir)}

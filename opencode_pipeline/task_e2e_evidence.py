"""Preuves E2E : PNG bornés, sans métadonnées ; publication par le pipeline seul."""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from opencode_pipeline.operational_limits import setting

from .config import Config
from .git_ops import CmdResult
from .gitlab_client import GitLabClient
from .local_delivery import LocalDelivery

logger = logging.getLogger(__name__)
MAX_IMAGES = setting('task_e2e_evidence.max_images', 3)
MAX_BYTES = setting('task_e2e_evidence.max_bytes', 2 * 1024 * 1024)
MAX_REPORT = setting('task_e2e_evidence.max_report', 4 * 1024 * 1024)
MAX_ATTACHMENTS = setting('task_e2e_evidence.max_attachments', 100)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class Screenshot:
    data: bytes


class TaskE2EResult(CmdResult):
    """Compatible CmdResult ; preuves de l'exécution courante, jamais recherchées par glob."""

    def __init__(self, result: CmdResult, screenshots: dict[int, list[Screenshot]]) -> None:
        super().__init__(result.exit_code, result.stdout, result.stderr)
        self.screenshots = screenshots


def clean_png(data: bytes) -> bytes:
    """Valide enveloppe/CRC/dimensions PNG et retire les chunks non essentiels.

    Pas de masquage des pixels : utiliser uniquement des comptes/données de test.
    """
    if len(data) > MAX_BYTES or not data.startswith(PNG_SIGNATURE):
        raise ValueError("PNG absent, invalide ou trop volumineux")
    pos = len(PNG_SIGNATURE)
    kept = bytearray(PNG_SIGNATURE)
    header = False
    pixels = False
    ended = False
    while pos < len(data):
        if len(data) - pos < 12:
            raise ValueError("PNG tronqué")
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        end = pos + size + 12
        if end > len(data):
            raise ValueError("PNG tronqué")
        kind = data[pos + 4:pos + 8]
        content = data[pos + 8:pos + 8 + size]
        crc = struct.unpack(">I", data[pos + 8 + size:end])[0]
        if zlib.crc32(kind + content) & 0xFFFFFFFF != crc:
            raise ValueError("CRC PNG invalide")
        if not header:
            if kind != b"IHDR" or size != 13:
                raise ValueError("En-tête PNG invalide")
            width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", content)
            depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
            if (not 0 < width <= 4096 or not 0 < height <= 4096 or width * height > 4_000_000
                    or depth not in depths.get(color, ()) or compression or filtering or interlace not in (0, 1)):
                raise ValueError("Format ou dimensions PNG refusés")
            header = True
        elif kind == b"IHDR":
            raise ValueError("Double en-tête PNG")
        if kind == b"IDAT":
            pixels = True
        if kind == b"IEND":
            if size or not pixels or end != len(data):
                raise ValueError("Fin PNG invalide")
            ended = True
        if kind in (b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"):
            kept.extend(data[pos:end])
        elif not (kind[0] & 32):
            raise ValueError("Chunk critique PNG inconnu")
        pos = end
    if not ended:
        raise ValueError("PNG incomplet")
    return bytes(kept)


def read_screenshot(output_dir: Path, filename: str) -> Screenshot:
    """Lecture POSIX sans symlinks, fichiers spéciaux ni liens durs, bornée."""
    root = output_dir.absolute()
    path = Path(filename)
    if not path.is_absolute():
        # Playwright fournit normalement un chemin absolu ; relatif à output uniquement.
        path = root / path
    relative = path.relative_to(root)
    if not relative.parts or any(p in ("..", ".") for p in relative.parts) or path.suffix.lower() != ".png":
        raise ValueError("Capture hors de l'exécution ou extension invalide")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open("/", flags)
    try:
        for part in (*root.parts[1:], *relative.parts[:-1]):
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        image_fd = os.open(relative.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            info = os.fstat(image_fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= MAX_BYTES:
                raise ValueError("Capture non régulière, liée ou trop volumineuse")
            with os.fdopen(image_fd, "rb", closefd=False) as stream:
                data = stream.read(MAX_BYTES + 1)
            return Screenshot(clean_png(data))
        finally:
            os.close(image_fd)
    finally:
        os.close(fd)


def collect_screenshots(output: str, repo_dir: Path, selected: list[str],
                        output_dir: Path) -> dict[int, list[Screenshot]]:
    """Seulement screenshots des résultats failed/timedOut des specs sélectionnées."""
    if len(output) > MAX_REPORT:
        return {}
    try:
        report = json.loads(output)
        root_dir = report["config"]["rootDir"]
        if not isinstance(root_dir, str) or not isinstance(report["suites"], list):
            return {}
        expected = set(selected)
        candidates: dict[int, list[str]] = {}
        pending = list(report["suites"])
        visits = 0
        attachments = 0
        while pending:
            suite = pending.pop()
            visits += 1
            if visits > 10000 or not isinstance(suite, dict):
                return {}
            pending.extend(suite.get("suites", []))
            for spec in suite.get("specs", []):
                filename = Path(spec["file"])
                if not filename.is_absolute():
                    base = Path(root_dir)
                    filename = (base if base.is_absolute() else repo_dir / base) / filename
                relative = filename.resolve().relative_to(repo_dir.resolve()).as_posix()
                match = re.fullmatch(r"e2e/tasks/issue-([1-9][0-9]*)\.spec\.ts", relative)
                if relative not in expected or not match:
                    continue
                row = int(match[1])
                for test in spec.get("tests", []):
                    if test.get("expectedStatus") != "passed":
                        continue
                    for result in test.get("results", []):
                        if result.get("status") not in ("failed", "timedOut"):
                            continue
                        for attachment in result.get("attachments", []):
                            attachments += 1
                            if attachments > MAX_ATTACHMENTS:
                                return {}
                            if (attachment.get("name") == "screenshot"
                                    and attachment.get("contentType") == "image/png"
                                    and isinstance(attachment.get("path"), str)):
                                candidates.setdefault(row, []).append(attachment["path"])
        found: dict[int, list[Screenshot]] = {}
        for row, filenames in candidates.items():
            images: list[Screenshot] = []
            seen: set[bytes] = set()
            for screenshot_path in filenames[:MAX_ATTACHMENTS]:
                try:
                    image = read_screenshot(output_dir, screenshot_path)
                except (OSError, ValueError):
                    continue
                if image.data not in seen:
                    seen.add(image.data)
                    images.append(image)
                if len(images) >= MAX_IMAGES:
                    break
            if images:
                found[row] = images
        return found
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        # Rapport partiel / timeout : aucune preuve attribuable ; ne pas utiliser d'anciens fichiers.
        return {}


def publish_e2e_note(config: Config, gitlab: GitLabClient | LocalDelivery, row: int, note: str,
                     result: CmdResult) -> None:
    """Une note par issue/repo. Une panne d'upload ne change jamais le verdict.
    gitlab peut être l'adaptateur de livraison locale (lot interne 49) : les
    captures vont alors dans results/<id>/attachments/ et la note dans report.md."""
    if config.dry_run or gitlab.dry_run:
        logger.info("[DRY RUN] note E2E #%s, aucune capture téléversée", row)
        return
    if not result.ok and config.task_e2e_screenshots_enabled:
        images = result.screenshots.get(row, []) if isinstance(result, TaskE2EResult) else []
        if not images:
            note += "\n\nAucune capture attribuable disponible (navigateur/rapport/configuration à vérifier)."
        else:
            count = 0
            for i, image in enumerate(images[:MAX_IMAGES], start=1):
                try:
                    # Revalider même les octets conservés en mémoire ; aucun chemin envoyé à GitLab.
                    data = clean_png(image.data)
                    url = gitlab.upload_png(config.tasks_project, f"e2e-issue-{row}-{i}.png", data)
                    note += f"\n\n![Capture E2E issue {row} — {i}]({quote(url, safe='/')})"
                    count += 1
                except Exception:  # noqa: BLE001
                    # Ne jamais imprimer une réponse GitLab/token/URL d'upload en erreur.
                    logger.warning("Téléversement capture E2E impossible pour issue #%s", row)
            if count < len(images[:MAX_IMAGES]):
                note += "\n\n⚠️ Certaines captures n'ont pas pu être téléversées ; le test reste en échec."
    gitlab.post_note(config.tasks_project, row, note)

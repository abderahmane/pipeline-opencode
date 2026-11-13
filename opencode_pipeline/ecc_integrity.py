"""Inventaire SHA-256 du dossier ECC, avec limites de ressources defensives."""
from __future__ import annotations

import hashlib
from pathlib import Path

_ECC_INTEGRITY_MAX_FILES = 5000
_ECC_INTEGRITY_MAX_BYTES = 8 * 1024 * 1024
_ECC_INTEGRITY_BASELINE = ".pipeline-ecc-baseline.json"


def _ecc_tree_hashes(folder: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in sorted(folder.rglob("*")):
        if len(hashes) >= _ECC_INTEGRITY_MAX_FILES:
            break
        if path.is_symlink() or not path.is_file():
            continue
        try:
            relative = path.relative_to(folder).as_posix()
            if path.stat().st_size > _ECC_INTEGRITY_MAX_BYTES:
                hashes[relative] = "<volumineux>"
                continue
            hashes[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            hashes[relative] = "<illisible>"
    return hashes

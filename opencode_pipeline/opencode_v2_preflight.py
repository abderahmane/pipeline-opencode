"""Sonde locale OpenCode 2 : échec fermé si permissions ou politiques V2 non vérifiables.

Ne fait pas d'appel à un modèle et n'utilise pas d'identifiants utilisateur.
"""
from __future__ import annotations

import os
import subprocess
import sys

from .agent_permissions import verify_with_opencode


def main() -> int:
    if os.environ.get("OPENCODE_RUNTIME") != "v2":
        print("REFUS : image non configurée pour OpenCode v2", file=sys.stderr)
        return 1
    if os.environ.get("OPENCODE_CONFIG_DIR") != "/opt/opencode-v2-config":
        print("REFUS : configuration V2 non isolée de ECC V1", file=sys.stderr)
        return 1
    try:
        version = subprocess.run(["opencode", "--version"], capture_output=True,
                                 text=True, timeout=20, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"REFUS : version CLI non vérifiable : {exc}", file=sys.stderr)
        return 1
    if not version.stdout.strip().startswith("2."):
        print(f"REFUS : OpenCode v2 attendu, trouvé {version.stdout.strip()!r}", file=sys.stderr)
        return 1
    results = verify_with_opencode(timeout=45)
    for label, ok, detail in results:
        print(f"{'OK' if ok is True else 'REFUS'} : {label} — {detail}")
    if not results or any(ok is not True for _, ok, _ in results):
        return 1
    print("Pilote V2 validé pour la configuration/permissions SEULEMENT. ECC V1 non compatible : exécution du pipeline interdite.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

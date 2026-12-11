"""Keep the V2 pilot out of all normal pipeline entry points until ECC is ported."""
from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

PILOT_MARKER = Path('/opt/opencode-v2/PILOT_ONLY')
REFUSAL = 'OpenCode V2: pilote uniquement; exécution des tâches interdite avant migration ECC.'


def require_v1(environ: Mapping[str, str] | None = None) -> None:
    env = os.environ if environ is None else environ
    if PILOT_MARKER.exists() or env.get('OPENCODE_RUNTIME', 'v1') != 'v1':
        raise RuntimeError(REFUSAL)

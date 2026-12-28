"""Résout les variables de qualification avant l'évaluation des jobs GitHub.

``timeout-minutes`` est évalué avant toute étape d'un job : un premier job
exécute ce module et les suivants lisent ses sorties. Les valeurs par défaut
restent déclarées dans le workflow. Même politique que ``V2_LEGACY_CONFIG``.
"""
from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from opencode_pipeline import v2_legacy_names as legacy

# sortie -> (suffixe de variable, maximum imposé par GitHub)
JOB_MINUTES = 360      # durée maximale d'un job sur un runner hébergé
RETENTION_DAYS = 400   # rétention maximale d'un artefact
SETTINGS = {
    'offline_timeout_minutes': ('OFFLINE_REGRESSION_TIMEOUT_MINUTES', JOB_MINUTES),
    'native_timeout_minutes': ('NATIVE_ECC_TIMEOUT_MINUTES', JOB_MINUTES),
    'consolidated_timeout_minutes': ('CONSOLIDATED_EVIDENCE_TIMEOUT_MINUTES', JOB_MINUTES),
    'retention_days': ('ARTIFACT_RETENTION_DAYS', RETENTION_DAYS),
}


def resolve(env: Mapping[str, str]) -> dict[str, int]:
    legacy.policy(env)  # une politique invalide est refusée même sans ancien nom
    result = {}
    for output, (suffix, maximum) in SETTINGS.items():
        current = 'QUALIFICATION_V2_' + suffix
        former = 'QUALIFICATION_V3_' + suffix
        row = {name: env.get(name, '').strip() for name in (current, former)}
        row[legacy.POLICY_ENV] = env.get(legacy.POLICY_ENV, '')
        value = legacy.resolve_pair(current, former, row)
        if value and value == row[former] and not row[current]:
            # Annotation visible dans l'interface Actions (nom seul, jamais la valeur).
            print(f'::warning::{former} est ancien ; créez la variable {current}', flush=True)
        value = value or env.get('DEFAULT_' + suffix, '').strip()
        if not re.fullmatch(r'[0-9]{1,6}', value) or not 1 <= int(value) <= maximum:
            raise ValueError('invalid-qualification-setting:' + current)
        result[output] = int(value)
    return result


def main() -> int:
    try:
        values = resolve(os.environ)
    except ValueError as exc:
        # Motifs fixes et noms de variables seulement.
        print(f'::error::{exc}', file=sys.stderr)
        return 1
    with Path(os.environ['GITHUB_OUTPUT']).open('a', encoding='utf-8') as handle:
        handle.write(''.join(f'{name}={value}\n' for name, value in values.items()))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

"""Anciens noms de réglages : jamais ignorés en silence.

Les réglages publiés sous un ancien préfixe restent lus sous leur nouveau nom.
``V2_LEGACY_CONFIG=accept`` (défaut) les applique avec un avertissement,
``reject`` les refuse. Deux valeurs différentes pour le même réglage sont
toujours refusées. Aucune valeur n'est écrite dans les messages, et aucun
fichier de l'opérateur n'est modifié : la migration se défait en remettant
l'ancien nom avec une version antérieure.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Mapping, MutableMapping

POLICY_ENV = 'V2_LEGACY_CONFIG'
LEGACY_PREFIX = 'V3_'
ENV_NAMES = {
    'V2_CENTRAL_CONFIG_JSON': 'V3_V2_CENTRAL_CONFIG_JSON',
    'V2_GITHUB_READ_TOKEN': 'V3_GITHUB_READ_TOKEN',
    'V2_TELEGRAM_TOKEN': 'V3_TELEGRAM_TOKEN',
    'V2_TEST_TYPESCRIPT': 'V3_TEST_TYPESCRIPT',
}


def policy(env: Mapping[str, str]) -> str:
    value = (env.get(POLICY_ENV) or 'accept').strip()
    if value not in ('accept', 'reject'):
        raise ValueError('invalid-v2-legacy-config')
    return value


def _admit(env: Mapping[str, str], old: str, new: str) -> None:
    if policy(env) == 'reject':
        raise ValueError('legacy-setting-rejected')
    print(f'V2 | réglage ancien lu : {old} ; renommez-le en {new}', file=sys.stderr, flush=True)


def resolve(name: str, env: Mapping[str, str] | None = None) -> str:
    """Value of ``name``, falling back to its former name."""
    return resolve_pair(name, ENV_NAMES[name], os.environ if env is None else env)


def resolve_pair(name: str, legacy: str, env: Mapping[str, str]) -> str:
    """Same rule for any current/former couple (workflow variables too)."""
    value, former = env.get(name, ''), env.get(legacy, '')
    if value.strip() and former.strip() and value != former:
        raise ValueError('legacy-setting-conflict')
    if not former.strip() or value.strip():
        return value
    _admit(env, legacy, name)
    return former


def consume(name: str, env: MutableMapping[str, str] | None = None) -> str:
    """Like :func:`resolve`, then drop both names (secrets)."""
    env = os.environ if env is None else env
    try:
        return resolve(name, env)
    finally:
        env.pop(name, None)
        env.pop(ENV_NAMES[name], None)

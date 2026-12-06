"""First-pilot edit-only configuration. No execution or admission grant."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import ecc_v2, native_v2


def edit_config(env: Mapping[str, str]) -> dict[str, Any]:
    cfg = ecc_v2.profile_config(ecc_v2.EDIT_ONLY, env)
    provider = native_v2.PROVIDER
    cfg['providers'] = {provider: {
        'name': 'Pipeline budget gateway', 'env': ['PIPELINE_V2_GATEWAY_TOKEN'],
        'package': '@opencode/ai/providers/openai-compatible',
        'settings': {'baseURL': native_v2.BASE_URL, 'encoding': 'none'},
        'models': {'developer': {'name': 'developer'}},
    }}
    cfg['model'] = f'{provider}/developer'
    cfg['small_model'] = cfg['model']
    cfg['agents'][ecc_v2.EDIT_ONLY]['model'] = cfg['model']
    cfg['policies'] += [ecc_v2._rule('provider.use', 'deny'),
                        {'action': 'provider.use', 'resource': provider, 'effect': 'allow'}]
    return cfg

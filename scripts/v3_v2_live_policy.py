"""Optional V3 central-model preflight for the existing, separately authorized V2 pilot.

This is not a V3 inference transport, a free-quota proof, or production admission.
"""
from __future__ import annotations

from typing import Any


def verify_roles(model: str, options: dict[str, Any], active: str) -> None:
    chosen = [model, *(v for k,v in options.items() if k.endswith('_model') and v),
              *options.get('agent_models', {}).values()]
    if any(value != active for value in chosen):
        raise ValueError('v3-v2-model-policy-mismatch')


def preflight(raw: str, model: str, options: dict[str, Any]) -> dict[str, str] | None:
    if not raw:
        return None
    # Disabled policy must not load the optional V3 configuration graph.
    try:
        import scripts.v3_central_config as central
    except ModuleNotFoundError:
        raise ValueError('v3-central-runtime-dependency-unavailable') from None
    try:
        cfg = central.parse(raw.encode())
    except (ValueError, TypeError, UnicodeError):
        raise ValueError('v3-v2-central-config-invalid') from None
    if not cfg.enabled or cfg.active_model is None:
        raise ValueError('v3-v2-central-config-disabled')
    # The only integrated capability today is central role-model admission.
    # Never imply that other enabled V3 modules run on this workflow.
    if any(cfg.module(name).enabled for name in central.NAMES):
        raise ValueError('v3-v2-central-modules-not-integrated')
    verify_roles(model, options, cfg.active_model)
    return {'config_sha256':cfg.digest, 'active_model':cfg.active_model, 'scope':'configured-role-preflight'}

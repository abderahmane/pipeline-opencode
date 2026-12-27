"""Offline import/admission smoke test using only the installed runtime lock."""
from __future__ import annotations

import json


def main() -> int:
    from opencode_pipeline import v2_real_flow  # noqa: F401
    from scripts.v2_actions import review_options
    from scripts.v2_ext_central_model_policy import preflight

    model = 'opencode/big-pickle'  # synthetic fixture; no provider is contacted
    options = review_options({}, model)
    if preflight('', model, options) is not None:
        raise RuntimeError('runtime-smoke-disabled-policy')
    raw = json.dumps({'enabled': True, 'models': [model], 'active_model': model})
    result = preflight(raw, model, options)
    if result is None or result['active_model'] != model:
        raise RuntimeError('runtime-smoke-enabled-policy')
    try:
        preflight(raw, model, {'review_model': 'fixture/other'})
    except ValueError as exc:
        if str(exc) != 'v2-model-policy-mismatch':
            raise
    else:
        raise RuntimeError('runtime-smoke-model-mismatch-not-blocked')
    print('V2 RUNTIME SMOKE: PASS (offline, no provider or publication)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

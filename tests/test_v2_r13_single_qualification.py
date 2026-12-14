"""One explicit FreeLLMAPI qualification, without weakening the pilot gate."""
import os
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / '.github/workflows'
MAINTENANCE = (ROOT / 'quality-v2-maintenance.yml').read_text()
FINAL = (ROOT / 'qualification-v2-final.yml').read_text()


def test_one_dispatch_has_full_offline_prerequisite():
    offline, reserve = MAINTENANCE.split('  final-offline:', 1)[1].split('  gateway-live-reserve:', 1)
    assert "github.ref_name == 'opencode-v2-freellmapi'" in offline
    assert 'uses: ./.github/workflows/qualification-v2-final.yml' in offline
    assert 'contents: read' in offline and 'secrets:' not in offline
    assert 'workflow_call:' in FINAL.split('jobs:', 1)[0]
    assert 'local-regression:' in FINAL and 'docker-ecc:' in FINAL
    assert 'matrix:\n        profile: [python-unittest, node]' in FINAL
    assert 'final-offline]' in reserve.split('  gateway-live-e2e:', 1)[0]
    assert 'needs: gateway-live-reserve' in reserve
    assert 'scripts.v2_final_qualification' in reserve.split('  gateway-live-e2e:', 1)[1]


def test_no_implicit_live_or_duplicate_push_on_freellmapi():
    for workflow in (MAINTENANCE, FINAL):
        push = workflow.split('  push:', 1)[1].split('    branches:', 1)[1].splitlines()[0]
        assert 'opencode-v2-freellmapi' not in push
    reserve = MAINTENANCE.split('  gateway-live-reserve:', 1)[1].split('  gateway-live-e2e:', 1)[0]
    assert "inputs.live_gateway == 'freellmapi'" in reserve
    assert "inputs.live_gateway == 'none'" not in reserve
    assert 'secrets.' not in reserve


@pytest.mark.parametrize(('confirm', 'day', 'expected'), [
    ('true', 'manual', 0), ('false', 'manual', 1), ('true', '', 1), ('', 'manual', 1),
])
def test_explicit_authorization_guard(confirm, day, expected):
    block = MAINTENANCE.split('      - name: Require explicit free-only authorization and quota configuration\n', 1)[1]
    script = textwrap.dedent(block.split('        run: |\n', 1)[1].split('\n      - ', 1)[0])
    env = dict(os.environ, CONFIRM_FREE_ONLY=confirm, E2E_DAY=day)
    result = subprocess.run(['bash', '-e', '-c', script], env=env, capture_output=True, check=False)
    assert result.returncode == expected

"""Exact, platform-scoped candidate pin and consistent discovery."""
from __future__ import annotations

import json
import sys

import pytest

from scripts import v2_ecc_local as local
from scripts import v2_ecc_setup as setup


@pytest.mark.parametrize(('platform', 'expected'), [
    ('darwin', 'sha256:3ca79a5f5ef0f1f1226bb24ebcb6a7b4b0d33dfb28ce123394ec57001a02bea3'),
    ('linux', 'sha256:c9a5a17d4ef5b02ae381e41d94cff628f8dbcebaea13844643937b28d64e177c'),
])
def test_platform_pin(monkeypatch, platform, expected):
    monkeypatch.setattr(sys, 'platform', platform)
    assert local.candidate_image() == expected


def test_unsupported_platform(monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'win32')
    with pytest.raises(ValueError, match='ecc-candidate-platform-unsupported'):
        local.candidate_image()


def test_linux_setup_requires_new_exact_image(monkeypatch, tmp_path):
    seen = []

    class Docker:
        def image(self, image):
            seen.append(image)
            if image == local.LINUX_IMAGE:
                raise ValueError('not present')

    row = json.loads((setup.ROOT / 'docs/v2/r113-profile.example.json').read_text())
    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.setattr(setup, 'Docker', Docker)
    monkeypatch.setattr(setup, 'scanner_candidates', lambda *_: [])
    _, report = setup.discover(row, home=tmp_path)
    assert local.LINUX_IMAGE in seen
    assert local.IMAGE not in seen
    assert {'code': 'exact-image-missing-or-invalid', 'role': 'ecc',
            'image_id': local.LINUX_IMAGE} in report['blockers']
    assert report['production_ready'] is False
    assert report['provider_called'] is False

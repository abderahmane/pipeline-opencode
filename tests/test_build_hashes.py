"""Contrats statiques + hashes réellement publiés ; aucune image construite."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def entries(name):
    text = (ROOT / name).read_text()
    logical = re.sub(r"\\\n[ \t]*", " ", text)
    return [line for line in logical.splitlines() if line.strip() and not line.lstrip().startswith("#")]


@pytest.mark.parametrize("filename", ["requirements.lock", "requirements-dev.lock", "requirements-audit.lock"])
def test_transitive_lock_only_exact_versions_and_hashes(filename):
    rows = entries(filename)
    assert len(rows) >= 6
    for row in rows:
        assert re.match(r"[\w.-]+==[\w.+-]+", row)
        assert "--hash=sha256:" in row
        assert all(len(v) == 64 for v in re.findall(r"--hash=sha256:(\w+)", row))
        assert "://" not in row and "-e " not in row


@pytest.mark.parametrize("stem", ["requirements", "requirements-dev", "requirements-audit"])
def test_direct_inputs_match_the_installed_lock(stem):
    lock = (ROOT / (stem + ".lock")).read_text()
    for line in entries(stem + ".txt"):
        if line.startswith("-r "):
            continue
        assert re.search(r"^" + re.escape(line) + r"(?: |\\|$)", lock, re.M), line


def test_runtime_directs_in_dev_and_corrected_versions():
    runtime = (ROOT / "requirements.lock").read_text()
    dev = (ROOT / "requirements-dev.lock").read_text()
    assert "requests==2.33.0" in runtime and "python-dotenv==1.2.2" in runtime
    assert "pytest==9.0.3" in dev
    for row in entries("requirements.lock"):
        package = row.split(" ", 1)[0]
        assert package in dev


@pytest.mark.parametrize("filename", ["Dockerfile", "docker/egress-proxy/Dockerfile"])
def test_external_from_digest_pinned(filename):
    text = (ROOT / filename).read_text()
    lines = [line for line in text.splitlines() if line.startswith("FROM ")]
    assert lines
    for line in lines:
        assert re.search(r"@sha256:[a-f0-9]{64}$", line)


def test_image_map_corresponds_real_consumers():
    images = json.loads((ROOT / "docker/base-images.json").read_text())
    assert len(images) == 7
    for item in images.values():
        assert item["reference"].endswith("@" + item["digest"])
        assert len(item["digest"]) == 71
    assert images["node"]["digest"] in (ROOT / "Dockerfile").read_text()
    assert images["alpine"]["digest"] in (ROOT / "docker/egress-proxy/Dockerfile").read_text()


def test_actual_installs_fail_without_hashes_or_wheels():
    for filename in ["Dockerfile", "Dockerfile.test", ".gitlab-ci.yml"]:
        text = (ROOT / filename).read_text()
        installs = [line for line in text.splitlines() if "pip install " in line]
        assert installs
        for line in installs:
            assert "--require-hashes" in line and "--only-binary=:all:" in line
            assert ".lock" in line


def test_ci_scans_actual_archives_and_is_blocking():
    text = (ROOT / ".gitlab-ci.yml").read_text()
    assert "python-vulnerability-audit:" in text
    assert "image-vulnerability-audit:" in text
    assert "--input pipeline-image.tar" in text and "--input egress-image.tar" in text
    assert "--severity HIGH,CRITICAL" in text and "--exit-code 1" in text
    audit = text.split("image-vulnerability-audit:", 1)[1]
    assert "job: smoke" in audit and "artifacts: true" in audit
    assert "allow_failure: true" not in audit
    assert "--ignore-unfixed" not in audit and "--ignore-vuln" not in text


def test_every_ci_external_image_and_service_digest_pinned():
    text = (ROOT / ".gitlab-ci.yml").read_text()
    for line in text.splitlines():
        if re.match(r"\s*(?:image: |name: )", line) and ("python:" in line or "node:" in line or "docker:" in line or "ghcr.io/" in line or "aquasec/" in line):
            assert "@sha256:" in line
    assert re.search(r"docker:24-dind@sha256:[a-f0-9]{64}", text)


def test_no_unchecked_pip_input_into_test_image():
    text = (ROOT / "Dockerfile.test").read_text()
    assert "-r requirements-dev.lock" in text
    assert "COPY requirements*.txt requirements*.lock ./" in text
    assert "FROM ${BASE_IMAGE}" in text  # local image just built, not an external moving tag


def test_runtime_packaging_lock_and_smoke_gate():
    locks = ('requirements.lock', 'requirements-dev.lock', 'requirements-audit.lock')
    rows = [next(row for row in entries(lock) if row.startswith('packaging==')) for lock in locks]
    assert len(set(rows)) == 1
    assert rows[0].split()[0] in entries('requirements.txt')
    pipeline = (ROOT / '.github/workflows/pipeline-v2.yml').read_text()
    assert pipeline.index('-r requirements.lock') < pipeline.index('scripts.v2_runtime_smoke') < pipeline.index('python -m scripts.v2_actions\n')
    qualification = (ROOT / '.github/workflows/qualification-v2-extensions.yml').read_text()
    assert qualification.index('python -m venv "$runtime"') < qualification.index('-r requirements.lock') < qualification.index('scripts.v2_runtime_smoke') < qualification.index('-r requirements-dev.lock')

"""Lot 23 : le contexte de test contient les fichiers contrôlés par les tests."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUPPORT_FILES = (
    "Dockerfile", "Dockerfile.test", "Dockerfile.test.dockerignore",
    ".dockerignore", "Makefile", ".gitlab-ci.yml", "renovate.json",
    "docker-compose.agent.yml", "docker-compose.egress.yml",
    "docker/npm-tools/package.json", "docker/npm-tools/package-lock.json",
    "docker/npm-tools/check-lock.js", "docker/npm-tools/sync-args.js",
    "docker/npm-tools/compare-lock.js", "docker/egress-proxy/allowlist.txt",
)


def test_all_test_support_files_are_present():
    for name in SUPPORT_FILES:
        assert (ROOT / name).is_file(), f"fichier de test manquant : {name}"


def test_test_build_context_keeps_ci_and_still_excludes_secrets():
    ignore = (ROOT / "Dockerfile.test.dockerignore").read_text()
    active = {line.strip() for line in ignore.splitlines()
              if line.strip() and not line.lstrip().startswith("#")}
    assert ".gitlab-ci.yml" not in active
    assert {".env", ".env.*", "*.key", "*.pem"} <= active
    prod = (ROOT / ".dockerignore").read_text()
    assert ".gitlab-ci.yml" in prod.splitlines()
    df = (ROOT / "Dockerfile.test").read_text()
    assert "COPY docker/ ./docker/" in df
    copy_lines = [line for line in df.splitlines() if line.startswith("COPY ")]
    assert not any(line.startswith("COPY . ") for line in copy_lines)
    copied = " ".join(copy_lines)
    for name in SUPPORT_FILES:
        if not name.startswith("docker/"):
            assert name in copied

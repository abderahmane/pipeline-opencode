"""Lot 119 : type de repo `flutter` (`flutter test` seul), SDK optionnel dans l'image."""
from __future__ import annotations

import re
from pathlib import Path
from unittest import mock

import pytest

from opencode_pipeline import agent_server, config_check, hardening, tests_runner
from opencode_pipeline.git_ops import CmdResult

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _reset():
    tests_runner._FLUTTER_HEALED.clear()
    yield
    tests_runner._FLUTTER_HEALED.clear()


def _projet(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "pubspec.yaml").write_text("name: app\n", encoding="utf-8")
    return tmp_path


def _fake(results, calls):
    def fake(cmd, cwd, timeout=None, may_fail=False, env=None):
        calls.append(list(cmd))
        r = results.get(" ".join(cmd), CmdResult(0, "", ""))
        if (cmd[:3] == ["flutter", "pub", "get"]):
            (cwd / ".dart_tool").mkdir(exist_ok=True)
            (cwd / ".dart_tool" / "package_config.json").write_text("{}", encoding="utf-8")
        return r
    return fake


def test_type_connu():
    assert "flutter" in tests_runner.KNOWN_REPO_TYPES


def test_pub_get_puis_flutter_test_no_pub(tmp_path):
    repo, calls = _projet(tmp_path), []
    with mock.patch.object(tests_runner, "run", _fake({}, calls)):
        result = tests_runner.run_tests(repo, "flutter", 60)
    assert result.ok
    assert calls == [["flutter", "pub", "get"], ["flutter", "analyze", "--no-pub"], ["flutter", "test", "--no-pub", "--concurrency=1"]]


def test_pub_get_saute_si_manifestes_inchanges(tmp_path):
    repo, calls = _projet(tmp_path), []
    with mock.patch.object(tests_runner, "run", _fake({}, calls)):
        tests_runner.run_tests(repo, "flutter", 60)
        calls.clear()
        tests_runner.run_tests(repo, "flutter", 60)
        assert calls == [["flutter", "analyze", "--no-pub"], ["flutter", "test", "--no-pub", "--concurrency=1"]]
        calls.clear()
        (repo / "pubspec.yaml").write_text("name: app2\n", encoding="utf-8")
        tests_runner.run_tests(repo, "flutter", 60)
    assert calls[0] == ["flutter", "pub", "get"]


def test_echec_pub_get_ne_lance_pas_les_tests(tmp_path):
    repo, calls = _projet(tmp_path), []
    bad = CmdResult(1, "", "pub.dev injoignable")
    with mock.patch.object(tests_runner, "run", _fake({"flutter pub get": bad}, calls)):
        result = tests_runner.run_tests(repo, "flutter", 60)
    assert not result.ok and "tests NON lancés" in result.stderr
    assert ["flutter", "test", "--no-pub", "--concurrency=1"] not in calls


def test_analyze_en_echec_ne_lance_pas_flutter_test(tmp_path):
    repo, calls = _projet(tmp_path), []
    bad = CmdResult(1, "info - Unused import - lib/a.dart:1:8 - unused_import", "")
    with mock.patch.object(tests_runner, "run", _fake({"flutter analyze --no-pub": bad}, calls)):
        result = tests_runner.run_tests(repo, "flutter", 60)
    assert not result.ok
    assert "flutter analyze en échec" in result.stderr and "unused_import" in result.stderr
    assert ["flutter", "test", "--no-pub", "--concurrency=1"] not in calls


def test_une_seule_reparation_sur_paquet_introuvable(tmp_path):
    repo, calls = _projet(tmp_path), []
    bad = CmdResult(1, "", "Could not find package foo")
    with mock.patch.object(tests_runner, "run", _fake({"flutter test --no-pub --concurrency=1": bad}, calls)):
        result = tests_runner.run_tests(repo, "flutter", 60)
        assert not result.ok
        assert calls.count(["flutter", "test", "--no-pub", "--concurrency=1"]) == 2
        calls.clear()
        tests_runner.run_tests(repo, "flutter", 60)
    assert calls.count(["flutter", "test", "--no-pub", "--concurrency=1"]) == 1   # pas de seconde réparation


def test_tests_sans_secrets():
    src = (REPO / "opencode_pipeline" / "tests_runner.py").read_text(encoding="utf-8")
    bloc = src[src.index("def _flutter_pub_get_if_needed"):src.index("def run_tests")]
    assert bloc.count("env=untrusted_env()") >= 3 and "env=None" not in bloc


def test_agent_et_check_config():
    assert {"flutter", "dart"} <= agent_server.ALLOWED_COMMANDS
    assert config_check._TOOLS_BY_REPO_TYPE["flutter"] == ("flutter", "dart")
    assert {"FLUTTER_ROOT", "PUB_CACHE"} <= hardening.AGENT_ENV_KEEP


def test_image_alpine_inchangee_et_sans_flutter():
    d = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "flutter" not in d.lower()
    assert "alpine" in d.split("\n")[2]


def _args(texte: str) -> list[str]:
    return re.findall(r"^ARG (?:OPENCODE_AI_SHA512|OPENCODE_AI_VERSION|ECC_VERSION|ECC_SHA512|AGENTSHIELD_VERSION|"
                      r"AGENTSHIELD_SHA512)=.*$", texte, re.M)


def test_image_debian_memes_outils_npm_que_l_image_alpine():
    d = (REPO / "Dockerfile").read_text(encoding="utf-8")
    f = (REPO / "Dockerfile.agent-flutter").read_text(encoding="utf-8")
    assert re.search(r"^FROM node:\S+-trixie-slim", f, re.M) and not re.search(r"^FROM .*alpine", f, re.M | re.I)
    assert sorted(_args(d)) == sorted(_args(f)) and len(_args(f)) == 6   # versions et empreintes identiques
    for ligne in ("npm ci --omit=dev --ignore-scripts --no-audit --no-fund", "node check-lock.js",
                  "ecc-install --target opencode --profile full --enable-hooks",
                  "cmp \"$ECC_REFERENCE_DIR/package-lock.json\"", "ln -s /opt/ecc/deps/node_modules"):
        assert ligne in d and ligne in f
    assert "ENTRYPOINT [\"tini\", \"--\"]" in f and "opencode_pipeline.agent_server" in f
    code = "\n".join(ligne for ligne in f.splitlines() if not ligne.lstrip().startswith("#"))
    assert "apk " not in code and "openjdk" not in code and "chromium" not in code.lower()


def test_flutter_exige_version_et_empreinte_et_preuve_widget():
    f = (REPO / "Dockerfile.agent-flutter").read_text(encoding="utf-8")
    assert re.search(r"^ARG FLUTTER_VERSION$", f, re.M) and re.search(r"^ARG FLUTTER_SHA256_AMD64$", f, re.M)
    s = (REPO / "docker" / "install_flutter.sh").read_text(encoding="utf-8")
    assert "sha256sum -c" in s and "flutter test --no-pub" in s
    assert "MaterialApp(" in s and "Scaffold(" in s     # preuve réelle : le cas qui débordait la pile sous musl
    assert "sans FLUTTER_SHA256_AMD64" in s and "base Alpine" in s


def _sh(tmp_path, env):
    import subprocess
    return subprocess.run(["sh", str(REPO / "docker" / "install_flutter.sh"), str(tmp_path / "f")],
                          capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", **env})


def test_script_sans_version_echoue_ferme(tmp_path):
    proc = _sh(tmp_path, {})
    assert proc.returncode != 0 and "FLUTTER_VERSION vide" in proc.stderr and not (tmp_path / "f").exists()


def test_script_version_sans_empreinte_echoue_ferme(tmp_path):
    proc = _sh(tmp_path, {"FLUTTER_VERSION": "3.0.0"})
    assert proc.returncode != 0
    assert "sans FLUTTER_SHA256_AMD64" in proc.stderr or "Alpine" in proc.stderr   # Alpine : refusé avant


def test_script_architecture_non_geree(tmp_path):
    proc = _sh(tmp_path, {"FLUTTER_VERSION": "3.0.0", "TARGETARCH": "arm64"})
    assert proc.returncode != 0 and ("arm64" in proc.stderr or "Alpine" in proc.stderr)


def test_surcouche_compose():
    c = (REPO / "docker-compose.flutter.yml").read_text(encoding="utf-8")
    assert "image: opencode-agent-flutter" in c and "dockerfile: Dockerfile.agent-flutter" in c
    assert "FLUTTER_VERSION: ${FLUTTER_VERSION:?" in c and "FLUTTER_SHA256_AMD64: ${FLUTTER_SHA256_AMD64:?" in c
    assert "opencode-pub:/home/node/.pub-cache" in c and "opencode-flutter-sdk:/opt/flutter" in c
    assert "  opencode-pub: {}" in c and "  opencode-flutter-sdk: {}" in c
    mk = (REPO / "Makefile").read_text(encoding="utf-8")
    assert "ifeq ($(FLUTTER),1)" in mk and "build-agent-flutter:" in mk
    assert "agent-up: $(AGENT_IMAGE_DEP)" in mk


@pytest.mark.parametrize("fichier", ["allowlist.txt", "allowlist-agent.txt"])
def test_allowlists(fichier):
    lignes = (REPO / "docker" / "egress-proxy" / fichier).read_text(encoding="utf-8").splitlines()
    assert ".pub.dev" in lignes and "storage.googleapis.com" in lignes


def test_chaine_doc():
    lots = (REPO / "LOTS.md").read_text(encoding="utf-8")
    readme = (REPO / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
    assert re.search(r"^\| 119 \|", lots, re.M)
    assert "## Projets Flutter : `flutter test` (lot 119)" in readme
    assert "Dockerfile.agent-flutter" in readme and "128 Ko" in readme
    assert "`flutter`, `docs`" in readme


# --- check-config : en mode agent, les outils sont ceux du service agent ------------------------------


def _cfg(*types: str):
    from opencode_pipeline.config import RepoConfig
    cfg = mock.MagicMock()
    cfg.repos = [RepoConfig(f"r{i}", t) for i, t in enumerate(types)]
    return cfg


def test_check_outils_utilise_le_service_agent(monkeypatch):
    monkeypatch.setattr(config_check.shutil, "which", lambda name: "/usr/bin/" + name if name in ("git", "opencode") else None)
    res = {r.label: r for r in config_check.check_tools_installed(
        _cfg("flutter"), agent_tools={"opencode": True, "flutter": True, "dart": True})}
    assert res["Outil 'flutter' installé"].ok and res["Outil 'dart' installé"].ok   # absents en local, présents côté agent
    assert "service agent" in res["Outil 'flutter' installé"].detail


def test_check_outil_absent_de_l_agent_est_signale_meme_present_en_local(monkeypatch):
    monkeypatch.setattr(config_check.shutil, "which", lambda name: "/usr/bin/" + name)
    res = {r.label: r for r in config_check.check_tools_installed(
        _cfg("flutter"), agent_tools={"opencode": True, "flutter": False, "dart": False})}
    assert not res["Outil 'flutter' installé"].ok and "service agent" in res["Outil 'flutter' installé"].detail


def test_check_git_reste_local(monkeypatch):
    monkeypatch.setattr(config_check.shutil, "which", lambda name: None)
    res = {r.label: r for r in config_check.check_tools_installed(_cfg("node"), agent_tools={"git": True, "npm": True})}
    assert not res["Outil 'git' installé"].ok


def test_check_hors_mode_agent_inchange(monkeypatch):
    monkeypatch.delenv("AGENT_RUNNER_URL", raising=False)
    monkeypatch.setattr(config_check.shutil, "which", lambda name: None)
    res = {r.label: r for r in config_check.check_tools_installed(_cfg("flutter"), environ={})}
    assert not res["Outil 'flutter' installé"].ok and "dans le PATH" in res["Outil 'flutter' installé"].detail



def test_sdk_declare_sûr_pour_git():
    """Le SDK (dépôt git de root) lu par l'utilisateur node : sans safe.directory, `flutter pub get` meurt sur
    « detected dubious ownership »."""
    script = (REPO / "docker" / "install_flutter.sh").read_text(encoding="utf-8")
    assert 'git config --system --add safe.directory "$DEST"' in script
    # avant le premier appel à flutter
    assert script.index("safe.directory") < script.index("flutter --version")


def test_sdk_entier_proprietaire_node_dans_la_couche_d_extraction():
    """flutter écrit dans le SDK (packages/flutter_tools/.dart_tool...) : volume nommé + propriétaire node."""
    script = (REPO / "docker" / "install_flutter.sh").read_text(encoding="utf-8")
    assert 'chown -R node:node "$DEST"' in script and "bin/cache\"" not in script.split("chown -R")[1].split("\n")[0]
    assert script.index("tar -xJf") < script.index("flutter --version") < script.index("chown -R")

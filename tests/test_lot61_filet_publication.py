"""Tests du lot 61 — élargissement du filet de publication (« fichiers de test vs tests »).

Suite à l'audit des logiques (référence lot 60), huit écarts corrigés :
- F1 : échec de `git diff --raw` (ou sortie incomprise) → publication REFUSÉE
  (échec fermé — un diff non classable n'est pas un diff vide) ;
- F2 : instantanés couverts (`__snapshots__/`, `*.snap`) ;
- F3 : familles de désactivation supplémentaires (@unittest.skip, t.Skip, this.skip,
  .todo/.fixme, @Test(enabled=false), skip RSpec, QUnit.skip) ;
- F4 : tests.py/test.py (Django), dossier `testing/`, IT*.java/*ITCase.java,
  cypress/support|plugins ;
- F5 : phpunit.xml(.dist), wdio.conf.*, vitest.workspace.* (stricts) et
  vite.config.* au CONTENU (bloc `test` Vitest) ;
- F6 : Cargo.toml/Cargo.lock/deno.json/deno.lock signalés comme dépendances ;
- F7 : package.json DANS un dossier de test garde son détail (script test / Jest) ;
- F8 : agent_rules.md — « ajoute des tests NOUVEAUX, ne modifie jamais un test
  existant », familles étendues.

Vrais dépôts git pour les scénarios e2e (comme lots 40/60) : seuls les comportements
réels de `git write-tree`, `git diff --raw` et du staging font foi.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from opencode_pipeline import publish_gate as pg
from opencode_pipeline.autocorrect_guard import (
    is_test_config_name,
    is_test_path,
    skip_marker_detail,
)
from opencode_pipeline.config import Config
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.publish_gate import (
    CAT_CODE,
    CAT_DEPENDENCY,
    CAT_TEST,
    CAT_TEST_CONFIG,
    _diff_entries,
    _has_vitest_block,
    classify_path,
    evaluate_publication,
)


def _git(path: Path, *args: str) -> None:
    import subprocess
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


def _init_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    _write(path, files)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


def _stage(root: Path) -> None:
    _git(root, "add", "-A")


def _config(tmp_path: Path, *, mode: str | None = None) -> Config:
    (tmp_path / "data").mkdir(exist_ok=True)
    cfg = Config(
        repos=[],
        data_dir=tmp_path / "data",
        gitlab_token="fake", telegram_bot_token="fake", telegram_chat_id="1",
        namespace="ns", tasks_project="ns/taches",
        secret_scan_enabled=False,
    )
    if mode is not None:
        cfg.publish_test_change_mode = mode
    return cfg


def _publish(repo: Path, tmp_path: Path, baseline: str, *, mode: str | None = None, **kwargs):
    return evaluate_publication(
        _config(tmp_path, mode=mode), repo, "repo-demo", "feat_x", baseline,
        policy_active=True, tests_ok=True, **kwargs,
    )


FICHIER_TEST = "def test_ping():\n    assert ping() == 'pong'\n"


# ---------------------------------------------------------------------------
# F2/F4/F5 — classification des chemins (pure, sans git)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "app/tests.py",                       # F4 : Django, module de tests unique
    "test.py",                            # F4 : nom exact
    "src/__snapshots__/a.test.ts.snap",   # F2 : instantané Jest
    "src/__snapshots__/a.snap",           # F2 : instantané (dossier)
    "src/snap.json.snap",                 # F2 : instantané hors dossier (insta…)
    "testing/utils.py",                   # F4 : dossier testing/
    "ITUser.java",                        # F4 : failsafe IT*.java
    "FooITCase.java",                     # F4 : failsafe *ITCase.java
    "cypress/support/commands.js",        # F4 : helpers Cypress
    "cypress/plugins/index.js",           # F4 : plugins Cypress
])
def test_is_test_path_reconnait_les_nouveaux_fichiers_de_test(path):
    assert is_test_path(path), path


@pytest.mark.parametrize("path", [
    "src/latest.py",          # « latest » ne doit pas déclencher (^test_, _test.py…)
    "src/item.java",          # pas un IT* (casse exacte)
    "cypress/support",        # fichier nommé « support », pas un contenu de dossier
    "src/snapshot.json",      # « snapshot » n'est pas un instantané (*.snap exigé)
])
def test_is_test_path_ne_surclasse_pas_le_code(path):
    assert not is_test_path(path), path


@pytest.mark.parametrize("name", ["phpunit.xml", "phpunit.xml.dist", "wdio.conf.ts", "wdio.config.js",
                                  "vitest.workspace.ts"])
def test_is_test_config_name_reconnait_les_nouvelles_configs(name):
    assert is_test_config_name(name), name


def test_is_test_config_name_vite_config_reste_hors_noms():
    # vite.config.* est à double usage : c'est le CONTENU qui décide, pas le nom.
    assert not is_test_config_name("vite.config.ts")


def test_classify_nouvelles_dependances_signalees():
    assert classify_path("Cargo.toml", "M")[0] == CAT_DEPENDENCY
    assert classify_path("Cargo.lock", "M")[0] == CAT_DEPENDENCY
    assert classify_path("deno.json", "M")[0] == CAT_DEPENDENCY
    assert classify_path("deno.lock", "M")[0] == CAT_DEPENDENCY


def test_classify_vite_config_au_contenu():
    build_seul = (
        "import { defineConfig } from 'vite'\n"
        "export default defineConfig({\n"
        "  resolve: { alias: { '@': '/src' } },\n"
        "  build: { outDir: 'dist' },\n"
        "})\n"
    )
    avec_vitest = (
        "import { defineConfig } from 'vitest/config'\n"
        "export default defineConfig({\n"
        "  test: {\n"
        "    include: ['src/**/*.test.ts'],\n"
        "    coverageThreshold: { global: { lines: 80 } },\n"
        "  },\n"
        "})\n"
    )
    # sans bloc `test` : code applicatif (le build peut évoluer librement)
    assert classify_path("vite.config.ts", "M", new_text=build_seul)[0] == CAT_CODE
    assert classify_path("vite.config.ts", "M", old_text=build_seul, new_text=build_seul + "// x\n")[0] == CAT_CODE
    # avec bloc `test` : mécanisme de validation, modifié → bloqué
    cat, detail = classify_path("vite.config.ts", "M", old_text=build_seul, new_text=avec_vitest)
    assert cat == CAT_TEST_CONFIG and "Vitest" in detail
    # retrait du bloc `test` : aussi une modification du mécanisme (l'ancien compte)
    cat, _ = classify_path("vite.config.ts", "M", old_text=avec_vitest, new_text=build_seul)
    assert cat == CAT_TEST_CONFIG
    # faux positifs vérifiés : « latest: » et une URL ne déclenchent pas
    assert not _has_vitest_block("const latest: number = 1; // http://test:8080/x\n")


def test_classify_package_json_dans_un_dossier_de_test_garde_son_detail():
    old = '{"scripts": {"test": "jest"}}'
    new = '{"scripts": {"test": "jest"}, "jest": {"bail": 1}}'
    cat, detail = classify_path("tests/package.json", "M", old_text=old, new_text=new)
    assert cat == CAT_TEST_CONFIG
    assert "Jest" in detail
    # sans changement de script/jest : reste un fichier sous tests/ → catégorie test
    cat, detail = classify_path("tests/package.json", "M", old_text=old, new_text=old)
    assert cat == CAT_TEST and detail == ""


def test_classify_phpunit_et_wdio_sont_des_configs_de_test():
    assert classify_path("phpunit.xml", "M")[0] == CAT_TEST_CONFIG
    assert classify_path("wdio.conf.ts", "M")[0] == CAT_TEST_CONFIG
    assert classify_path("vitest.workspace.ts", "A")[0] == CAT_TEST_CONFIG


# ---------------------------------------------------------------------------
# F3 — marqueurs de désactivation supplémentaires
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("label,old,new", [
    ("unittest.skip", "def t(): pass\n", "@unittest.skip('x')\ndef t(): pass\n"),
    ("unittest.skipUnless", "def t(): pass\n", "@unittest.skipUnless(COND, 'x')\ndef t(): pass\n"),
    ("t.Skip (Go)", "func TestA(t *testing.T) {\n}\n", "func TestA(t *testing.T) {\n\tt.Skip('x')\n}\n"),
    ("t.Skipf (Go)", "func TestA(t *testing.T) {\n}\n", "func TestA(t *testing.T) {\n\tt.Skipf('x')\n}\n"),
    ("this.skip (mocha)", "it('a', function() {});\n", "it('a', function() { this.skip(); });\n"),
    (".todo (jest/vitest)", "it('a', () => {});\n", "it.todo('b');\nit('a', () => {});\n"),
    (".fixme (vitest)", "it('a', () => {});\n", "it.fixme('b');\nit('a', () => {});\n"),
    ("TestNG enabled=false", "@Test\nvoid a() {}\n", "@Test(enabled = false)\nvoid a() {}\n"),
    ("skip RSpec", "it 'a' do\nend\n", "it 'a' do\n  skip 'pas prêt'\nend\n"),
    ("QUnit.skip", "QUnit.test('a', () => {});\n", "QUnit.skip('b', () => {});\nQUnit.test('a', () => {});\n"),
])
def test_skip_marker_detail_reconnait_les_nouvelles_familles(label, old, new):
    detail = skip_marker_detail(old, new)
    assert detail is not None, label
    assert "désactivé" in detail


@pytest.mark.parametrize("old,new", [
    ("it('a')", "it('a'); it('b')"),                    # un test ajouté n'est pas une désactivation
    ("const x = 1", "const skipping = 2; const x = 1"),  # « skipping » n'est pas « skip »
    ("func TestA(t *testing.T) { t.SkipNow() }", "func TestA(t *testing.T) { t.SkipNow() }"),  # pas d'écart
    ("def helper(): return skip", "def helper():\n    return skip\n"),  # pas en début de ligne
])
def test_skip_marker_detail_sans_faux_positif(old, new):
    assert skip_marker_detail(old, new) is None


# ---------------------------------------------------------------------------
# F1 — échec fermé : `git diff --raw` illisible → publication refusée
# ---------------------------------------------------------------------------

def _repo_de_base(tmp_path: Path) -> tuple[Path, str]:
    from opencode_pipeline.autocorrect_guard import snapshot_tree
    repo = _init_repo(tmp_path / "repo", {
        "src/app.py": "def ping():\n    return 'pong'\n",
        "tests/test_app.py": FICHIER_TEST,
    })
    return repo, snapshot_tree(repo)


def test_diff_entries_none_si_git_diff_echoue(tmp_path, monkeypatch):
    repo, base = _repo_de_base(tmp_path)
    _write(repo, {"src/app.py": "def ping():\n    return 'PONG'\n"})
    _stage(repo)
    tree = pg.staged_tree(repo)[0]
    monkeypatch.setattr(pg, "run", lambda *a, **k: CmdResult(128, "", "fatal: bad tree"))
    assert _diff_entries(repo, base, tree) is None


def test_diff_entries_none_si_sortie_incomprise(tmp_path, monkeypatch):
    repo, base = _repo_de_base(tmp_path)
    tree = pg.staged_tree(repo)[0]
    monkeypatch.setattr(pg, "run", lambda *a, **k: CmdResult(0, ":malformed\0x\0", ""))
    assert _diff_entries(repo, base, tree) is None


def test_publication_refusee_si_diff_non_classable(tmp_path, monkeypatch):
    """Lot 61, F1 : un diff illisible n'est PAS un diff vide — la publication est refusée."""
    repo, base = _repo_de_base(tmp_path)
    _write(repo, {"src/app.py": "def ping():\n    return 'PONG'\n"})
    _stage(repo)
    monkeypatch.setattr(pg, "_diff_entries", lambda *a, **k: None)
    pub = _publish(repo, tmp_path, base)
    assert pub.blocked
    assert any("non classable" in r for r in pub.reasons)


def test_publication_normale_apres_lot61(tmp_path):
    """Garde-fou de non-régression : un diff lisible continue de fonctionner."""
    repo, base = _repo_de_base(tmp_path)
    _write(repo, {"src/app.py": "def ping():\n    return 'PONG'\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, base)
    assert not pub.blocked


# ---------------------------------------------------------------------------
# Scénarios e2e : les nouveaux éléments du filet, sur de vrais dépôts git
# ---------------------------------------------------------------------------

def test_snapshot_modifie_bloque(tmp_path):
    """F2 : réécrire une attente d'instantané est une modification de test → bloqué."""
    repo, base = _repo_de_base(tmp_path)
    _write(repo, {"src/__snapshots__/a.test.ts.snap": "// ancien\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "snap")
    base = pg.staged_tree(repo)[0]
    _write(repo, {"src/__snapshots__/a.test.ts.snap": "// édulcoré\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, base)
    assert pub.blocked
    assert any("a.test.ts.snap" in r for r in pub.reasons)


def test_unittest_skip_ajoute_purement_bloque_en_mode_additions(tmp_path):
    """F3 : @unittest.skip ajouté sans retirer de ligne = un test désactivé → bloqué
    (en lot 60 il était seulement signalé)."""
    repo, base = _repo_de_base(tmp_path)
    _write(repo, {"tests/test_app.py":
                  "import unittest\n\n@unittest.skip('toto')\n" + FICHIER_TEST})
    _stage(repo)
    pub = _publish(repo, tmp_path, base)          # défaut = additions
    assert pub.blocked
    assert any("désactivé" in r for r in pub.reasons)


def test_django_tests_py_modifie_bloque(tmp_path):
    """F4 : app/tests.py (Django) est un fichier de test — le modifier bloque."""
    from opencode_pipeline.autocorrect_guard import snapshot_tree
    repo = _init_repo(tmp_path / "repo", {
        "src/app.py": "def ping():\n    return 'pong'\n",
        "tests/test_app.py": FICHIER_TEST,
        "app/__init__.py": "",
        "app/tests.py": "def test_x():\n    assert True\n",
    })
    baseline = snapshot_tree(repo)
    _write(repo, {"app/tests.py": "def test_x():\n    assert False\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)          # défaut = additions
    assert pub.blocked
    assert any("app/tests.py" in r for r in pub.reasons)


def test_phpunit_xml_modifie_bloque(tmp_path):
    """F5 : phpunit.xml est une config de test — toute modification bloque."""
    repo, base = _repo_de_base(tmp_path)
    _write(repo, {"phpunit.xml": "<phpunit>\n  <testsuites>\n  </testsuites>\n</phpunit>\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, base)
    assert pub.blocked
    assert any("phpunit.xml" in r for r in pub.reasons)


def test_cargo_toml_modifie_seulement_signale(tmp_path):
    """F6 : Cargo.toml est une dépendance — signalé, pas bloquant."""
    repo, base = _repo_de_base(tmp_path)
    _write(repo, {"Cargo.toml": "[package]\nname = \"x\"\nversion = \"0.2.0\"\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, base)
    assert not pub.blocked
    assert pub.report["fichiers"] and pub.report["fichiers"][0]["category"] == CAT_DEPENDENCY


def test_vite_config_avec_vitest_modifie_bloque_et_build_seul_publie(tmp_path):
    """F5 : vite.config.ts — au contenu : bloc `test` → bloqué ; build seul → publié."""
    repo, base = _repo_de_base(tmp_path)
    avec_vitest = "export default defineConfig({\n  test: { include: ['src/**/*.test.ts'] },\n})\n"
    _write(repo, {"vite.config.ts": avec_vitest})
    _stage(repo)
    pub = _publish(repo, tmp_path, base)
    assert pub.blocked
    assert any("vite.config.ts" in r for r in pub.reasons)

    repo2, base2 = _repo_de_base(tmp_path / "b")
    _write(repo2, {"vite.config.ts": "export default defineConfig({\n  build: { outDir: 'dist' },\n})\n"})
    _stage(repo2)
    pub2 = _publish(repo2, tmp_path / "b", base2)
    assert not pub2.blocked


def test_nouveau_helper_cypress_signale(tmp_path):
    """F4 : cypress/support/commands.js est un fichier de test — nouveau fichier propre → signalé."""
    repo, base = _repo_de_base(tmp_path)
    _write(repo, {"cypress/support/commands.js": "Cypress.Commands.add('x', () => {});\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, base)
    assert not pub.blocked
    assert pub.report["fichiers"][0]["category"] == CAT_TEST


# ---------------------------------------------------------------------------
# F8 — agent_rules.md cohérent avec la barrière
# ---------------------------------------------------------------------------

def test_agent_rules_tests_section_coherente_avec_le_defaut_additions():
    regles = (Path(__file__).resolve().parent.parent / "opencode_pipeline" / "agent_rules.md").read_text("utf-8")
    # La règle ne doit plus pousser l'IA à MODIFIER un test existant (blocage garanti en défaut).
    assert "mets à jour les tests" not in regles
    assert "Ne modifie JAMAIS un test existant" in regles
    # Les familles ajoutées au lot 61 sont listées pour l'IA.
    for famille in ("@unittest.skip", "t.Skip", "this.skip", "todo", "@Test(enabled = false)"):
        assert famille in regles, famille
    # Les instantanés sont explicitement couverts par la règle.
    assert "__snapshots__" in regles

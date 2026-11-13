"""Lot 118 : les outils ECC de l'image trouvent @opencode-ai/plugin.

Constat réel (run GitHub Actions, mode mono-conteneur, sans dossier ECC monté depuis
l'hôte) : opencode meurt AVANT tout appel de modèle —
« ResolveMessage: Cannot find module '@opencode-ai/plugin/tool' from
/opt/ecc/opencode/tools/check-coverage.ts » (session morte à loop step=0), affiché
« UnknownError / Unexpected server error » ; la sonde de modèle et les tâches échouent en
~3 s. Cause : ecc-install dépose package.json + package-lock.json dans
$OPENCODE_CONFIG_DIR mais n'installe PAS node_modules, et au runtime opencode ne peut pas
l'installer (dossier root, conteneur --read-only). En mode agent, le dossier hôte monté
sur /opt/ecc/opencode contenait déjà node_modules : le défaut restait invisible.

Correctif : npm ci AU BUILD depuis le lockfile de référence du paquet ecc-universal
(déjà figé), dépendances dans /opt/ecc/deps, lien $OPENCODE_CONFIG_DIR/node_modules ;
le smoke test échoue fermé (import réel) si le module manque.

Les tests n'appellent ni docker ni le réseau : la RÉSOLUTION est rejouée pour de vrai avec
node sur une arborescence fidèle (lien node_modules vers un dossier de dépendances
voisin, paquet à `exports` « ./tool », dépendance du plugin résolue depuis le chemin réel).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DOCKERFILE = (REPO / "Dockerfile").read_text(encoding="utf-8")

NODE = shutil.which("node")
requiert_node = pytest.mark.skipif(NODE is None, reason="node absent de cet environnement")


def _bloc_deps() -> str:
    """Le RUN du Dockerfile qui installe les dépendances des outils ECC."""
    debut = DOCKERFILE.index("# --- Dépendances des outils ECC (@opencode-ai/plugin)")
    fin = DOCKERFILE.index("# --- gitleaks (lot 15)")
    return DOCKERFILE[debut:fin]


def _commande_run(bloc: str) -> str:
    """La commande RUN seule (sans les commentaires)."""
    lignes = [ligne for ligne in bloc.splitlines() if not ligne.lstrip().startswith("#")]
    return "\n".join(lignes)


# --- Dockerfile -------------------------------------------------------------------------


def test_bloc_present_apres_agentshield_et_avant_user_node():
    """Après l'étape AgentShield (la config scannée reste intacte) et avant USER node
    (installation et propriété root)."""
    pos_shield = DOCKERFILE.index("agentshield scan --path")
    pos_deps = DOCKERFILE.index("# --- Dépendances des outils ECC (@opencode-ai/plugin)")
    pos_user = DOCKERFILE.index("\nUSER node")
    assert pos_shield < pos_deps < pos_user


def test_lockfile_de_reference_exige_et_empreintes_verifiees():
    cmd = _commande_run(_bloc_deps())
    assert "ENV ECC_REFERENCE_DIR=$NPM_TOOLS_DIR/node_modules/ecc-universal/.opencode" in cmd
    # le package-lock.json de la config doit être celui du paquet figé
    assert re.search(r'cmp "\$ECC_REFERENCE_DIR/package-lock\.json" "\$OPENCODE_CONFIG_DIR/package-lock\.json"', cmd)
    # npm ci (empreintes vérifiées), jamais npm install ; scripts désactivés
    assert "npm ci --ignore-scripts" in cmd
    assert "npm install" not in cmd
    # dev:true dans le lockfile ECC : --omit=dev n'installerait RIEN
    assert "--omit=dev" not in cmd and "--production" not in cmd


def test_dependances_hors_de_la_config_et_lien_node_modules():
    cmd = _commande_run(_bloc_deps())
    assert "/opt/ecc/deps" in cmd
    assert 'ln -s /opt/ecc/deps/node_modules "$OPENCODE_CONFIG_DIR/node_modules"' in cmd


def test_resolution_prouvee_au_build():
    cmd = _commande_run(_bloc_deps())
    assert "node --input-type=module -e \"await import('@opencode-ai/plugin/tool')\"" in cmd
    assert 'cd "$OPENCODE_CONFIG_DIR/tools"' in cmd


def test_image_sans_ecc_inchangee():
    cmd = _commande_run(_bloc_deps())
    assert 'if [ -n "$ECC_VERSION" ]; then' in cmd and cmd.rstrip().endswith("fi")


def test_gitignore_de_l_image_ignore_deja_node_modules():
    """Le lien node_modules est couvert par le .gitignore de l'image (inchangé)."""
    assert "node_modules\\npackage.json\\npackage-lock.json\\nbun.lock" in DOCKERFILE


# --- Résolution rejouée pour de vrai ----------------------------------------------------


def _construire(racine: Path, *, avec_lien: bool) -> Path:
    """/opt/ecc/opencode + /opt/ecc/deps fidèles. Le plugin factice a un `exports` « ./tool »
    et IMPORTE zod (dépendance voisine dans deps/node_modules : résolue depuis le chemin
    réel du plugin, comme avec un lien)."""
    deps = racine / "deps" / "node_modules"
    plugin = deps / "@opencode-ai" / "plugin"
    plugin.mkdir(parents=True)
    (plugin / "package.json").write_text(json.dumps({
        "name": "@opencode-ai/plugin", "version": "1.4.3", "type": "module",
        "exports": {"./tool": "./tool.js"},
    }), encoding="utf-8")
    (plugin / "tool.js").write_text(
        "import { z } from 'zod';\nexport const tool = (d) => ({ ...d, schema: z.ok });\n",
        encoding="utf-8")
    zod = deps / "zod"
    zod.mkdir(parents=True)
    (zod / "package.json").write_text(json.dumps({
        "name": "zod", "version": "4.1.8", "type": "module", "exports": "./index.js"}), encoding="utf-8")
    (zod / "index.js").write_text("export const z = { ok: true };\n", encoding="utf-8")
    config = racine / "opencode"
    (config / "tools").mkdir(parents=True)
    (config / "tools" / "check-coverage.ts").write_text(
        "import { tool } from '@opencode-ai/plugin/tool'\nexport default tool({})\n", encoding="utf-8")
    if avec_lien:
        os.symlink(deps, config / "node_modules")
    return config


def _importer(config: Path) -> subprocess.CompletedProcess[str]:
    assert NODE is not None
    return subprocess.run(
        [NODE, "--input-type=module", "-e", "await import('@opencode-ai/plugin/tool')"],
        cwd=config / "tools", capture_output=True, text=True, timeout=60,
    )


@requiert_node
def test_sans_lien_le_constat_exact_se_reproduit(tmp_path: Path):
    config = _construire(tmp_path, avec_lien=False)
    proc = _importer(config)
    assert proc.returncode != 0
    assert "@opencode-ai/plugin" in proc.stderr and "Cannot find" in proc.stderr or "ERR_MODULE_NOT_FOUND" in proc.stderr


@requiert_node
def test_avec_lien_vers_les_dependances_la_resolution_reussit(tmp_path: Path):
    config = _construire(tmp_path, avec_lien=True)
    proc = _importer(config)
    assert proc.returncode == 0, proc.stderr


# --- smoke test : échec fermé ------------------------------------------------------------


@pytest.fixture()
def fumee(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    faux = tmp_path / "opencode"
    faux.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    faux.chmod(faux.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return tmp_path


def _smoke(capsys: pytest.CaptureFixture[str]) -> str:
    import smoke_test

    smoke_test.main([])
    return capsys.readouterr().out


def _config_ecc(base: Path, *, avec_outils: bool = True, avec_lien: bool = False) -> Path:
    config = _construire(base / "arbre", avec_lien=avec_lien) if avec_outils else (base / "ecc-vide")
    config.mkdir(parents=True, exist_ok=True)
    (config / "opencode.json").write_text('{"$schema":"x"}', encoding="utf-8")
    (config / ".gitignore").write_text("node_modules\n", encoding="utf-8")
    return config


@requiert_node
def test_smoke_echec_ferme_sans_node_modules(fumee, monkeypatch, capsys):
    config = _config_ecc(fumee, avec_lien=False)
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(config))
    sortie = _smoke(capsys)
    assert "❌ config ECC : @opencode-ai/plugin installé (node_modules)" in sortie
    assert "❌ config ECC : '@opencode-ai/plugin/tool' se résout depuis tools/ (import réel)" in sortie


@requiert_node
def test_smoke_vert_avec_node_modules(fumee, monkeypatch, capsys):
    config = _config_ecc(fumee, avec_lien=True)
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(config))
    sortie = _smoke(capsys)
    assert "✅ config ECC : @opencode-ai/plugin installé (node_modules)" in sortie
    assert "✅ config ECC : '@opencode-ai/plugin/tool' se résout depuis tools/ (import réel)" in sortie


def test_smoke_silencieux_sans_outils_importants_le_plugin(fumee, monkeypatch, capsys):
    """Config sans tools/ (ou sans import du plugin) : la garde ne joue pas."""
    config = _config_ecc(fumee, avec_outils=False)
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(config))
    assert "@opencode-ai/plugin" not in _smoke(capsys)
    (config / "tools").mkdir()
    (config / "tools" / "autre.ts").write_text("export const x = 1\n", encoding="utf-8")
    assert "@opencode-ai/plugin" not in _smoke(capsys)


# --- Documentation -----------------------------------------------------------------------


def test_chaine_doc():
    lots = (REPO / "LOTS.md").read_text(encoding="utf-8")
    readme = (REPO / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
    guide = (REPO / "GUIDE_EXPLOITATION.md").read_text(encoding="utf-8")
    assert re.search(r"^\| 118 \|", lots, re.M)
    assert "## Les outils ECC de l'image trouvent @opencode-ai/plugin (lot 118)" in readme
    plat_readme = " ".join(readme.split())
    plat_guide = " ".join(guide.split())   # les docs sont reflowées : comparer à espaces normalisées
    assert "Cannot find module '@opencode-ai/plugin/tool'" in plat_readme
    assert "Cannot find module '@opencode-ai/plugin/tool'" in plat_guide

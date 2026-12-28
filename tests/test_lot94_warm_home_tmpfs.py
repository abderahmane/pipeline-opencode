"""Lot 94 : le smoke test durci réchauffe opencode malgré le masquage tmpfs.

Constat réel (make smoke : --read-only + tmpfs /home/node, tmpfs jetable) :
les deux sondes de permissions échouent « non vérifiable — `opencode debug
config` a échoué (code 1) » dès le premier run. Cause : le tmpfs /home/node
masque la couche d'image — l'échauffement du lot 91 (écrit en USER node dans
/home/node) disparaît au runtime, opencode repart froid À CHAQUE run de smoke
et son premier `opencode debug config` échoue (le smoke test est sans réseau
par conception). Correctifs : archive du HOME chauffé dans /opt/opencode-warm
au build (non masquée : hors de /home/node), restauration par le smoke test
quand le dossier de données manque, et diagnostic du code != 0 enrichi (le
lot 91 n'avait relu le stderr que sur timeout — un échec rapide ne citait
rien).

Les tests n'appellent JAMAIS le vrai opencode : un faux binaire échoue code 1
tant que le HOME qu'il voit est froid (initialisation impossible sans réseau),
renvoie la config inline du pipeline une fois réchauffé — exactement la
sémantique du froid observée en build réel (lot 91). La restauration passe par
la vraie smoke_test.run_permission_probe : ce qui est testé est le chemin du
conteneur durci, pas un double.
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from opencode_pipeline.agent_permissions import (
    OPENCODE_INLINE_CONFIG,
    agent_permission_env,
    agent_rules_path,
    verify_with_opencode,
)

FAUX94 = "\n".join([
    "#!/usr/bin/env python3",
    "import os, sys",
    'n = int(open(os.environ["FAUX94_COMPTEUR"]).read() or "0") + 1',
    'open(os.environ["FAUX94_COMPTEUR"], "w").write(str(n))',
    'home = os.environ.get("HOME", "")',
    'chaud = os.path.isdir(os.path.join(home, ".local", "share", "opencode"))',
    'if not chaud or os.environ.get("FAUX94_ECHEC_CHAUD") == "1":',
    '    e = int(open(os.environ["FAUX94_ECHECS"]).read() or "0") + 1',
    '    open(os.environ["FAUX94_ECHECS"], "w").write(str(e))',
    '    sys.stderr.write("fatal: initialisation impossible (plugin ECC, reseau indisponible)\\n")',
    "    sys.exit(1)",
    'print(os.environ["FAUX94_CONFIG"])',
])

# Faux opencode qui échoue TOUJOURS en citant stderr ET stdout : sert au test du
# diagnostic renforcé du code != 0 (le lot 91 ne relisait ces fichiers que sur timeout).
FAUX94_CODE3 = "\n".join([
    "#!/usr/bin/env python3",
    "import sys",
    'sys.stderr.write("impossible d\'installer le plugin ECC : registre inatteignable\\n")',
    'sys.stdout.write(\'{"error":"plugin load failed"}\\n\')',
    "sys.exit(3)",
])


@pytest.fixture()
def fumee(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Montage du conteneur durci simulé : HOME vide (tmpfs), archive factice,
    faux opencode en tête de PATH, config inline réelle du pipeline."""
    home = tmp_path / "home"
    home.mkdir()  # tmpfs : VIDE au démarrage
    warm = tmp_path / "warm"
    (warm / ".local" / "share" / "opencode").mkdir(parents=True)
    (warm / ".local" / "share" / "opencode" / "initialise").write_text("chaud", encoding="utf-8")
    cfg: dict[str, Any] = json.loads(agent_permission_env({})[OPENCODE_INLINE_CONFIG])
    rules_file = agent_rules_path({})
    if rules_file is not None:
        cfg["instructions"] = [str(rules_file)]
    compteur = tmp_path / "appels"
    echecs = tmp_path / "echecs"
    compteur.write_text("0", encoding="utf-8")
    echecs.write_text("0", encoding="utf-8")
    script = tmp_path / "opencode"  # nom EXACT : résolution via shutil.which(PATH)
    script.write_text(FAUX94, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OPENCODE_WARM_HOME", str(warm))
    monkeypatch.setenv("FAUX94_COMPTEUR", str(compteur))
    monkeypatch.setenv("FAUX94_ECHECS", str(echecs))
    monkeypatch.setenv("FAUX94_CONFIG", json.dumps(cfg))
    monkeypatch.delenv("FAUX94_ECHEC_CHAUD", raising=False)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return {"home": home, "warm": warm, "compteur": compteur, "echecs": echecs}


def _sonde_smoke(fumee: dict[str, Path], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    """Lance le VRAI smoke_test.main(['--permissions']) — le chemin du conteneur."""
    import smoke_test

    rc = smoke_test.main(["--permissions"])
    return rc, capsys.readouterr().out


def test_home_vide_rechauffe_depuis_l_archive_et_les_sondes_passent(fumee, capsys):
    """Le scénario make smoke : tmpfs /home/node vide → restauration → sondes vertes."""
    rc, out = _sonde_smoke(fumee, capsys)
    assert rc == 0, out
    assert "échauffement de opencode restauré depuis" in out
    assert "✅ refus appliqués par opencode (repo sans config)" in out
    assert "✅ refus maintenus malgré un opencode.json hostile" in out
    # l'archive est arrivée dans le HOME (dossier de données + contenu)
    assert (fumee["home"] / ".local" / "share" / "opencode" / "initialise").read_text("utf-8") == "chaud"
    # le faux opencode n'a JAMAIS échoué : aucune initialisation à payer au runtime
    assert fumee["echecs"].read_text("utf-8") == "0"


def test_smoke_complet_restaure_avant_version(fumee, capsys):
    """Le mode complet (et non --permissions) doit restaurer avant --version."""
    import smoke_test

    script = fumee["home"].parent / "opencode"
    fake = FAUX94.replace(
        "import os, sys",
        "import os, sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    os.makedirs(os.path.join(os.environ['HOME'], '.local/share/opencode'), exist_ok=True)\n"
        "    print('fake version')\n"
        "    sys.exit(0)",
    ).replace(
        'chaud = os.path.isdir(os.path.join(home, ".local", "share", "opencode"))',
        'chaud = os.path.isfile(os.path.join(home, ".local", "share", "opencode", "initialise"))',
    )
    script.write_text(fake, encoding="utf-8")
    # La CI Python ne contient pas forcément Maven/Java : vérifier spécifiquement
    # les deux vrais verdicts de permissions, pas les autres outils du smoke.
    smoke_test.main([])
    out = capsys.readouterr().out
    assert "échauffement de opencode restauré depuis" in out
    assert "✅ 'opencode --version' répond" in out
    assert "✅ refus appliqués par opencode (repo sans config)" in out
    assert "✅ refus maintenus malgré un opencode.json hostile" in out
    assert fumee["echecs"].read_text("utf-8") == "0"


def test_home_deja_chaud_n_est_pas_ecrase(fumee, capsys):
    """HOME persisté (volumes du run durci de production, build) : rien n'est
    réécrit — le marqueur utilisateur garde son contenu, pas d'écrasement."""
    home = fumee["home"]
    (home / ".local" / "share" / "opencode").mkdir(parents=True)
    marqueur = home / ".config" / "opencode"
    marqueur.mkdir(parents=True)
    (marqueur / "marqueur.txt").write_text("utilisateur", encoding="utf-8")
    (fumee["warm"] / ".config").mkdir()
    (fumee["warm"] / ".config" / "opencode").mkdir()
    (fumee["warm"] / ".config" / "opencode" / "marqueur.txt").write_text("archive", encoding="utf-8")
    rc, out = _sonde_smoke(fumee, capsys)
    assert rc == 0, out
    assert "échauffement de opencode restauré" not in out  # no-op : déjà chaud
    assert (marqueur / "marqueur.txt").read_text("utf-8") == "utilisateur"


def test_archive_absente_echec_ferme_mais_diagnostic_complet(fumee, capsys, monkeypatch):
    """Hors image (pas d'archive) : pas d'exception, échec fermé maintenu —
    mais le détail cite enfin le stderr du faux opencode (lot 94)."""
    monkeypatch.setenv("OPENCODE_WARM_HOME", str(fumee["warm"].parent / "sans-archive"))
    rc, out = _sonde_smoke(fumee, capsys)
    assert rc == 1
    assert "❌" in out and "non vérifiable" in out
    assert "a échoué (code 1)" in out
    assert "stderr : fatal: initialisation impossible" in out
    assert fumee["echecs"].read_text("utf-8") == "2"  # une par sonde


def test_opencode_casse_meme_chaud_reste_un_echec_ferme(fumee, capsys, monkeypatch):
    """Anti-contournement : la restauration n'est pas une porte de sortie — un
    opencode qui échoue même réchauffé fait échouer la sonde strict (lot 81)."""
    monkeypatch.setenv("FAUX94_ECHEC_CHAUD", "1")
    home = fumee["home"]
    (home / ".local" / "share" / "opencode").mkdir(parents=True)  # chaud : pas de restauration
    rc, out = _sonde_smoke(fumee, capsys)
    assert rc == 1
    assert "échauffement de opencode restauré" not in out
    assert "non vérifiable" in out
    assert "stderr : fatal: initialisation impossible" in out


def test_code_non_nul_cite_stderr_et_sortie(tmp_path, monkeypatch):
    """agent_permissions : un échec rapide (code != 0) ne perd plus ce que
    opencode a écrit — stderr ET sortie capturés en fichiers (lots 21/91),
    désormais relus aussi sur ce chemin (le lot 91 n'avait blindé le timeout)."""
    compteur = tmp_path / "appels"
    echecs = tmp_path / "echecs"
    compteur.write_text("0", encoding="utf-8")
    echecs.write_text("0", encoding="utf-8")
    script = tmp_path / "opencode"  # nom EXACT : résolution via shutil.which(PATH)
    script.write_text(FAUX94_CODE3, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # froid : sans effet ici
    resultats = verify_with_opencode(opencode_bin=str(script), timeout=1)
    assert len(resultats) == 2
    for label, ok, detail in resultats:
        assert ok is None, label
        assert "a échoué (code 3)" in detail
        assert "stderr : impossible d'installer le plugin ECC" in detail
        assert "sortie : {\"error\":\"plugin load failed\"}" in detail


def test_dockerfile_archive_et_restauration_en_place():
    """Le build archive le HOME chauffé (entre échauffement lot 91 et sonde
    strict, en USER root) et le smoke test restaure avant les sondes."""
    dockerfile = Path(__file__).resolve().parent.parent / "Dockerfile"
    if not dockerfile.is_file():  # image de test : le Dockerfile n'y est pas copié
        return
    texte = dockerfile.read_text("utf-8")
    echauffement = 'RUN python3 smoke_test.py --warmup "$OPENCODE_WARMUP_SECONDS"'
    archive = "RUN mkdir -p /opt/opencode-warm && cp -a /home/node/. /opt/opencode-warm/"
    sonde = texte.index("smoke_test.py --permissions")
    i_echauff, i_archive = texte.index(echauffement), texte.index(archive)
    assert i_echauff < i_archive < sonde  # archive entre échauffement et sonde
    # l'archive est faite en root : le contenu cp -a garde node:node, le dossier
    # /opt/opencode-warm appartient à root (l'agent la lit, ne l'altère pas)
    assert texte.index("USER root", i_echauff) < i_archive < texte.index("USER node", i_archive)
    import inspect

    import smoke_test

    source = inspect.getsource(smoke_test.run_permission_probe)
    assert "restore_warm_home()" in source
    assert source.index("restore_warm_home()") < source.index("verify_with_opencode()")

"""Navigation : accueil concis, documentation detaillee conservee et accessible."""
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent


def test_readme_reste_court_et_oriente_demarrage() -> None:
    readme = (RACINE / "README.md").read_text(encoding="utf-8")
    assert len(readme.splitlines()) < 120
    assert "GUIDE_COMPLET.md" in readme
    assert "make test" in readme
    assert "DRY_RUN=true" in readme
    assert "OMNIROUTE_IMAGE" in readme


def test_ancien_contenu_est_accessible_dans_guide() -> None:
    guide = (RACINE / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
    assert "## Démarrage rapide" in guide
    assert "## Configuration (`.env`)" in guide
    assert "## Lot 31" in guide
    assert "## Lot 50" in guide
    assert "## Sécurité" in guide
    assert len(guide.splitlines()) > 6000


def test_liens_locaux_du_readme_pointent_vers_des_fichiers() -> None:
    import re

    readme = (RACINE / "README.md").read_text(encoding="utf-8")
    fichiers = re.findall(r"\]\(([^)#]+)\)", readme)
    assert fichiers
    assert all((RACINE / fichier).is_file() for fichier in fichiers)

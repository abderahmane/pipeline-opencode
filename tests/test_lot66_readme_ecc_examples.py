"""Lot 66 — exemples `ECC_MODEL*` du README §Intégration ECC renseignés.

Fermeture de la NOTE résiduelle des audits post-lot 62/63 : la section
« Lot 31 — modèles IA dédiés aux actions ECC » du README exposait les cinq
exemples `ECC_MODEL*=` laissés VIDES, alors que le lot 62 a renseigné
`.env.example` avec des valeurs prêtes à l'emploi. Le bloc dotenv du README
reprend désormais EXACTEMENT les mêmes valeurs ; la sémantique de repli
(« variable vide ou absente = modèle historique de l'action ») reste
documentée deux fois : table « Modèles IA » (ligne `ECC_MODEL`) et puce
« Priorité par action ». Aucun comportement ne change : `config.py` lit
`os.environ.get("ECC_MODEL*", "").strip() or None` — un exemple rempli dans
la doc n'est pas un défaut posé dans le code.

Contrats verrouillés ici (falsifiables) :
1. la section « Lot 31 » existe et son bloc dotenv renseigne les 5 variables
   (aucune valeur vide — la régression « exemples vides » est impossible) ;
2. les valeurs sont EXACTEMENT celles de `.env.example`, variable par variable ;
3. le mapping du lot 62 est verrouillé (3 × deepseek pour le général, la
   sécurité et /build-fix ; 2 × glm pour la relecture et le message de commit) ;
4. la sémantique de repli reste documentée (table + puce priorité) ;
5. les défauts CODE sont inchangés (`config.py`) et `.env.example` n'est pas
   retouché par le lot (lignes ECC identifiables à l'octet) ;
6. le bloc contient exactement 5 affectations (aucune variable `ECC_`
   ajoutée ou retirée en douceur) ;
7. LOTS.md ligne 66 fidèle (titre, suite falsifiable, ancre README « Lot 31 »).

README.md est désormais lu à la racine par la suite : contrat image lot 54
étendu en conséquence (COPY dédié, _REQUIS à 6 entrées, justification « jamais
lu à la racine » retirée car devenue fausse, exclusion du dockerignore de test
levée). Les tests tournent en USER node depuis /app : le fichier doit donc
entrer dans l'image de test, exactement comme LOTS.md au lot 65.
"""
from __future__ import annotations

import re
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
README = (RACINE / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
ENV_EX = (RACINE / ".env.example").read_text(encoding="utf-8")
CONFIG = (RACINE / "opencode_pipeline" / "config.py").read_text(encoding="utf-8")
LOTS = (RACINE / "LOTS.md").read_text(encoding="utf-8")

TITRE_LOT31 = "## Lot 31 — modèles IA dédiés aux actions ECC"
DEEPSEEK = "opencode/deepseek-v4.1-flash-free"
GLM = "opencode/glm-5.3-flash-free"
VARS = (
    "ECC_MODEL", "ECC_MODEL_SECURITY", "ECC_MODEL_REVIEW",
    "ECC_MODEL_COMMIT_MESSAGE", "ECC_MODEL_BUILD_FIX",
)
MAPPING_LOT62 = {
    "ECC_MODEL": DEEPSEEK,
    "ECC_MODEL_SECURITY": DEEPSEEK,
    "ECC_MODEL_BUILD_FIX": DEEPSEEK,
    "ECC_MODEL_REVIEW": GLM,
    "ECC_MODEL_COMMIT_MESSAGE": GLM,
}


def _bloc_ecc() -> str:
    """Le bloc dotenv de la section « Lot 31 » (première clôture après le titre)."""
    i = README.index(TITRE_LOT31)
    j = README.index("```dotenv", i)
    k = README.index("```", j + len("```dotenv"))
    return README[j + len("```dotenv"):k]


def _affectations(bloc: str) -> dict[str, str]:
    """Variables -> valeurs d'un bloc dotenv (commentaires de fin de ligne retirés)."""
    out: dict[str, str] = {}
    for brute in bloc.splitlines():
        s = brute.strip()
        if not s or s.startswith("#"):
            continue
        var, _, val = s.partition("=")
        out[var.strip()] = val.split("#", 1)[0].strip()
    return out


def _valeur_env_example(var: str) -> str | None:
    m = re.search(rf"^{var}=([^#\n]+)$", ENV_EX, re.MULTILINE)
    return m.group(1).strip() if m else None


# --------------------------------------------------------------- contrats
def test_section_lot31_presente_avec_bloc_dotenv() -> None:
    """Le §Lot 31 existe et son bloc dotenv contient des affectations."""
    assert TITRE_LOT31 in README, "section « Lot 31 » absente du README"
    bloc = _bloc_ecc()
    affect = _affectations(bloc)
    assert affect, "bloc dotenv du §Lot 31 vide ou sans affectation"


def test_exemples_ecc_tous_renseignes() -> None:
    """Contrat central du lot 66 : aucune des 5 variables n'est vide dans
    l'exemple du README (régression « exemples vides » impossible)."""
    affect = _affectations(_bloc_ecc())
    for var in VARS:
        assert var in affect, f"{var} absente du bloc d'exemple du README"
        assert affect[var], f"{var} laissée vide dans l'exemple du README (!)"


def test_valeurs_identiques_a_env_example() -> None:
    """Chaque valeur du README est EXACTEMENT celle de `.env.example`."""
    affect = _affectations(_bloc_ecc())
    for var in VARS:
        attendu = _valeur_env_example(var)
        assert attendu, f"{var} introuvable dans .env.example"
        assert affect[var] == attendu, (
            f"{var} : README={affect[var]!r} != .env.example={attendu!r}")


def test_mapping_lot62_verrouille() -> None:
    """Le mapping assumé au lot 62 est verrouillé : deepseek pour le modèle
    général, la sécurité et /build-fix ; glm pour la relecture et le message
    de commit (rapide et bon marché). Toute divergence devient un échec."""
    affect = _affectations(_bloc_ecc())
    for var, modele in MAPPING_LOT62.items():
        assert affect[var] == modele, (
            f"{var} : attendu {modele!r} (mapping lot 62), trouvé {affect[var]!r}")


def test_semantique_repli_documentee() -> None:
    """Le remplissage des exemples ne doit pas masquer le repli : la table
    « Modèles IA » documente « Vide : modèle historique » et la puce
    « Priorité par action » explique le repli vide/absent vers le modèle
    historique de l'action."""
    assert "Vide : modèle historique" in README, (
        "table « Modèles IA » : sémantique du vide non documentée")
    assert "vide ou absente retombe" in README, (
        "puce « Priorité par action » : repli vide/absent non documenté")
    assert "modèle historique de l'action" in README


def test_defauts_code_inchanges() -> None:
    """Un exemple rempli dans la doc n'est pas un défaut posé : `config.py`
    garde ses replis `"" .strip() or None` pour les 5 variables et le défaut
    `MODEL_BRANCHE` inchangé (contrat des lots 62/63)."""
    for var in VARS:
        attendu = f'os.environ.get("{var}", "").strip() or None'
        assert attendu in CONFIG, f"défaut code de {var} modifié (!)"
    assert 'os.environ.get("MODEL_BRANCHE", "glm-flash/glm-5.3-flash")' in CONFIG, (
        "défaut code MODEL_BRANCHE modifié (!)")


def test_env_example_inchange_par_le_lot() -> None:
    """Le lot 66 ne retouche PAS `.env.example` : les 5 lignes ECC y restent
    identiques à l'octet (source de vérité des valeurs)."""
    for var, modele in MAPPING_LOT62.items():
        ligne = f"{var}={modele}"
        assert ligne in ENV_EX, f"ligne .env.example altérée : {ligne!r}"


def test_bloc_exactement_5_affectations_ecc() -> None:
    """Le bloc d'exemple contient exactement les 5 variables ECC connues :
    aucune variable ajoutée en douceur, aucune retirée."""
    affect = _affectations(_bloc_ecc())
    assert set(affect) == set(VARS), (
        f"affectations inattendues : {sorted(set(affect) ^ set(VARS))}")


def test_lots_md_ligne_66_fidele() -> None:
    """La table LOTS documente le lot 66 (titre, suite falsifiable, valeurs,
    contrat image étendu, ancre README « Lot 31 »)."""
    l66 = [ligne for ligne in LOTS.splitlines() if ligne.startswith("| 66 |")]
    assert len(l66) == 1, f"ligne 66 absente ou dupliquée : {len(l66)}"
    for token in ("ECC_MODEL", "test_lot66_readme_ecc_examples.py",
                  "opencode/deepseek-v4.1-flash-free", "opencode/glm-5.3-flash-free",
                  "Lot 31", "_REQUIS"):
        assert token in l66[0], f"token absent de la ligne 66 : {token}"
    # Et les lignes précédentes ne sont pas dégradées :
    for n_lot, token in (("65", "cloudbuild.json"), ("62", "ECC_MODEL")):
        l_n = [ligne for ligne in LOTS.splitlines() if ligne.startswith(f"| {n_lot} |")]
        assert len(l_n) == 1 and token in l_n[0], f"ligne {n_lot} dégradée (!)"

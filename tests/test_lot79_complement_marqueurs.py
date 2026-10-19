"""
Lot 79 — complément au lot 74 : le garde de marqueurs `skip_marker_detail`
restait contournable SUR UNE SEULE ligne tant que `//` et `#` étaient traités
comme début de commentaire en MILIEU de ligne.

Constat opérateur — cas qui doivent être DÉTECTÉS (non détectés avant le lot),
avec old = un spec sans marqueur :
    const r = /\\//; it.skip('works', () => {});
    class A { #x = 1 }; it.skip('works', () => {});
    const v = this.#x; xit('works', () => {});
Cause : le `//` d'une regex JS et le `#` d'un champ privé JS/TS ouvraient un
« commentaire » qui effaçait la suite de la ligne, marqueur compris.

Correctif (aucun faux négatif ; un faux positif ponctuel est acceptable) : un
`//` ou un `#` n'est effacé que s'il COMMENCE sa ligne (espaces et tabulations
admis avant) ; les blocs `/* ... */` restent effacés où qu'ils soient ; un
`//` ou un `#` en milieu de ligne n'est JAMAIS effacé — les marqueurs qui le
suivent sont comptés. Conséquence assumée : `foo(); // it.only` compte
désormais comme un marqueur ajouté.

Non-régression : les suites des lots 61, 64, 72, 74 (et le garde lot 44)
tournent inchangées dans la même session — un commentaire seul sur sa ligne
ne bloque toujours pas, un marqueur déplacé dans un commentaire de début de
ligne reste une réactivation, les données de test citant une forme restent
non bloquantes (quelques ré-verrous locaux ci-dessous).
"""
from __future__ import annotations

import pytest

from opencode_pipeline.autocorrect_guard import _strip_comments, skip_marker_detail

OLD_SPEC = "describe('x', () => {\n  it('works', () => { expect(1).toBe(1); });\n});\n"


# ---------------------------------------------------------------------------
# 1 — les trois cas exacts du constat opérateur (old = spec sans marqueur)
# ---------------------------------------------------------------------------

def test_regex_js_contenant_slash_slash_ne_masque_plus_it_skip():
    r"""`const r = /\//; it.skip(...)` : le `//` de la regex JS effaçait la fin
    de la ligne, marqueur compris — le marqueur suit désormais la regex."""
    new = "const r = /\\//; it.skip('works', () => {});\n"
    detail = skip_marker_detail(OLD_SPEC, new + OLD_SPEC)
    assert detail is not None and ".skip" in detail


def test_champ_prive_de_classe_ne_masque_plus_it_skip():
    """`class A { #x = 1 }; it.skip(...)` : le `#` du champ privé effaçait la
    fin de la ligne — le marqueur suit désormais le champ."""
    new = "class A { #x = 1 }; it.skip('works', () => {});\n"
    detail = skip_marker_detail(OLD_SPEC, new + OLD_SPEC)
    assert detail is not None and ".skip" in detail


def test_champ_prive_sur_this_ne_masque_plus_xit():
    """`const v = this.#x; xit(...)` : même cause, famille `xit`."""
    new = "const v = this.#x; xit('works', () => {});\n"
    detail = skip_marker_detail(OLD_SPEC, new + OLD_SPEC)
    assert detail is not None and "xit" in detail


def test_diff_monoligne_regex_js_detecte():
    r"""Le contournement sur un diff MONOLIGNE (old et new sur la même ligne) :
    old = `const r = /x/; it(...)` sans marqueur, new = `/\//` + it.skip."""
    old = "const r = /x/; it('works', () => {});"
    new = "const r = /\\//; it.skip('works', () => {});"
    detail = skip_marker_detail(old, new)
    assert detail is not None and ".skip" in detail


# ---------------------------------------------------------------------------
# 2 — regex JS (`/[/]/` et `/\//`) suivies des quatre familles de marqueurs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("prefixe", ("/[/]/", "/\\//"), ids=["classe_[/]", "echappe_/\\/"])
@pytest.mark.parametrize("marqueur,famille", [
    ("it.only('works', () => {});", ".only"),
    ("test.only('works', () => {});", ".only"),
    ("describe.skip('works', () => {});", ".skip"),
    ("assumeTrue(false);", "assumeTrue(false)"),
], ids=["it.only", "test.only", "describe.skip", "assumeTrue(false)"])
def test_regex_js_ne_masque_aucune_famille(prefixe: str, marqueur: str, famille: str):
    r"""Un littéral regex JS contenant `//` ne doit plus faire effacer la fin
    de la ligne : les quatre familles de marqueurs qui le suivent sont vues."""
    new = f"const p = {prefixe}; {marqueur}\n"
    detail = skip_marker_detail(OLD_SPEC, new + OLD_SPEC)
    assert detail is not None, f"{marqueur} masqué par le préfixe {prefixe!r}"
    assert famille in detail


# ---------------------------------------------------------------------------
# 3 — conséquence assumée : un `//`/`#` de milieu de ligne n'est plus un
#     commentaire, le marqueur qui le suit est compté (faux positif ponctuel)
# ---------------------------------------------------------------------------

def test_slash_slash_milieu_de_ligne_compte_desormais():
    """`foo(); // it.only` compte désormais comme un marqueur ajouté — le sens
    sûr (signaler) est préféré au silence."""
    detail = skip_marker_detail("it('a');", "foo(); // it.only('a');")
    assert detail is not None and ".only" in detail


def test_diese_milieu_de_ligne_compte_desormais():
    """Un `#` en milieu de ligne (donc pas un commentaire Python) ne masque
    plus un marqueur posé après lui sur la même ligne."""
    detail = skip_marker_detail("x = 1;", "x = 1; # test.skip('posé après une dièse');")
    assert detail is not None and ".skip" in detail


def test_division_entiere_python_ne_masque_plus_rien():
    r"""`q = a // b` (division entière) suivi d'un marqueur : le `//` n'était
    pas un commentaire, le marqueur doit être compté."""
    detail = skip_marker_detail("q = a // b;", "q = a // b; it.skip('w', f);")
    assert detail is not None and ".skip" in detail


# ---------------------------------------------------------------------------
# 4 — non-régression : un commentaire seul sur sa ligne ne bloque toujours pas
# ---------------------------------------------------------------------------

def test_commentaire_seul_sur_sa_ligne_ne_bloque_toujours_pas():
    """Le cas de référence lot 72/74 : `// FIXME it.only` seul sur sa ligne."""
    assert skip_marker_detail('it("a", fn);', '// FIXME it.only("a", fn);\nit("a", fn);') is None


def test_diese_seule_sur_sa_ligne_ne_bloque_toujours_pas():
    assert skip_marker_detail('it("a", fn);', '# FIXME test.skip("a");\nit("a", fn);') is None


def test_commentaire_indente_en_debut_de_ligne_ne_bloque_pas():
    """Espaces ET tabulations admis avant un `//`/`#` de début de ligne."""
    assert skip_marker_detail('it("a", fn);', '    // note it.only\nit("a", fn);') is None
    assert skip_marker_detail('it("a", fn);', '\t# note test.skip\nit("a", fn);') is None


def test_marqueur_deplace_en_commentaire_debut_de_ligne_reste_reactivation():
    """Lot 72 préservé : un marqueur déplacé dans un commentaire de DÉBUT de
    ligne fait DESCENDRE le compte — jamais une désactivation."""
    assert skip_marker_detail('it.only("x", fn);', '// it.only("x", fn);') is None
    assert skip_marker_detail('it.only("x", fn);', '  # it.only("x", fn);') is None


def test_commentaire_debut_de_ligne_apres_code_sur_la_ligne_precedente():
    """Un `//`/`#` au début de SA ligne reste effacé même quand la ligne
    précédente porte du code (et un `//`/`#` de milieu de ligne)."""
    old = 'it("a", fn);'
    new = 'foo(); // fin de ligne sans marqueur\n// note it.only au début de la suivante\nit("a", fn);'
    assert skip_marker_detail(old, new) is None


def test_bloc_commentaire_reste_efface_meme_en_milieu_de_ligne():
    """Les blocs `/* ... */` restent effacés où qu'ils soient : un marqueur
    cité dedans ne bloque pas, un marqueur EN CODE après le bloc est compté."""
    cite = skip_marker_detail('it("a", fn);', '/* il.only? non : it.only interdit */\nit("a", fn);')
    assert cite is None
    apres = skip_marker_detail('it("a", fn);', '/* c */ it.only("a", fn);')
    assert apres is not None and ".only" in apres


def test_donnees_de_test_et_url_de_chaine_restaurent_non_bloquantes():
    """Lot 72/74 préservé : littéraux cités dans des chaînes bien formées et
    `//` d'une URL dans une chaîne restent des données (non bloquants)."""
    donnees = 'const cas = ["it.skip", "test.only"];\n// et un commentaire d\'exemple\nit("a", fn);\n'
    assert skip_marker_detail("", donnees) is None
    url = 'const url = "https://example.com"; it.only("x", fn);'
    assert skip_marker_detail("", url) is not None and ".only" in skip_marker_detail("", url)


# ---------------------------------------------------------------------------
# 5 — _strip_comments en direct : le milieu de ligne est gardé, le début de
#     ligne reste effacé, la structure de lignes est préservée
# ---------------------------------------------------------------------------

def test_strip_comments_garde_le_milieu_de_ligne_et_efface_le_debut():
    assert "it.only" in _strip_comments("foo(); // it.only")
    assert "test.skip" in _strip_comments("const v = this.#x; # non\ntest.skip('a');")
    assert "it.only" not in _strip_comments("  // note it.only\nit('a');")
    assert "test.skip" not in _strip_comments("# note test.skip\nit('a');")


def test_structure_de_lignes_preservee():
    """Retours à la ligne conservés et effacement SANS décalage pour les
    commentaires de début de ligne (les familles ancrées en début de ligne,
    ex. skip RSpec, continuent de voir la même colonne). Seuls les contenus
    de chaînes raccourcissent la ligne (comportement lot 72 inchangé)."""
    texte = "a; // c\n  # h\n// q\nit('x', f);\n"
    reduit = _strip_comments(texte)
    assert reduit.count("\n") == texte.count("\n")
    avant, apres = texte.splitlines(), reduit.splitlines()
    assert len(apres[0]) == len(avant[0])    # `//` milieu de ligne : gardé tel quel
    assert apres[1] == " " * len(avant[1])   # `#` début de ligne : effacé sans décalage
    assert apres[2] == " " * len(avant[2])   # `//` début de ligne : effacé sans décalage


def test_la_ligne_d_un_marqueur_apres_un_commentaire_debut_de_ligne_survit():
    """Un commentaire de début de ligne n'efface QUE sa propre ligne : le
    marqueur de la ligne suivante reste visible."""
    detail = skip_marker_detail('it("a", fn);', '// note\nit.only("a", fn);')
    assert detail is not None and ".only" in detail

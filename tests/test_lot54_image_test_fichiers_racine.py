"""Lot 54 — fichiers racine requis par la suite dans l'image de test.

Après le lot 52, `make test` collectait enfin (vérificateurs scripts/ dans
l'image) mais 8 tests échouaient encore : la suite lit depuis /app des
fichiers RACINE absents de l'image — la boucle `_EXAMPLES` de test_env_drift
et le catalogue de check_env (lot 34) et la famille 10 (lot 50) lisent les
trois `.env*.example`, et test_lot44 lit la matrice des menaces
`SECURITE_ADVERSARIALE.md`. Reproduction locale du contenu de /app (image de
prod + COPY du Dockerfile.test) : les 8 mêmes échecs, puis 1842/1842 avec les
quatre fichiers — le correctif est copié par Dockerfile.test et le contexte
de build ré-inclut `.env.agent.example` / `.env.logs.example`. Lots 65/66 :
LOTS.md puis README.md rejoignent le catalogue à mesure que la suite les lit
à la racine (test_lot65_cloudbuild_json.py, test_lot66_readme_ecc_examples.py).
Lot 93 : après 12 échecs de `make test` — des fichiers exigés par la suite
absents de /app — .gitignore, AGENTS.md et GUIDE_EXPLOITATION.md rejoignent
le catalogue à leur tour : leurs justifications « jamais lu à la racine »
étaient devenues fausses (test_lot81 lit .gitignore ; test_lot85 lit AGENTS.md
dans sa garde PKG-02 et GUIDE_EXPLOITATION.md dans son contrat DOC), et tout
scripts/ entre dans l'image de test (voir tests/test_lot93_image_test_completude.py).

Contrats verrouillés ici :
1. chaque fichier racine REQUIS existe dans le dépôt, entre dans le contexte
   de build de test (dockerignore) et est copié par Dockerfile.test avant le
   `chown` (les tests tournent en USER node) ;
2. aucun COPY de l'image de test n'embarque un vrai `.env` (secret) — seuls
   les `*.example`, à valeurs factices (scan anti-secret), sont admis ;
3. les sources Python/JS scannées par test_env_drift viennent de l'image de
   prod (main.py, debug_task.py, watchdog.py, smoke_test.py, log-viewer.js) ;
4. anti-dérive : toute chaîne citée par tests/ qui correspond à un fichier
   racine existant doit être couverte par l'image (prod ou test) ou figurer
   avec justification dans _CITATIONS_SANS_LECTURE — sinon échec, décision
   consciente exigée (copier le fichier ou justifier la citation).
"""
from __future__ import annotations

import ast
import fnmatch
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_DOCKERFILE_TEST = _ROOT / "Dockerfile.test"
_DOCKERIGNORE_TEST = _ROOT / "Dockerfile.test.dockerignore"
_DOCKERFILE_PROD = _ROOT / "Dockerfile"

# Fichiers racine que la suite pytest lit depuis la racine de /app.
# Lot 65 : LOTS.md rejoint le catalogue (lu par test_lot65_cloudbuild_json.py) —
# le garde anti-dérive exige sa présence dans l'image de test dès la lecture.
# Lot 66 : README.md rejoint le catalogue (lu par
# test_lot66_readme_ecc_examples.py, exemples ECC_MODEL* du §Lot 31) — sa
# justification « jamais lu à la racine » est retirée (devenue fausse) et son
# exclusion du dockerignore de test est levée.
_REQUIS = (
    ".env.example", ".env.agent.example", ".env.logs.example",
    "SECURITE_ADVERSARIALE.md", "LOTS.md", "README.md", "GUIDE_COMPLET.md", "FORGES.md",
    # Lot 93 : lus à la racine de /app par la suite (test_lot81 pour
    # .gitignore ; garde PKG-02 et contrat DOC de test_lot85 pour AGENTS.md
    # et GUIDE_EXPLOITATION.md) — les 12 échecs de make test, état lot 92.
    ".gitignore", "AGENTS.md", "GUIDE_EXPLOITATION.md",
    # Overlay facultatif OmniRoute lu par tests/test_omniroute_compose.py.
    "docker-compose.omniroute.yml",
)

# Sources scannées par test_env_drift (_PY_SOURCES/_JS_SOURCES) : fournies par
# l'image de PROD (COPY après `WORKDIR /app`), pas par le Dockerfile.test.
_SOURCES_SCAN_PROD = ("main.py", "debug_task.py", "watchdog.py", "smoke_test.py", "log-viewer.js")

# Citations de fichiers racine qui ne sont PAS des lectures à la racine du
# projet : fixtures créées dans des dépôts git temporaires, chemins dans des
# rapports AgentShield ou notes textuelles. Preuve : la suite entière est
# verte dans /app sans ces fichiers (reproduction hors docker, lot 54).
# Lot 93 : les entrées AGENTS.md, .gitignore et GUIDE_EXPLOITATION.md sont
# retirées — leurs justifications (« jamais lu à la racine du projet ») sont
# devenues fausses ; ces fichiers sont requis et copiés (catalogue _REQUIS).
_CITATIONS_SANS_LECTURE = {
    "pyproject.toml": "source unique de version (lot 85) lue par make version sur"
    " l'hôte ; le service n'a pas besoin de son propre numéro, l'image est la"
    " livraison",
    "CHANGELOG.md": "historique des versions (lot 85) pour le dépôt et la revue"
    " humaine ; jamais lu par le service",
    ".gitattributes": "règle de fins de ligne du checkout hôte ; citée par des fixtures"
    " Git temporaires, jamais lue par le service",
}

_SECRET_RE = re.compile(
    r"glpat-[a-zA-Z0-9_-]{10,}|AKIA[A-Z0-9]{12,}|sk-[a-zA-Z0-9]{20,}"
    r"|xox[baprs]-[a-zA-Z0-9-]{10,}|Bearer\s+[a-zA-Z0-9._-]{15,}"
)
_PLACEHOLDER = re.compile(r"^[xX.…*-]+$")


# --------------------------------------------------------------- utilitaires
def _copy_sources(dockerfile: Path, apres: str | None = None) -> list[str]:
    """Sources des instructions COPY d'un Dockerfile (destinée retirée).

    `apres` : ne considérer que les lignes suivant la première ligne égale à
    ce marqueur (ex. `WORKDIR /app` pour l'image de prod). Les lignes avec
    --from sont ignorées (aucune ici) ; la destinée est le dernier token s'il
    est « . », commence par « ./ » ou « / ».
    """
    lines = dockerfile.read_text(encoding="utf-8").splitlines()
    if apres is not None:
        for i, line in enumerate(lines):
            if line.strip() == apres:
                lines = lines[i + 1 :]
                break
        else:
            raise AssertionError(f"marqueur introuvable dans {dockerfile.name} : {apres}")
    sources: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#") or not stripped.upper().startswith("COPY"):
            continue
        tokens = stripped.split()[1:]
        if any(t.startswith("--") for t in tokens):
            continue
        if tokens and (tokens[-1] == "." or tokens[-1].startswith("./") or tokens[-1].startswith("/")):
            tokens = tokens[:-1]
        sources.extend(tokens)
    return sources


def _couvert(sources: list[str], rel: str) -> bool:
    for src in sources:
        if src.endswith("/"):
            if rel.startswith(src):
                return True
        elif fnmatch.fnmatch(rel, src):
            return True
    return False


def _contexte_test_inclus(rel: str) -> bool:
    """Dernier motif dockerignore gagnant, pour un fichier À LA RACINE du
    contexte (pas de dossier élagué en jeu ici : le simulateur du lot 52
    couvre déjà la subtilité scripts/*)."""
    decision = True  # inclus par défaut (docker)
    for raw in _DOCKERIGNORE_TEST.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        neg = line.startswith("!")
        pattern = line.lstrip("!").lstrip("/")
        if fnmatch.fnmatch(rel, pattern):
            decision = neg
    return decision


def _chaines_tests() -> set[str]:
    """Toutes les constantes chaîne des modules de tests (AST, pas de regex)."""
    out: set[str] = set()
    for fichier in sorted((_ROOT / "tests").glob("*.py")):
        tree = ast.parse(fichier.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                out.add(node.value)
    return out


def _sans_secret_reel(path: Path) -> bool:
    for m in _SECRET_RE.finditer(path.read_text(encoding="utf-8")):
        corps = re.sub(r"^(glpat-|AKIA|sk-|xox[baprs]-|Bearer\s+)", "", m.group(0))
        corps = corps.replace(":", "")
        if corps and not _PLACEHOLDER.match(corps):
            return False
    return True


# ------------------------------------------------------------------ contrats
def test_fichiers_requis_existent_et_dans_contexte_de_test() -> None:
    """Chaque fichier requis existe dans le dépôt et entre dans le contexte de
    build de l'image de test (dockerignore, dernier motif gagnant)."""
    for name in _REQUIS:
        assert (_ROOT / name).is_file(), f"{name} absent du dépôt"
        assert _contexte_test_inclus(name), f"{name} exclu du contexte de test"
    # Et les vrais secrets restent dehors :
    for secret in (".env", ".env.agent", ".env.logs"):
        assert not _contexte_test_inclus(secret), f"{secret} doit rester hors contexte"


def test_dockerfile_test_copie_les_fichiers_requis_avant_chown() -> None:
    """Dockerfile.test copie explicitement les fichiers racine requis,
    avant le `RUN chown -R node:node /app` (tests exécutés en USER node)."""
    text = _DOCKERFILE_TEST.read_text(encoding="utf-8")
    line = "COPY .env.example .env.agent.example .env.logs.example SECURITE_ADVERSARIALE.md ./"
    assert line in text, "ligne COPY des fichiers racine requise dans Dockerfile.test"
    assert text.index(line) < text.index("RUN chown -R node:node /app")
    sources = _copy_sources(_DOCKERFILE_TEST)
    for name in _REQUIS:
        assert _couvert(sources, name), f"{name} non couvert par un COPY de Dockerfile.test"


def test_aucun_vrai_env_ni_secret_dans_l_image_de_test() -> None:
    """Aucun COPY de l'image de test n'embarque un `.env` réel : toute source
    `.env*` doit être un `*.example`, et les fichiers copiés ne contiennent
    que des valeurs factices (aucun jeton au format réel)."""
    for src in _copy_sources(_DOCKERFILE_TEST):
        if src.startswith(".env"):
            assert src.endswith(".example"), f"source .env non example dans l'image : {src}"
    for name in _REQUIS:
        assert _sans_secret_reel(_ROOT / name), f"secret au format réel dans {name}"


def test_sources_scannees_par_drift_fournies_par_image_prod() -> None:
    """main.py, debug_task.py, watchdog.py, smoke_test.py, log-viewer.js sont
    lus par test_env_drift (_PY_SOURCES/_JS_SOURCES) depuis la racine : ils
    viennent de l'image de PROD (COPY après WORKDIR /app)."""
    prod = _copy_sources(_DOCKERFILE_PROD, apres="WORKDIR /app")
    for name in _SOURCES_SCAN_PROD:
        assert _couvert(prod, name), f"{name} absent des COPY prod après WORKDIR /app"


def test_anti_derive_toute_citation_racine_est_couvert_ou_justifiee() -> None:
    """Garde anti-régression structurelle : si un test cite un fichier racine
    existant, ce fichier doit entrer dans une image (prod ou test) — sinon il
    doit figurer dans _CITATIONS_SANS_LECTURE avec justification. Un nouveau
    test qui lit un nouveau fichier racine fait donc ÉCHOUER ce contrat tant
    que le Dockerfile n'a pas été mis à jour (le bug du lot 54 ne peut plus
    revenir silencieusement)."""
    racine = {p.name for p in _ROOT.iterdir() if p.is_file()}
    couverts = _copy_sources(_DOCKERFILE_TEST) + _copy_sources(_DOCKERFILE_PROD, apres="WORKDIR /app")
    problemes: list[str] = []
    for cite in sorted(_chaines_tests() & racine):
        if _couvert(couverts, cite):
            continue
        if cite in _CITATIONS_SANS_LECTURE:
            continue
        problemes.append(cite)
    assert not problemes, (
        "fichiers racine cités par des tests mais absents des images et sans "
        "justification (copier dans Dockerfile.test ou justifier) : "
        + ", ".join(problemes)
    )
    # Hygiène inverse : une justification devenue caduque (fichier disparu du
    # dépôt ou désormais cité nulle part) doit être retirée. Conditionnée à
    # l'existence du fichier : dans l'image de test minimale, ces fichiers
    # racine sont absents par construction (c'est le but).
    cites = _chaines_tests() & racine
    for name in _CITATIONS_SANS_LECTURE:
        if (_ROOT / name).is_file():
            assert name in cites, f"justification caduque : {name} n'est plus cité par aucun test"


def _benchmarks_before_chown(dockerfile: str) -> bool:
    lines = [line.strip() for line in dockerfile.splitlines()]
    chown = lines.index('RUN chown -R node:node /app')
    return 'COPY benchmarks/ ./benchmarks/' in lines[:chown]


def test_benchmarks_in_test_image_only() -> None:
    assert (_ROOT / 'benchmarks/__init__.py').is_file()
    assert _benchmarks_before_chown(_DOCKERFILE_TEST.read_text(encoding='utf-8'))
    assert not any('benchmarks' in line for line in _DOCKERIGNORE_TEST.read_text().splitlines()
                   if not line.lstrip().startswith('#'))
    assert _contexte_test_inclus('benchmarks/__init__.py')
    assert 'benchmarks/' in (_ROOT / '.dockerignore').read_text().splitlines()
    assert not _couvert(_copy_sources(_DOCKERFILE_PROD), 'benchmarks/__init__.py')


def test_benchmarks_guard_rejects_missing_or_late_copy() -> None:
    source = _DOCKERFILE_TEST.read_text(encoding='utf-8')
    removed = source.replace('COPY benchmarks/ ./benchmarks/\n', '')
    assert not _benchmarks_before_chown(removed)
    assert not _benchmarks_before_chown(removed + '\nCOPY benchmarks/ ./benchmarks/\n')

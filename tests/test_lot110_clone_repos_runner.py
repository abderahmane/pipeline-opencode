"""Lot 110 — le job `pipeline` clone les repos dans data/ AVANT le précontrôle.

DÉFAUT (constat opérateur « Précontrôle (--check-config dans le réseau filtré) :
KO sur github ») : sur un runner GitHub neuf, ./data (monté sur /data) est VIDE
après le checkout — or le pipeline NE CLONE JAMAIS les repos lui-même (contrat
README : « il ne réécrit pas .git/config et ne reclone pas vos repos » ; au run,
repos absents = issue missing_repos, échec fermé). Le check CRITIQUE « Repos
présents dans DATA_DIR » de --check-config échoue donc TOUJOURS sur GitHub :
l'étape « Précontrôle » est rouge. Le commentaire d'origine du workflow (« Les
repos GitLab gérés sont clonés par le pipeline lui-même ») était une prémisse
fausse dormie depuis le lot 88, masquée par la sonde morte sur les gros corps
(lot 103, fermé au lot 108 : le run atteint à nouveau le précontrôle — et
révèle le défaut). Aggravant : sans mkdir préalable, docker aurait créé data/
en root:root au montage et le conteneur (USER node, uid 1000) n'aurait pu
RIEN écrire (sonde du check-config comprise).

Correctif (infrastructure du workflow, le pipeline reste INTACT) : une étape
« Clone les repos » AVANT le build et le précontrôle — le geste de l'opérateur
(il clone à la main dans ./data) exécuté par l'infrastructure de confiance,
avec le MÊME mécanisme que git_ops._git_auth_env : le token ne transite NI
dans l'URL NI dans argv — il vit dans PIPELINE_GIT_TOKEN (environnement du
process git) et n'atteint git que par un credential helper éphémère injecté
par GIT_CONFIG_* (les helpers existants sont vidés d'abord) ; mkdir -p data +
chown -R 1000:1000 alignent le dossier sur l'uid du conteneur ; déjà cloné =
ignoré (le pipeline ne reclone pas) ; un nom invalide ou un clone raté =
::error:: + exit 1 (échec fermé). GITLAB_REPOS est au format
« nom:type[:branche] » (config._parse_repos) : seule la partie avant « : »
nomme le dépôt à cloner.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from test_lot101_workflow_pipeline_env import _lire_workflow

REPO = Path(__file__).resolve().parent.parent
PIPELINE = REPO / ".github" / "workflows" / "pipeline.yml"
DOCKERFILE = REPO / "Dockerfile"
GUIDE = REPO / "GUIDE_EXPLOITATION.md"
README = REPO / "GUIDE_COMPLET.md"
LOTS = REPO / "LOTS.md"
ENV_DRIFT = REPO / "tests" / "test_env_drift.py"
GIT_OPS = REPO / "opencode_pipeline" / "git_ops.py"
PIPELINE_PY = REPO / "opencode_pipeline" / "pipeline.py"

FAUX_SUDO = """#!/bin/sh
printf '%s\n' "$*" >> "$FAUX_SUDO_JOURNAL"
exit 0
"""


def _lire(chemin: Path) -> str:
    return chemin.read_text(encoding="utf-8")


def _etapes() -> list[dict]:
    return _lire_workflow(PIPELINE)["jobs"]["pipeline"]["steps"]


def _etape(debut: str) -> dict:
    trouvées = [s for s in _etapes() if s.get("name", "").startswith(debut)]
    assert len(trouvées) == 1, f"étape « {debut}… » attendue UNE fois"
    return trouvées[0]


def _etape_clone() -> dict:
    return _etape("Clone les repos dans data/")


# --------------------------------------------- position et unicité de l'étape


def test_etape_clone_unique_avant_build_et_precontrole() -> None:
    """L'étape de clone existe UNE fois, après le checkout et l'auth opencode,
    et AVANT le build de l'image comme le précontrôle : un GITLAB_REPOS faux
    échoue en secondes au lieu de payer ~10-15 min de build, et le précontrôle
    trouve des repos."""
    étapes = _etapes()
    noms = [s.get("name", s.get("id", "?")) for s in étapes]
    clones = [n for n in noms if n.startswith("Clone les repos dans data/")]
    assert clones == ["Clone les repos dans data/ (le pipeline ne clone JAMAIS lui-même)"], clones
    idx = {n: i for i, n in enumerate(noms)}
    idx_clone = idx["Clone les repos dans data/ (le pipeline ne clone JAMAIS lui-même)"]
    assert idx["Checkout du dépôt du pipeline"] < idx_clone, "le clone suit le checkout"
    assert idx_clone < idx["Construit l'image durcie (opencode + ECC + agentshield épinglés)"], (
        "le clone précède le build (échec rapide sur un GITLAB_REPOS faux)"
    )
    assert idx_clone < idx["Précontrôle (--check-config dans le réseau filtré)"], (
        "le clone précède le précontrôle (sinon il ne sert ce précontrôle)"
    )


def test_garde_sonde_inchangement_etape_clone_conditionnee() -> None:
    """L'étape est conditionnée comme ses sœurs (todo != 'false') — un run sauté
    par la sonde ne clonera rien : le clone ne doit jamais payer un build ni un
    clone hors run réel."""
    étape = _etape_clone()
    sonde = _etape("Génère le .env")
    assert étape.get("if") == sonde.get("if") == "${{ steps.sonde.outputs.todo != 'false' }}", (
        "condition de l'étape de clone alignée sur les sœurs"
    )


# ------------------------------------------------- mécanisme du jeton (miroir)


def test_mecanisme_jeton_miroir_de_git_ops() -> None:
    """Le clone passe par le MÊME mécanisme que git_ops._git_auth_env : helpers
    existants vidés d'abord (VALUE_0 vide), helper éphémère scoping l'URL de
    l'installation, useHttpPath, pas de redirection, jamais d'invite interactive,
    limites bas débit — et le helper lit PIPELINE_GIT_TOKEN (jamais la valeur)."""
    texte = _etape_clone()["run"]
    attendus = (
        "GIT_TERMINAL_PROMPT=0",
        "GIT_HTTP_LOW_SPEED_LIMIT=1000",
        "GIT_HTTP_LOW_SPEED_TIME=30",
        "GIT_CONFIG_COUNT=4",
        'GIT_CONFIG_KEY_0="credential.helper"',
        'GIT_CONFIG_VALUE_0=""',
        'GIT_CONFIG_KEY_1="credential.${base}.helper"',
        'GIT_CONFIG_VALUE_1=\'!f() { echo username=oauth2; echo "password=${PIPELINE_GIT_TOKEN}"; }; f\'',
        'GIT_CONFIG_KEY_2="credential.useHttpPath"',
        'GIT_CONFIG_VALUE_2="true"',
        'GIT_CONFIG_KEY_3="http.followRedirects"',
        'GIT_CONFIG_VALUE_3="false"',
    )
    manquants = [m for m in attendus if m not in texte]
    assert not manquants, f"mécanisme _git_auth_env incomplet dans l'étape : {manquants}"
    source_git_ops = _lire(GIT_OPS)
    # git_ops reste le référent : oauth2 est le nom d'utilisateur par défaut (GitLab) ; seul Gitea/Forgejo
    # le remplace via PIPELINE_GIT_USERNAME, ce que l'étape de clone (GitLab uniquement) n'utilise pas.
    assert "PIPELINE_GIT_USERNAME:-oauth2" in source_git_ops, "git_ops doit rester le référent du mécanisme"
    assert "username=oauth2" in texte, "l'étape partage le helper de git_ops (oauth2 + token en env)"
    assert "git_ops._git_auth_env" in texte, "l'étape cite son référent (commentaire)"


def test_jeton_uniquement_dans_le_prefixe_pipeline_git_token() -> None:
    """Toute occurrence de $GITLAB_TOKEN dans l'étape est le préfixe
    PIPELINE_GIT_TOKEN="$GITLAB_TOKEN" (environnement du process git) — le
    token ne se trouve NI dans l'URL de clone NI dans un autre argv (son NOM
    seul peut figurer en prose d'erreur, sans sa valeur)."""
    texte = _etape_clone()["run"]
    lignes_token = [ligne.strip() for ligne in texte.splitlines() if "$GITLAB_TOKEN" in ligne]
    assert lignes_token == ['if ! PIPELINE_GIT_TOKEN="$GITLAB_TOKEN" git clone --quiet "$base/$nom.git" "data/$nom"; then'], (
        f"le secret ne doit n'apparaître QUE dans le préfixe du clone : {lignes_token}"
    )
    assert 'git clone --quiet "$base/$nom.git" "data/$nom"' in texte, (
        "l'URL de clone est construite sans aucun identifiant"
    )
    assert "$GITLAB_TOKEN@" not in texte and "${GITLAB_TOKEN}@" not in texte, (
        "pas de token collé dans une URL"
    )


# ------------------------------------------------ mkdir / chown / idempotence


def test_mkdir_avant_compose_et_chown_uid_conteneur() -> None:
    """mkdir -p data précède tout docker compose du job (docker créerait sinon
    data/ en root:root) et chown -R 1000:1000 aligne le dossier sur l'uid du
    conteneur (Dockerfile : USER node = uid 1000) — la sonde du check-config
    (mkstemp dans DATA_DIR) doit pouvoir écrire."""
    texte = _etape_clone()["run"]
    workflow = _lire(PIPELINE)
    assert "mkdir -p data" in texte, "data/ doit exister AVANT le montage compose"
    assert "sudo chown -R 1000:1000 data" in texte, "chown vers l'uid du conteneur attendu"
    dockerfile = _lire(DOCKERFILE)
    assert "USER node" in dockerfile, "le conteneur tourne comme node (uid 1000) — cf. Dockerfile"
    assert "uid 1000" in workflow, "le commentaire de l'étape nomme l'uid du conteneur"


def test_deja_clone_ignore_non_reclone() -> None:
    """Déjà cloné = ignoré (le pipeline ne reclone pas — même contrat que le
    geste opérateur « il ne reclone pas vos repos »)."""
    texte = _etape_clone()["run"]
    assert '[ -d "data/$nom/.git" ]' in texte, "garde de présence du clone attendue"
    assert "déjà cloné" in texte and "ne reclone pas" in texte, "message d'idempotence attendu"


def test_echec_ferme_nom_invalide_ou_clone_rate() -> None:
    """Un nom invalide ou un clone raté = ::error:: + exit 1 (échec fermé) :
    jamais un run dégradé — le précontrôle refuserait de toute façon."""
    texte = _etape_clone()["run"]
    assert texte.count("::error::") >= 3, "chaque cause d'échec nommée (::error::)"
    assert "echec=1" in texte, "compteur d'échec attendu"
    assert 'if [ "$echec" -ne 0 ]; then' in texte and "exit 1" in texte, "sortie en échec fermé"


def test_gardes_entree_et_nom() -> None:
    """Les entrées sont débarrassées de leurs extrémités (miroir du strip de
    config._parse_repos), les espaces INTERNES sont refusées (le quote() fin de
    repo_url est remplacé par un refus franc) et le nom est borné à
    [A-Za-z0-9._-] hors « . » et « .. » (traversée impossible)."""
    texte = _etape_clone()["run"]
    assert 'sed -e \'s/^[[:space:]]*//\' -e \'s/[[:space:]]*$//\'' in texte, "trim des extrémités"
    assert "*[[:space:]]*)" in texte, "refus franc des espaces internes"
    assert "*[!A-Za-z0-9._-]*|.|..)" in texte, "nom borné, « . » et « .. » refusés"
    assert 'nom="${entree%%:*}"' in texte, (
        "GITLAB_REPOS est « nom:type[:branche] » : seule la partie avant « : » nomme le dépôt"
    )


# ---------------------------------------------- prémisse corrigée et invariants


def test_commentaire_securite_corrige() -> None:
    """La prémisse fausse (« clonés par le pipeline lui-même ») est retirée du
    bloc SÉCURITÉ : il nomme désormais le clonage PAR LE WORKFLOW avant le
    précontrôle et rappelle le contrat du pipeline (ne clone jamais). Les
    citations de l'ancienne prémisse restent permises AILLEURS (le commentaire
    de l'étape raconte son histoire) — seule la phrase de promesse fausse doit
    avoir disparu."""
    texte = _lire(PIPELINE)
    assert "sont clonés par le" not in texte, "prémisse fausse à retirer"
    bloc = texte.split("# SÉCURITÉ :", 1)[1].split("\n\n", 1)[0]
    assert "pipeline lui-même" not in bloc, "le bloc SÉCURITÉ ne promet plus le clonage par le pipeline"
    assert "PAR LE WORKFLOW" in bloc and "lot 110" in bloc, "le nouveau récit est écrit"
    assert "ne clone JAMAIS" in bloc, "le contrat du pipeline est rappelé"


def test_invariant_code_ne_clone_jamais() -> None:
    """Non-régression du contrat pipeline : AUCUN « git clone » dans le code
    python, et le refus fail-close des repos manquants (missing_repos) reste en
    place — le clonage vit dans l'infrastructure du workflow, jamais dans le
    pipeline (il ne réécrit pas .git/config et ne reclone pas vos repos)."""
    for source in sorted((REPO / "opencode_pipeline").glob("*.py")):
        assert "git clone" not in _lire(source), f"{source.name} : le code ne doit pas cloner"
    assert '_blank_outcome("missing_repos")' in _lire(PIPELINE_PY), (
        "le refus fail-close des repos absents doit rester (échec fermé)"
    )


def test_env_drift_pipeline_git_token() -> None:
    """La garde de dérive enregistre PIPELINE_GIT_TOKEN comme variable
    TECHNIQUE (jamais un réglage opérateur) — pattern REPONSE_FICHIER lot 108."""
    texte = _lire(ENV_DRIFT)
    assert '"PIPELINE_GIT_TOKEN"' in texte, "entrée _TECHNICAL_VARS attendue"
    ligne = [entree for entree in texte.splitlines() if '"PIPELINE_GIT_TOKEN"' in entree][0]
    assert "lot 110" in ligne and "git_ops._git_auth_env" in ligne, "justification attendue"


# --------------------------------------------- exécutions réelles (pour de vrai)


def _env_runner_neuf(tmp: Path, data: Path) -> dict[str, str]:
    """L'environnement du précontrôle tel que le runner le produit : DATA_DIR
    monté sur data/ du checkout (VIDE), .env généré par le workflow (les
    valeurs ci-dessous), proxy ABSENT hors du réseau egress (neutralisation
    honnête : le check-config tourne ici HORS conteneur), token vide pour
    rester hors réseau (le check Token GitLab échoue court, sans appel)."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp / "home"),
        "TMPDIR": str(tmp),
        "DATA_DIR": str(data),
        "GITLAB_REPOS": "repo-demo:node",
        "GITLAB_TOKEN": "",
        "GITLAB_URL": "https://gitlab.com",
        "GITLAB_NAMESPACE": "groupe",
        "GITLAB_TASKS_PROJECT": "taches",
        "ALLOWED_AUTHORS": "bob",
        "MODEL_DEV": "modele-test",
        "MODEL_FIX": "modele-test",
        "GIT_DEFAULT_BRANCH": "main",
    }


def _repo_fixture(data: Path, nom: str = "repo-demo") -> None:
    """Le résultat du geste de clonage : un dépôt git à la racine de
    data/<nom>, avec refs/remotes/origin/<défaut> présente (aucun réseau :
    update-ref local — le check-config sans token vérifie en local)."""
    repo = data / nom
    repo.mkdir(parents=True)
    for cmd in (
        ["git", "init", "-q", "-b", "main", str(repo)],
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "--allow-empty", "-q", "-m", "amorce"],
        ["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", "HEAD"],
    ):
        subprocess.run(cmd, check=True, capture_output=True, timeout=30)


def test_precontrole_ko_runner_neuf_puis_vert_avec_repos(tmp_path: Path) -> None:
    """Le constat opérateur, exécuté POUR DE VRAI : --check-config sur l'env
    d'un runner neuf (data/ vide) → « ❌ Repos présents dans DATA_DIR » +
    refus critique (exit 1) ; puis le MÊME précontrôle avec le résultat du
    geste de clonage → la ligne passe verte : la SEULE chose qui manquait au
    runner, c'est le clone."""
    data = tmp_path / "data"
    data.mkdir()
    env = _env_runner_neuf(tmp_path, data)

    def check_config() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "main.py", "--check-config"], cwd=REPO, env=env,
            capture_output=True, text=True, timeout=180,
        )

    avant = check_config()
    assert avant.returncode == 1, "le précontrôle doit refuser (repos absents)"
    assert "❌ Repos présents dans DATA_DIR" in avant.stdout, avant.stdout
    assert "manquant(s) : ['repo-demo']" in avant.stdout, avant.stdout
    assert "Au moins un check CRITIQUE a échoué" in avant.stdout, avant.stdout

    _repo_fixture(data)
    apres = check_config()
    assert "✅ Repos présents dans DATA_DIR" in apres.stdout, apres.stdout
    assert "✅ Dépôt git 'repo-demo'" in apres.stdout, apres.stdout
    assert "Repos présents dans DATA_DIR — manquant" not in apres.stdout, apres.stdout


def test_etape_clone_executee_pour_de_vrai(tmp_path: Path) -> None:
    """L'étape de clone exécutée POUR DE VRAI (moule repro lot 103/108) : remotes
    git LOCAUX (aucun réseau), faux sudo journalisant (pattern faux docker
    lot 96), bash -e. Preuves : deux repos clonés (nom extrait avant « : »),
    chown appelé, second passage idempotent (« déjà cloné »), nom de traversée
    refusé sans rien créer hors data/, et — le clone ratant sur un URL morte —
    le jeton n'apparaît NULLE PART dans la sortie (ni URL, ni argv)."""
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    (fakebin / "sudo").write_text(FAUX_SUDO, encoding="utf-8")
    (fakebin / "sudo").chmod(0o755)
    journal = tmp_path / "sudo_journal.log"

    remote = tmp_path / "remote"
    for nom in ("repo-demo", "second-demo"):
        nu = remote / f"{nom}.git"
        nu.mkdir(parents=True)
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(nu)],
                       check=True, capture_output=True, timeout=30)
        amorce = tmp_path / f"amorce-{nom}"
        amorce.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(amorce)],
                       check=True, capture_output=True, timeout=30)
        subprocess.run(["git", "-C", str(amorce), "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "--allow-empty", "-q", "-m", "amorce"],
                       check=True, capture_output=True, timeout=30)
        subprocess.run(["git", "-C", str(amorce), "push", "-q", str(nu), "HEAD:refs/heads/main"],
                       check=True, capture_output=True, timeout=30)

    etape = _etape_clone()
    script = tmp_path / "etape_clone.sh"
    script.write_text(etape["run"], encoding="utf-8")

    def env_clone(repos: str, url: str) -> dict[str, str]:
        return {
            "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path),
            "GITLAB_URL": url,
            "GITLAB_NAMESPACE": "",
            "GITLAB_REPOS": repos,
            "GITLAB_TOKEN": "glpat-jeton-factice-de-preuve",
            "FAUX_SUDO_JOURNAL": str(journal),
        }

    # 1) Clonage réel de DEUX repos (nom extrait avant « : », branche ignorée).
    travail = tmp_path / "travail"
    travail.mkdir()
    ok = subprocess.run(["bash", "-e", str(script)], cwd=travail, env=env_clone(
        "repo-demo:node,second-demo:angular:develop", str(remote)
    ), capture_output=True, text=True, timeout=120)
    assert ok.returncode == 0, f"clone attendu vert : {ok.stdout}\n{ok.stderr}"
    for nom in ("repo-demo", "second-demo"):
        assert (travail / "data" / nom / ".git").is_dir(), f"{nom} doit être cloné"
    assert "chown -R 1000:1000 data" in journal.read_text(encoding="utf-8"), (
        "l'alignement d'uid doit être appelé"
    )
    assert "déjà cloné" not in ok.stdout, "premier passage : rien n'est déjà là"

    # 2) Second passage : déjà cloné = ignoré (pas de re-clone).
    encore = subprocess.run(["bash", "-e", str(script)], cwd=travail, env=env_clone(
        "repo-demo:node,second-demo:angular:develop", str(remote)
    ), capture_output=True, text=True, timeout=120)
    assert encore.returncode == 0
    assert encore.stdout.count("déjà cloné") == 2, encore.stdout

    # 3) Traversée refusée : « ../sneaky » → ::error:: + exit 1, RIEN hors data/.
    travail3 = tmp_path / "travail3"
    travail3.mkdir()
    rate = subprocess.run(["bash", "-e", str(script)], cwd=travail3, env=env_clone(
        "../sneaky", str(remote)
    ), capture_output=True, text=True, timeout=120)
    assert rate.returncode == 1, "nom invalide = échec fermé"
    assert "::error::Nom de repo invalide" in rate.stdout, rate.stdout
    assert not (tmp_path / "sneaky").exists() and not (travail3 / "sneaky").exists(), (
        "aucune traversée de chemin"
    )

    # 4) Chasse à la fuite : le clone rate (URL morte) — le jeton n'apparaît
    #    NULLE PART dans la sortie (il ne transite ni par l'URL ni par argv).
    travail4 = tmp_path / "travail4"
    travail4.mkdir()
    fuite = subprocess.run(["bash", "-e", str(script)], cwd=travail4, env=env_clone(
        "repo-demo", "https://gitlab.invalid"
    ), capture_output=True, text=True, timeout=120)
    assert fuite.returncode == 1, "clone impossible = échec fermé"
    assert "::error::Clone impossible" in fuite.stdout, fuite.stdout
    assert "glpat-jeton-factice-de-preuve" not in fuite.stdout + fuite.stderr, (
        "le jeton ne doit JAMAIS fuiter dans le log"
    )


# --------------------------------------------------------- chaîne documentaire


def test_chaine_documentaire() -> None:
    """README (section lot 110 avant « Différences »), LOTS.md (ligne 110) et
    GUIDE § 7 racontent le constat, le correctif et le geste — le GUIDE nomme
    la ligne exacte du précontrôle (« Repos présents dans DATA_DIR »)."""
    readme = _lire(README)
    assert "lot 110" in readme, "README : le lot 110 est raconté"
    assert readme.find("lot 110") < readme.find("## Différences par rapport à la version n8n"), (
        "la section lot 110 précède « Différences »"
    )
    lots = _lire(LOTS)
    assert "| 110 |" in lots, "LOTS.md : ligne 110 attendue"
    guide = _lire(GUIDE)
    assert "lot 110" in guide and "Repos présents dans DATA_DIR" in guide, (
        "GUIDE § 7 : le cas est documenté avec la ligne exacte du précontrôle"
    )

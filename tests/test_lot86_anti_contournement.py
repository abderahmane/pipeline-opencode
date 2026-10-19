"""Lot 86 — anti-contournement du scan de secrets et de la barrière de publication.

Trois constats de l'audit externe de l'état lot 85, chacun reproduit sur de VRAIS
dépôts git (même discipline que test_lot71/test_lot84) :

1. SEC-01 (élevé) : l'agent a accès en écriture à `.git/` — des refs
   `refs/replace/*` peuvent substituer un objet à un autre pour TOUTES les
   lectures git : les contrôles (diff, empreintes, extraction du scan) voient le
   FAUX pendant que le push transmet le VRAI ; `.git/info/grafts` et
   `.git/info/attributes` aveuglent ou substituent aussi. → GIT_NO_REPLACE_OBJECTS=1
   pour toutes les commandes git du pipeline ET pour gitleaks ; l'existence même
   de ces mécanismes bloque la publication (substitution_git_detectee, branchée
   dans evaluate_publication).
2. SEC-02 (moyen) : la config gitleaks par défaut (useDefault) ignore certaines
   EXTENSIONS (.png, .bin…) — un secret en clair dans `assets/logo.png` passait
   les deux passes. → l'extraction écrit des NOMS NEUTRES (b00001…), la
   correspondance vers les vrais chemins est conservée pour les notes.
3. SEC-03 (moyen) : un fichier publié non scanné (> 8 Mo, gitlink, illisible)
   n'était que TRACÉ (log) — un artefact de 9 Mo à octet nul passait hors du diff
   et hors du scan dir. → la publication est refusée, sauf exception explicite de
   l'OPÉRATEUR (STATE_DIR/.pipeline-scan-exceptions, hors de portée de l'agent).

gitleaks restant absent hors image de test, les passages gitleaks sont simulés
(commande `dir`/`--staged`), les extractions tournent sur du git réel — c'est là
que vivent les correctifs.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from opencode_pipeline import git_ops, publish_gate
from opencode_pipeline import secret_scan as ss
from opencode_pipeline.config import Config
from opencode_pipeline.git_ops import CmdResult, run, substitution_git_detectee

# ---------------------------------------------------------------------------
# Harnais git réel (même discipline que test_lot71/test_lot84)
# ---------------------------------------------------------------------------

def _git(path: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args} a échoué : {result.stderr}"
    return result.stdout.strip()


def _init_repo(path: Path, files: dict[str, str] | None = None, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", branch)
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("initial\n")
    for rel, content in (files or {}).items():
        cible = path / rel
        cible.parent.mkdir(parents=True, exist_ok=True)
        cible.write_text(content)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


def _stage_all(path: Path) -> None:
    subprocess.run(["git", "add", "-A"], cwd=path, check=True, capture_output=True)


def _config(tmp_path: Path, **surcharges) -> Config:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    cfg = Config(
        repos=[], data_dir=data,
        gitlab_token="fake", telegram_bot_token="fake", telegram_chat_id="1",
        namespace="ns", tasks_project="ns/taches",
    )
    for cle, valeur in surcharges.items():
        setattr(cfg, cle, valeur)
    return cfg


def _fake_gitleaks_only(monkeypatch, calls, staged_exit=0, dir_exit=0, dir_findings=None):
    """Commandes gitleaks simulées (rapport écrit), commandes GIT réelles."""
    real_run = git_ops.run

    def fake(cmd, cwd=None, **kwargs):
        if cmd and cmd[0] == ss.GITLEAKS_BIN:
            calls.append(cmd)
            if "--staged" in cmd:
                Path(cmd[cmd.index("--report-path") + 1]).write_text("[]", encoding="utf-8")
                return CmdResult(staged_exit, "", "")
            if cmd[1] == "dir":
                findings = json.dumps(dir_findings or [], ensure_ascii=False)
                Path(cmd[cmd.index("--report-path") + 1]).write_text(findings, encoding="utf-8")
                return CmdResult(dir_exit, "", "")
        return real_run(cmd, cwd=cwd, **kwargs)

    monkeypatch.setattr(ss, "run_cmd", fake)
    monkeypatch.setattr(ss.shutil, "which", lambda name: "/usr/local/bin/gitleaks")


def _pose_substitution_blob(repo: Path, chemin: str) -> str:
    """Remplace le blob indexé de `chemin` par un faux (refs/replace) — le scénario
    de l'audit : les lectures git voient le FAUX, le push transmet le VRAI."""
    listing = _git(repo, "ls-files", "-s", chemin)
    sha_reel = listing.split()[1]
    faux = repo / ".git" / "objet-faux"
    faux.write_text("FAUX\n")
    sha_faux = _git(repo, "hash-object", "-w", str(faux))
    _git(repo, "update-ref", f"refs/replace/{sha_reel}", sha_faux)
    return sha_reel


# ---------------------------------------------------------------------------
# SEC-01 — GIT_NO_REPLACE_OBJECTS + détecteur de substitution
# ---------------------------------------------------------------------------

def test_git_child_env_impose_no_replace_objects(monkeypatch):
    env = git_ops._git_child_env(["git", "status"], None)
    assert env is not None and env.get("GIT_NO_REPLACE_OBJECTS") == "1"
    assert env.get("GIT_CONFIG_VALUE_0") == "/dev/null"   # hooks toujours neutralisés
    fourni = git_ops._git_child_env(["git", "diff"], {"PATH": "/bin"})
    assert fourni.get("GIT_NO_REPLACE_OBJECTS") == "1"
    # PIPELINE_GIT_HOOKS=true : plus de réglages config, mais la variable reste
    monkeypatch.setenv("PIPELINE_GIT_HOOKS", "true")
    sans_hooks = git_ops._git_child_env(["git", "status"], {"PATH": "/bin"})
    assert sans_hooks.get("GIT_NO_REPLACE_OBJECTS") == "1"
    assert not any(k.startswith("GIT_CONFIG_KEY_") for k in sans_hooks)
    # commande non git : ni la variable, ni les réglages
    autre = git_ops._git_child_env(["npm", "test"], {"PATH": "/bin"})
    assert "GIT_NO_REPLACE_OBJECTS" not in autre and autre["PATH"] == "/bin"


def test_env_scan_gitleaks_no_replace_et_sans_secrets(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "jeton-secret")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    env = ss._env_scan()
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert "jeton-secret" not in json.dumps(env)   # untrusted_env reste en amont


def test_les_lectures_du_pipeline_voient_le_vrai_contenu_malgre_refs_replace(tmp_path):
    """Preuve du scénario d'audit : un git naïf lit le FAUX, le pipeline lit le VRAI."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "code.py").write_text("VRAI\n")
    _stage_all(repo)
    sha_reel = _pose_substitution_blob(repo, "code.py")
    # AVANT (sans la variable) : la substitution s'applique — la menace est réelle
    naif = subprocess.run(["git", "cat-file", "blob", sha_reel], cwd=repo,
                          capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert naif.stdout == "FAUX\n"
    # APRÈS (pipeline) : GIT_NO_REPLACE_OBJECTS=1 — le VRAI contenu
    resultat = run(["git", "cat-file", "blob", sha_reel], cwd=repo)
    assert resultat.stdout == "VRAI\n"


def test_substitution_git_detectee_refs_replace(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    assert substitution_git_detectee(repo) == []
    (repo / "code.py").write_text("VRAI\n")
    _stage_all(repo)
    sha_reel = _pose_substitution_blob(repo, "code.py")
    raisons = substitution_git_detectee(repo)
    assert len(raisons) == 1 and "refs/replace" in raisons[0] and sha_reel[:12] in raisons[0]


def test_substitution_git_detectee_grafts_et_attributes(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / ".git" / "info" / "grafts").write_text("0" * 40 + "\n")
    (repo / ".git" / "info" / "attributes").write_text("*.png binary\n")
    raisons = substitution_git_detectee(repo)
    assert len(raisons) == 2
    assert any(".git/info/grafts" in r for r in raisons)
    assert any(".git/info/attributes" in r for r in raisons)


def test_substitution_git_detectee_echec_ferme(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")

    def echec(cmd, cwd=None, **kwargs):
        return CmdResult(1, "", "simulé")

    monkeypatch.setattr(git_ops, "run", echec)
    raisons = substitution_git_detectee(repo)
    assert len(raisons) == 3
    assert all("refusée par précaution" in r for r in raisons)


def test_evaluate_publication_bloque_sur_refs_replace(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    baseline = _git(repo, "rev-parse", "HEAD^{tree}")
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "code.py").write_text("print('publication')\n")
    _stage_all(repo)
    _pose_substitution_blob(repo, "code.py")
    pub = publish_gate.evaluate_publication(
        _config(tmp_path), repo, "repo-demo", "feat_x", baseline,
        policy_active=True, tests_ok=True,
    )
    assert pub.blocked
    assert any("refs/replace" in r for r in pub.reasons)
    assert pub.report["controles"]["substitution_git"] == "bloquante"


def test_evaluate_publication_substitution_aucune_sur_depot_propre(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    baseline = _git(repo, "rev-parse", "HEAD^{tree}")
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "code.py").write_text("print('publication')\n")
    _stage_all(repo)
    pub = publish_gate.evaluate_publication(
        _config(tmp_path), repo, "repo-demo", "feat_x", baseline,
        policy_active=True, tests_ok=True,
    )
    assert not pub.blocked
    assert pub.report["controles"]["substitution_git"] == "aucune"
    assert not any("refs/replace" in r for r in pub.reasons)


# ---------------------------------------------------------------------------
# SEC-02 — noms neutres à l'extraction, cartographie, traduction des constats
# ---------------------------------------------------------------------------

def test_extraction_publication_ecrit_des_noms_neutres(tmp_path):
    """Un secret dans `assets/logo.png` : l'extraction ne porte PLUS le nom
    d'origine (la allowlist d'extensions de gitleaks ne peut plus le faire
    taire) ; la cartographie garde le lien vers le vrai chemin."""
    repo = _init_repo(tmp_path / "repo")
    brut = b"clef=AKIAEXAMPLE\x00binaire\n"
    (repo / "assets").mkdir()
    (repo / "assets" / "logo.png").write_bytes(brut)
    (repo / "code" / "app.ts").parent.mkdir()
    (repo / "code" / "app.ts").write_text("export const x = 1;\n")
    _stage_all(repo)
    dest = tmp_path / "extraction"
    mapping: dict[str, str] = {}
    sautes = ss.extract_publication_blobs(
        repo, ["assets/logo.png", "code/app.ts", "absent.txt"], dest, mapping)
    assert sautes == ["absent.txt"]
    extraits = sorted(p.name for p in dest.iterdir() if p.is_file())
    assert extraits == ["b00001", "b00002"]          # noms neutres, sans extension
    assert mapping == {"b00001": "assets/logo.png", "b00002": "code/app.ts"}
    assert (dest / "b00001").read_bytes() == brut    # octets exacts conservés
    assert (dest / "b00002").read_text() == "export const x = 1;\n"


def test_extraction_historique_noms_neutres_et_deux_versions(tmp_path):
    repo = _init_repo(tmp_path / "histo")
    _git(repo, "checkout", "-q", "-b", "travail")
    (repo / "f.txt").write_text("version un\n")
    _stage_all(repo)
    _git(repo, "commit", "-q", "-m", "v1")
    (repo / "f.txt").write_text("version deux\n")
    _stage_all(repo)
    _git(repo, "commit", "-q", "-m", "v2")
    dest = tmp_path / "historique"
    mapping: dict[str, str] = {}
    sautes, erreur = ss.extract_historique_blobs(repo, "main", dest, mapping)
    assert erreur is None and sautes == []
    contenus = {p.name: p.read_text() for p in dest.iterdir() if p.is_file()}
    assert sorted(contenus) == ["b00001", "b00002"]   # plus de suffixe de collision
    assert set(contenus.values()) == {"version un\n", "version deux\n"}
    assert mapping == {"b00001": "f.txt", "b00002": "f.txt"}


def test_traduire_chemins_relie_les_constats_aux_vrais_chemins():
    mapping = {"b00001": "assets/logo.png",
               "historique/b00001": "historique/f.txt"}
    findings = [
        {"RuleID": "a", "File": "b00001", "StartLine": 3},
        {"RuleID": "b", "File": "./b00001", "StartLine": 1},
        {"RuleID": "c", "File": "historique/b00001", "StartLine": 7},
        {"RuleID": "d", "File": "inconnu.bin", "StartLine": 9},
    ]
    traduits = ss._traduire_chemins(findings, mapping)
    assert traduits[0]["File"] == "assets/logo.png"
    assert traduits[1]["File"] == "assets/logo.png"
    assert traduits[2]["File"] == "historique/f.txt"
    assert traduits[3]["File"] == "inconnu.bin"       # inconnu : laissé tel quel
    assert ss._traduire_chemins(findings, {}) is findings


def test_scan_dir_note_cite_le_chemin_reel_pas_le_nom_neutre(tmp_path, monkeypatch):
    """Le constat gitleaks rapporte le nom neutre ; la note d'issue montre le
    vrai chemin publié (l'opérateur doit savoir QUOI nettoyer)."""
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "assets").mkdir()
    (repo / "assets" / "logo.png").write_bytes(b"jeton = AKIAEXAMPLE\n")
    _stage_all(repo)
    appels: list[list[str]] = []
    _fake_gitleaks_only(monkeypatch, appels, dir_findings=[
        {"RuleID": "aws-key", "Description": "AWS", "File": "b00001", "StartLine": 1},
    ])
    outcome = ss.scan_publication_bytes(repo, _config(tmp_path), "main", "repo-scan", blocking=True)
    assert outcome is not None and outcome.blocked and outcome.findings == 1
    assert "assets/logo.png:1" in outcome.note
    assert "b00001" not in outcome.note


# ---------------------------------------------------------------------------
# SEC-03 — un fichier publié non scanné refuse la publication
# ---------------------------------------------------------------------------

def test_scan_dir_bloque_sur_blob_trop_grand(tmp_path, monkeypatch):
    """Le scénario d'audit : un artefact > 8 Mo contenant un octet nul passait
    hors du diff (binaire) ET hors du scan dir (taille) — seulement loggé."""
    monkeypatch.setattr(ss, "_MAX_BLOB_BYTES", 50)
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "gros.bin").write_bytes(b"secret\x00" + b"x" * 100)
    _stage_all(repo)
    appels: list[list[str]] = []
    _fake_gitleaks_only(monkeypatch, appels)          # dir : aucun constat
    outcome = ss.scan_publication_bytes(repo, _config(tmp_path), "main", "repo-scan", blocking=True)
    assert outcome is not None and outcome.blocked is not None
    assert "1 fichier(s) publié(s) non scanné(s)" in outcome.blocked
    assert "`gros.bin`" in outcome.blocked
    assert "Rien n'a été poussé" in outcome.note
    assert ".pipeline-scan-exceptions" in outcome.note


def test_scan_dir_blob_historique_trop_grand_bloque_aussi(tmp_path, monkeypatch):
    """Un gros blob ajouté puis supprimé (uniquement dans l'historique poussé)."""
    monkeypatch.setattr(ss, "_MAX_BLOB_BYTES", 50)
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "travail")
    (repo / "artefact.bin").write_bytes(b"\x00" + b"y" * 100)
    _stage_all(repo)
    _git(repo, "commit", "-q", "-m", "ajout")
    (repo / "artefact.bin").unlink()
    _stage_all(repo)
    _git(repo, "commit", "-q", "-m", "retrait")
    appels: list[list[str]] = []
    _fake_gitleaks_only(monkeypatch, appels)
    outcome = ss.scan_publication_bytes(repo, _config(tmp_path), "main", "repo-scan", blocking=True)
    assert outcome is not None and outcome.blocked is not None
    assert "`historique/artefact.bin`" in outcome.blocked


def test_scan_dir_exception_operateur_tolere_le_non_scanne(tmp_path, monkeypatch):
    """Exception explicite de l'OPÉRATEUR : le chemin cité est toléré, le push
    repart ; l'agent ne peut pas poser cette exception (fichier hors du dépôt)."""
    monkeypatch.setattr(ss, "_MAX_BLOB_BYTES", 50)
    config = _config(tmp_path)
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "gros.bin").write_bytes(b"\x00" + b"z" * 100)
    _stage_all(repo)
    appels: list[list[str]] = []
    _fake_gitleaks_only(monkeypatch, appels)
    # sans exception : bloqué
    outcome = ss.scan_publication_bytes(repo, config, "main", "repo-scan", blocking=True)
    assert outcome is not None and outcome.blocked is not None
    # avec l'exception opérateur (le chemin tel que cité) : toléré
    exceptions = config.scan_exceptions_file
    exceptions.parent.mkdir(parents=True, exist_ok=True)
    exceptions.write_text("# gros fixtures de test, décision opérateur\ngros.bin\n", encoding="utf-8")
    assert ss.scan_publication_bytes(repo, config, "main", "repo-scan", blocking=True) is None


def test_scan_dir_non_bloquant_signale_sans_bloquer(tmp_path, monkeypatch):
    """SECRET_SCAN_BLOCKING=false : choix explicite de l'opérateur — signal sans
    blocage, mais la note dit que ces contenus n'ont PAS été analysés."""
    monkeypatch.setattr(ss, "_MAX_BLOB_BYTES", 50)
    config = _config(tmp_path, secret_scan_blocking=False)
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "gros.bin").write_bytes(b"\x00" + b"w" * 100)
    _stage_all(repo)
    appels: list[list[str]] = []
    _fake_gitleaks_only(monkeypatch, appels)
    outcome = ss.scan_publication_bytes(repo, config, "main", "repo-scan", blocking=False)
    assert outcome is not None and outcome.blocked is None
    assert "non scanné(s)" in outcome.note and "PAS été analysés" in outcome.note


def test_scan_dir_secret_et_non_scanne_les_deux_dans_la_note(tmp_path, monkeypatch):
    """Un constat de secret ET un fichier non scanné : la note porte les DEUX
    signaux, la raison de blocage aussi."""
    monkeypatch.setattr(ss, "_MAX_BLOB_BYTES", 50)
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "code.py").write_text("jeton = AKIAEXAMPLE\n")
    (repo / "gros.bin").write_bytes(b"\x00" + b"v" * 100)
    _stage_all(repo)
    appels: list[list[str]] = []
    _fake_gitleaks_only(monkeypatch, appels, dir_findings=[
        {"RuleID": "aws-key", "Description": "AWS", "File": "b00001", "StartLine": 1},
    ])
    outcome = ss.scan_publication_bytes(repo, _config(tmp_path), "main", "repo-scan", blocking=True)
    assert outcome is not None and outcome.blocked is not None
    assert "secret(s) détecté(s)" in outcome.blocked and "non scanné(s)" in outcome.blocked
    assert "code.py:1" in outcome.note and "gros.bin" in outcome.note


def test_scan_exceptions_ligne_par_ligne(tmp_path):
    config = _config(tmp_path)
    exceptions = config.scan_exceptions_file
    exceptions.parent.mkdir(parents=True, exist_ok=True)
    exceptions.write_text(
        "# commentaire\n"
        "assets/gros.bin\n"
        "\n"
        "assets/gros.bin\n"                 # doublon : dédupliqué
        "  historique/assets/gros.bin  \n"  # espaces : nettoyés
        "/absolu.bin\n"                     # absolu : ignoré
        "../evade.bin\n"                    # « .. » : ignoré
        "vide.après-commentaire # toléré\n",
        encoding="utf-8")
    assert ss.scan_exceptions(config) == [
        "assets/gros.bin", "historique/assets/gros.bin", "vide.après-commentaire",
    ]


def test_scan_exceptions_absent_ou_illisible_liste_vide(tmp_path):
    config = _config(tmp_path)
    assert config.scan_exceptions_file.name == ".pipeline-scan-exceptions"
    assert ss.scan_exceptions(config) == []            # absent
    config.scan_exceptions_file.mkdir()                # illisible (dossier)
    assert ss.scan_exceptions(config) == []


def test_existant_scan_staged_secrets_transmet_la_base_au_passage_dir(tmp_path, monkeypatch):
    """Garde de bout en bout : scan_staged_secrets (diff net) délègue au passage
    dir, qui bloque désormais aussi sur un fichier publié non scanné."""
    monkeypatch.setattr(ss, "_MAX_BLOB_BYTES", 50)
    config = _config(tmp_path, secret_scan_enabled=True)
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "gros.bin").write_bytes(b"\x00" + b"t" * 100)
    _stage_all(repo)
    appels: list[list[str]] = []
    _fake_gitleaks_only(monkeypatch, appels)
    outcome = ss.scan_staged_secrets(repo, config, base_branch="main")
    assert outcome is not None and outcome.blocked is not None
    assert "non scanné(s)" in outcome.blocked
    assert any(c[1] == "dir" for c in appels)

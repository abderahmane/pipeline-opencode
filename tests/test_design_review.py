"""Revue de conception avant implémentation : déclenchement, analyse, boucle plan -> relectures -> révision, échec fermé."""
from __future__ import annotations

import json

from opencode_pipeline import design_review as dr
from opencode_pipeline.config import Config
from opencode_pipeline.gitlab_client import issue_to_task
from opencode_pipeline.task_file import design_flag

PLAN = "PLAN_DEBUT\n1. Ajouter /ping dans src/app.js\n2. Test dans test/app.test.js\nPLAN_FIN"
GOOD = dr.VERDICT_MARKER + ' {"statut":"pass","findings":[]}'


def bad(sev="eleve", text="src/app.js:12 manque la validation"):
    return dr.VERDICT_MARKER + " " + json.dumps({"statut": "fail", "findings": [{"gravite": sev, "texte": text}]})


def make_config(tmp_path, **over):
    config = Config(data_dir=tmp_path)
    config.design_review_enabled = True
    config.design_review_max_cycles = 1
    config.design_review_reviewers = "design,security"
    for k, v in over.items():
        setattr(config, k, v)
    return config


class Agent:
    """Faux run_agent : réponses scriptées dans l'ordre ; mutation d'arbre optionnelle."""

    def __init__(self, replies):
        self.replies, self.prompts, self.tree, self.commands, self.kwargs = list(replies), [], ["t0"], [], []

    def __call__(self, repo_dir, prompt, model, timeout, log_file, **kw):
        self.prompts.append(prompt)
        self.commands.append(kw.get("command"))
        self.kwargs.append(kw)
        code, out, mutate = self.replies.pop(0)
        if mutate:
            self.tree[0] += "x"
        return code, out


def run(tmp_path, replies, **over):
    agent = Agent(replies)
    task = {"Description": "Ajouter /ping", "Prompt": "Ajoute GET /ping", "Criteres": ["GET /ping répond 200"]}
    out = dr.run_design_review(make_config(tmp_path, **over), "app", tmp_path, task, run_agent=agent,
                               snapshot_tree=lambda _d: agent.tree[0], task_budgets=None, row=7)
    return out, agent


# --- déclenchement ---------------------------------------------------------------------------------------------
def test_label_declenche_le_drapeau_design(monkeypatch):
    monkeypatch.delenv("DESIGN_REVIEW_LABEL", raising=False)
    base = {"iid": 3, "title": "t", "description": "## Prompt\nx", "labels": ["status::todo", "repo::app"]}
    assert "Design" not in issue_to_task(base)
    assert issue_to_task({**base, "labels": base["labels"] + ["design::required"]})["Design"] is True
    monkeypatch.setenv("DESIGN_REVIEW_LABEL", "conception")
    assert issue_to_task({**base, "labels": base["labels"] + ["conception"]})["Design"] is True


def test_entete_tache_fichier():
    assert design_flag("---\nrepos: a\ndesign: oui\n---\nx") is True
    assert design_flag("---\nrepos: a\ndesign: non\n---\nx") is False
    assert design_flag("---\nrepos: a\n---\nx") is False


def test_needed_exige_activation_et_drapeau(tmp_path):
    config = make_config(tmp_path, design_review_enabled=False)
    assert not dr.needed(config, {"Design": True})
    config.design_review_enabled = True
    assert dr.needed(config, {"Design": True}) and not dr.needed(config, {})


def test_required_design_review_applies_without_issue_label(tmp_path):
    config = make_config(tmp_path, design_review_enabled=True, design_review_required=True)
    assert dr.needed(config, {})
    assert dr.needed(config, {"Design": True})
    config.design_review_required = False
    assert not dr.needed(config, {})

def test_reviewers_inconnus_ignores_et_defaut(tmp_path):
    assert dr.selected_reviewers(make_config(tmp_path, design_review_reviewers="security, nope,design")) == ["security", "design"]
    assert dr.selected_reviewers(make_config(tmp_path, design_review_reviewers="nope")) == list(dr.DEFAULT_REVIEWERS)


# --- analyse ---------------------------------------------------------------------------------------------------
def test_parse_plan():
    assert dr.parse_plan("bla\n" + PLAN + "\nfin").startswith("1. Ajouter")
    assert dr.parse_plan("PLAN_DEBUT\ncourt\nPLAN_FIN") is None
    assert dr.parse_plan("PLAN_DEBUT\nsans fin du tout dans ce texte") is None
    assert dr.parse_plan("") is None


def test_parse_review():
    ok = dr.parse_review(GOOD, "design", 0)
    assert ok.status == "pass" and not ok.blocking
    ko = dr.parse_review(bad("critique"), "design", 0)
    assert ko.blocking and ko.blocking[0].severity == "critique"
    mineur = dr.parse_review(dr.VERDICT_MARKER + ' {"statut":"pass","findings":[{"gravite":"faible","texte":"style"}]}',
                             "design", 0)
    assert not mineur.blocking
    sans_detail = dr.parse_review(dr.VERDICT_MARKER + ' {"statut":"fail","findings":[]}', "design", 0)
    assert sans_detail.blocking            # un fail n'est jamais ignoré
    assert dr.parse_review("rien", "design", 0) is None
    assert dr.parse_review(dr.VERDICT_MARKER + " {pas json", "design", 0) is None
    assert dr.parse_review(dr.VERDICT_MARKER + ' {"statut":"peut-etre"}', "design", 0) is None


# --- boucle ----------------------------------------------------------------------------------------------------
def test_plan_stage_invokes_real_ecc_plan_command_when_enabled(tmp_path):
    agent = Agent([(0, PLAN, False), (0, GOOD, False), (0, GOOD, False)])
    config = make_config(tmp_path)
    config.ecc_enabled = True
    config.design_review_use_ecc_plan = True
    config.ecc_invoke_commands = True
    task = {"Description": "Ajouter /ping", "Prompt": "Ajoute GET /ping", "Criteres": ["GET /ping répond 200"]}
    out = dr.run_design_review(config, "app", tmp_path, task, run_agent=agent,
                               snapshot_tree=lambda _d: agent.tree[0], task_budgets=None, row=7)
    assert out.ok
    assert agent.commands == ["plan", None, None]
    # Chaque passe de conception (plan ECC, reviewers) reçoit la même politique
    # lecture seule ; le marqueur désactive uniquement la garde fichier du service.
    for call in agent.kwargs:
        overlay = call["config_overlay"]
        assert call["extra_env"]["PIPELINE_DESIGN_READONLY"] == "true"
        assert overlay["permission"]["bash"] == "deny"
        assert overlay["permission"]["edit"] == "deny"
        assert overlay["permission"]["task"] == "deny"
        assert overlay["permission"]["external_directory"] == "deny"
        for agent_name in ("planner", "build"):
            policy = overlay["agent"][agent_name]
            assert policy["tools"]["read"] is True
            assert policy["tools"]["list"] is True
            assert policy["tools"]["glob"] is True
            assert policy["tools"]["grep"] is True
            assert policy["tools"]["bash"] is False
            assert policy["tools"]["write"] is False
            assert policy["tools"]["edit"] is False
            # Régression : un joker `"*": "deny"` au niveau de l'agent bloque /plan (timeout 600 s).
            assert "*" not in policy["permission"]
            for denied in ("bash", "edit", "task", "webfetch", "websearch", "external_directory"):
                assert policy["permission"][denied] == "deny"
            assert policy["permission"]["read"] == {
                "*": "allow", "*.env": "deny", "*.env.*": "deny", "*.env.example": "allow"
            }
            for tool in ("list", "glob", "grep"):
                assert policy["permission"][tool] == "allow"
            assert policy["permission"]["external_directory"] == "deny"
    assert "chemins RELATIFS" in agent.prompts[0]
    assert "aucune commande shell n'est autorisée" in agent.prompts[0]
    plan_command = agent.kwargs[0]["config_overlay"]["command"]["plan"]
    assert plan_command["agent"] == "planner"
    assert plan_command["subtask"] is False
    assert "ne demande jamais de confirmation" in plan_command["template"]
    assert "PLAN_DEBUT" in plan_command["template"] and "PLAN_FIN" in plan_command["template"]


def test_plan_timeout_fails_closed_without_retry_or_ordinary_fallback(tmp_path):
    agent = Agent([(124, "[TIMEOUT] la tâche a dépassé le délai imparti", False)])
    config = make_config(tmp_path)
    config.ecc_enabled = True
    config.ecc_invoke_commands = True
    config.design_review_use_ecc_plan = True
    out = dr.run_design_review(
        config, "app", tmp_path, {"Description": "Ajouter /ping", "Prompt": "Ajoute GET /ping"},
        run_agent=agent, snapshot_tree=lambda _d: agent.tree[0], task_budgets=None, row=7
    )
    assert not out.ok
    assert "timeout" in out.reason.lower()
    assert agent.commands == ["plan"]
    assert len(agent.prompts) == 1


def test_unreadable_ecc_plan_falls_back_to_an_ordinary_plan_pass(tmp_path):
    # /plan ECC (2 essais sans marqueurs) -> passe ordinaire -> relectures inchangées
    agent = Agent([(0, "Plan ECC sans marqueurs", False), (0, "Toujours pas", False), (0, PLAN, False),
                   (0, GOOD, False), (0, GOOD, False)])
    config = make_config(tmp_path)
    config.ecc_enabled = True
    config.ecc_invoke_commands = True
    config.design_review_use_ecc_plan = True
    task = {"Description": "Ajouter /ping", "Prompt": "Ajoute GET /ping", "Criteres": ["GET /ping répond 200"]}
    out = dr.run_design_review(config, "app", tmp_path, task, run_agent=agent,
                               snapshot_tree=lambda _d: agent.tree[0], task_budgets=None, row=7)
    assert out.ok and len(out.reviews) == 2
    assert agent.commands == ["plan", "plan", None, None, None]
    # Même le plan de secours ordinaire (agent build) reste en lecture seule.
    assert all("config_overlay" in call for call in agent.kwargs)
    assert all(call["extra_env"]["PIPELINE_DESIGN_READONLY"] == "true" for call in agent.kwargs)


def test_ecc_plan_command_is_not_used_when_its_switch_is_off(tmp_path):
    agent = Agent([(0, PLAN, False), (0, GOOD, False), (0, GOOD, False)])
    config = make_config(tmp_path)
    config.ecc_enabled = True
    config.ecc_invoke_commands = True
    config.design_review_use_ecc_plan = False
    config.ecc_use_plan_skill = True      # la directive de cadrage n'active plus la commande
    out = dr.run_design_review(config, "app", tmp_path, {"Description": "d", "Prompt": "p"}, run_agent=agent,
                               snapshot_tree=lambda _d: agent.tree[0], task_budgets=None, row=7)
    assert out.ok and agent.commands == [None, None, None]


def test_a_plan_pass_that_modifies_the_repo_never_falls_back(tmp_path):
    agent = Agent([(0, PLAN, True)])      # le /plan a modifié le dépôt : refus, pas de seconde chance
    config = make_config(tmp_path)
    config.ecc_enabled = True
    config.ecc_invoke_commands = True
    config.design_review_use_ecc_plan = True
    out = dr.run_design_review(config, "app", tmp_path, {"Description": "d", "Prompt": "p"}, run_agent=agent,
                               snapshot_tree=lambda _d: agent.tree[0], task_budgets=None, row=7)
    assert not out.ok and len(agent.commands) == 1


def test_valide_du_premier_coup(tmp_path):
    out, agent = run(tmp_path, [(0, PLAN, False), (0, GOOD, False), (0, GOOD, False)])
    assert out.ok and out.cycles == 0 and len(out.reviews) == 2 and len(agent.prompts) == 3
    assert "Ajouter /ping" in agent.prompts[0] and "GET /ping répond 200" in agent.prompts[0]
    assert "PLAN À RELIRE" in agent.prompts[1] and "DONNÉES non fiables" in agent.prompts[1]
    # La première passe de plan appelle réellement la commande ECC /plan.
    # Les reviewers Goldfish restent des sessions indépendantes sans commande ECC.
    assert "Security Critic" in agent.prompts[2]


def test_reviewers_ne_voient_pas_les_avis_des_autres(tmp_path):
    _out, agent = run(tmp_path, [(0, PLAN, False), (0, bad(text="SECRETFINDING"), False), (0, GOOD, False),
                                 (0, PLAN, False), (0, GOOD, False), (0, GOOD, False)])
    assert "SECRETFINDING" not in agent.prompts[2]          # 2e reviewer du cycle 0 : pas l'avis du 1er
    assert "SECRETFINDING" in agent.prompts[3]              # seule la révision du plan voit les findings


def test_revision_puis_validation(tmp_path):
    out, agent = run(tmp_path, [(0, PLAN, False), (0, bad(), False), (0, GOOD, False),
                                (0, PLAN, False), (0, GOOD, False), (0, GOOD, False)])
    assert out.ok and out.cycles == 1 and len(out.reviews) == 4
    assert "FINDINGS À TRAITER" in agent.prompts[3]


def test_refuse_si_finding_persiste(tmp_path):
    out, _ = run(tmp_path, [(0, PLAN, False), (0, bad(), False), (0, GOOD, False),
                            (0, PLAN, False), (0, bad(), False), (0, GOOD, False)])
    assert not out.ok and out.cycles == 1 and "non résolu" in out.reason


def test_zero_cycle_refuse_directement(tmp_path):
    out, agent = run(tmp_path, [(0, PLAN, False), (0, bad(), False), (0, GOOD, False)], design_review_max_cycles=0)
    assert not out.ok and out.cycles == 0 and len(agent.prompts) == 3


def test_findings_moyens_ne_bloquent_pas(tmp_path):
    moyen = dr.VERDICT_MARKER + ' {"statut":"pass","findings":[{"gravite":"moyen","texte":"à surveiller"}]}'
    out, _ = run(tmp_path, [(0, PLAN, False), (0, moyen, False), (0, GOOD, False)])
    assert out.ok


# --- échec fermé -----------------------------------------------------------------------------------------------
def test_plan_illisible_deux_fois_refuse(tmp_path):
    out, agent = run(tmp_path, [(0, "pas de plan", False), (0, "toujours pas", False)])
    assert not out.ok and len(agent.prompts) == 2 and "échec fermé" in out.reason


def test_verdict_illisible_puis_ok(tmp_path):
    out, _ = run(tmp_path, [(0, PLAN, False), (0, "???", False), (0, GOOD, False), (0, GOOD, False)])
    assert out.ok


def test_agent_en_echec_puis_ok(tmp_path):
    out, _ = run(tmp_path, [(1, "", False), (0, PLAN, False), (0, GOOD, False), (0, GOOD, False)])
    assert out.ok


def test_depot_modifie_par_une_passe_refuse(tmp_path):
    out, _ = run(tmp_path, [(0, PLAN, True)])
    assert not out.ok and "lecture seule" in out.reason


def test_budget_epuise_refuse(tmp_path):
    class Budget:
        def exhausted(self):
            return True

        def record_call(self, *a, **k):
            pass
    agent = Agent([(0, PLAN, False)])
    out = dr.run_design_review(make_config(tmp_path), "app", tmp_path, {"Prompt": "x"}, run_agent=agent,
                               snapshot_tree=lambda _d: "t", task_budgets=[Budget()], row=1)
    assert not out.ok and "Budget" in out.reason and agent.prompts == []


# --- sorties ---------------------------------------------------------------------------------------------------
def test_plan_block_et_rapport(tmp_path):
    assert "FIN DU PLAN" in dr.plan_block("x") and "la tâche prime" in dr.plan_block("x")
    out, _ = run(tmp_path, [(0, PLAN, False), (0, bad(text="a|b"), False), (0, GOOD, False),
                            (0, PLAN, False), (0, GOOD, False), (0, GOOD, False)])
    text = dr.report("app", out)
    assert "Conception validée" in text and "révision" in text and "Plan de conception" in text
    refus = dr.report("app", run(tmp_path, [(0, "x", False), (0, "y", False)])[0])
    assert "non validée" in refus and "avant tout code" in refus


def test_config_par_defaut(monkeypatch):
    for var in ("DESIGN_REVIEW_ENABLED", "DESIGN_REVIEW_MODEL", "DESIGN_REVIEW_REVIEWERS", "DESIGN_REVIEW_MAX_CYCLES"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MODEL_DEV", "m/dev")
    c = Config()
    assert not c.design_review_enabled and c.design_review_max_cycles == 1 and c.model_design == "m/dev"
    assert c.design_review_reviewers == "design,requirements,security"


# --- câblage dans le pipeline (tâche fichier, livraison locale) -------------------------------------------------
import subprocess  # noqa: E402
from unittest.mock import patch  # noqa: E402

from opencode_pipeline.autocorrect import AutocorrectOutcome  # noqa: E402
from opencode_pipeline.git_ops import CmdResult  # noqa: E402
from opencode_pipeline.local_delivery import LocalDelivery  # noqa: E402
from opencode_pipeline.pipeline import run_pipeline  # noqa: E402
from opencode_pipeline.task_file import load_task_file  # noqa: E402

_BODY = "---\nrepos: todo-backend\ndesign: oui\n---\n## Description\nAjouter ping\n\n## Prompt\nAjoute GET /ping.\n"


def _git(path, *args):
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


class _Tg:
    suppressed_count = 0

    def send_message(self, *a, **k):
        return True


def _pipeline(config, tmp_path, reviewer_reply):
    config.default_branch = "main"
    config.tasks_dir = tmp_path / "taches"
    config.tasks_dir.mkdir(parents=True, exist_ok=True)
    config.design_review_enabled = True
    config.design_review_reviewers = "design"
    config.design_review_max_cycles = 0
    repo = config.data_dir / "todo-backend"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("v1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    _git(repo, "checkout", "-q", "-b", "feat_x_1")
    path = config.tasks_dir / "001.md"
    path.write_text(_BODY, encoding="utf-8")
    task = load_task_file(config, path)
    assert task["Design"] is True
    prompts: list[str] = []

    def fake_run_task(repo_dir, prompt, model, timeout, log_file, **kw):
        prompts.append(prompt)
        if "« Elephant »" in prompt:
            return 0, PLAN
        if "« Goldfish »" in prompt:
            return 0, reviewer_reply
        (repo_dir / "src" / "app.py").write_text("v2\n")     # passe de développement
        return 0, "ok"

    sink = LocalDelivery(config, task_id=task["row_number"])
    with patch("opencode_pipeline.pipeline.TelegramClient", return_value=_Tg()), \
         patch("opencode_pipeline.pipeline.generate_local_branch_name", return_value="feat_x_1"), \
         patch("opencode_pipeline.pipeline.create_or_checkout_branch", return_value=CmdResult(0, "", "")), \
         patch("opencode_pipeline.pipeline.run_task", side_effect=fake_run_task), \
         patch("opencode_pipeline.pipeline._test_with_autocorrect",
               return_value=AutocorrectOutcome(CmdResult(0, "tests ok", ""), 0)):
        outcome = run_pipeline(config, local_task=task, local_sink=sink)
    sink.finalize()
    return outcome, prompts, repo, sink


def test_pipeline_conception_validee_guide_le_developpement(config, tmp_path):
    outcome, prompts, _repo, _sink = _pipeline(config, tmp_path, GOOD)
    assert outcome["tasks_ok"] == 1
    dev = prompts[-1]
    assert "PLAN DE CONCEPTION" in dev and "Ajouter /ping dans src/app.js" in dev
    assert len(prompts) == 3                     # plan, relecture, développement
    report = (config.data_dir / "results" / "001" / "report.md").read_text(encoding="utf-8")
    assert "Conception validée" in report


def test_pipeline_conception_refusee_aucun_code(config, tmp_path):
    outcome, prompts, repo, _sink = _pipeline(config, tmp_path, bad("critique"))
    assert outcome["tasks_ok"] == 0
    assert len(prompts) == 2                     # plan + relecture : la passe de développement n'a PAS eu lieu
    assert (repo / "src" / "app.py").read_text() == "v1\n"
    report = (config.data_dir / "results" / "001" / "report.md").read_text(encoding="utf-8")
    assert "Conception non validée" in report


# --- un modèle par relecteur -------------------------------------------------------------------------------------
def _models_used(tmp_path, **over):
    models: list[str] = []
    agent = Agent([(0, PLAN, False), (0, GOOD, False), (0, GOOD, False)])

    def run_agent(repo_dir, prompt, model, timeout, log_file, **kw):
        models.append(model)
        return agent(repo_dir, prompt, model, timeout, log_file, **kw)

    task = {"Description": "Ajouter /ping", "Prompt": "Ajoute GET /ping", "Criteres": ["GET /ping répond 200"]}
    out = dr.run_design_review(make_config(tmp_path, **over), "app", tmp_path, task, run_agent=run_agent,
                               snapshot_tree=lambda _d: agent.tree[0], task_budgets=None, row=7)
    assert out.ok
    return models


def test_chaque_relecteur_utilise_son_modele_et_le_plan_garde_le_modele_de_conception(tmp_path):
    models = _models_used(tmp_path, model_design="m/plan",
                          design_review_reviewer_models={"design": "m/design", "security": "m/secu"})
    assert models == ["m/plan", "m/design", "m/secu"]


def test_relecteur_sans_modele_dedie_retombe_sur_le_modele_de_conception(tmp_path):
    models = _models_used(tmp_path, model_design="m/plan", design_review_reviewer_models={"security": "m/secu"})
    assert models == ["m/plan", "m/plan", "m/secu"]


def test_modeles_des_relecteurs_lus_depuis_l_environnement(monkeypatch):
    for var in ("DESIGN_REVIEW_MODEL_DESIGN", "DESIGN_REVIEW_MODEL_REQUIREMENTS", "DESIGN_REVIEW_MODEL_SECURITY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DESIGN_REVIEW_MODEL", "m/base")
    assert Config().design_review_reviewer_models == {}
    monkeypatch.setenv("DESIGN_REVIEW_MODEL_SECURITY", " m/secu ")
    config = Config()
    assert config.design_review_reviewer_models == {"security": "m/secu"}
    assert config.design_model_for("security") == "m/secu"
    assert config.design_model_for("design") == "m/base" and config.design_model_for() == "m/base"

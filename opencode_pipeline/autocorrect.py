"""Boucle de test + auto-correction du pipeline (extraite de pipeline.py, lot interne 48).

Le loop historique `_test_with_autocorrect` vit ici sous le nom `test_with_autocorrect` ;
`pipeline.py` délègue via un wrapper d'interface inchangée et fournit TROIS coutures à
l'appel (résolues dans SON espace de noms au moment de l'appel) :

- `run_tests`   : l'exécuteur de tests (pipeline ré-exporte `tests_runner.run_tests`) ;
- `run_agent`   : l'appel IA gardé (pipeline passe `_run_task_guarded`, qui annule tout
  commit/changement de branche fait par l'IA — garde lot 20) ;
- `snapshot_tree` : la photo d'arbre git (pipeline ré-exporte `autocorrect_guard.snapshot_tree`).

Ces coutures sont DES PARAMÈTRES OBLIGATOIRES (pas de repli silencieux) : le module est
utilisable seul en test avec des doublures explicites, et le comportement de production
est exactement celui d'avant l'extraction. Les autres dépendances sont appelées par leur
module (`budgets.*`, `resources.*`, `env_failure.*`, `ecc.*`, `run_logs.*`) : les patchs
de tests au niveau module continuent de fonctionner.

Décision `_write_test_log` (lot 48) : l'écriture du log complet des tests RESTE dans
`pipeline.py` — elle sert la note d'issue/la MR (chemin de reporting), pas la boucle de
correction, et trois tests existants épinglent ses patchs côté `pipeline` ; la déplacer
ne découplerait rien et ne ferait que déplacer des cibles de patch.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from . import (
    budgets,
    devmode,
    ecc,
    env_failure,
    env_flags,
    origin_runtime,
    resources,
    run_logs,
    tests_runner,
)
from .autocorrect_guard import ChangedTestFile, changed_test_files
from .config import Config
from .git_ops import CmdResult

logger = logging.getLogger(__name__)


EXIT_TIMEOUT = 124


def timeout_reason(result: CmdResult, timeout_sec: int) -> str | None:
    """Cause lisible si les tests ont été coupés par leur délai (code 124), sinon None.

    Un délai dépassé n'est pas un échec de test : c'est le plus souvent l'outil (Dart/Flutter, Karma,
    Maven) qui reste figé. Demander à l'IA de « corriger » du code n'y change rien, coûte jusqu'à
    TIMEOUT_DEV_SEC par tentative et risque de dégrader du code sain. Le défaut était connu : la boucle
    lançait une correction IA après chaque timeout. AUTOCORRECT_ON_TIMEOUT=true rétablit l'ancien
    comportement (par exemple si les tests de VOTRE projet bouclent réellement à l'infini)."""
    if result.ok or result.exit_code != EXIT_TIMEOUT:
        return None
    if env_flags.env_bool("AUTOCORRECT_ON_TIMEOUT", False):
        return None
    return (f"délai des tests dépassé ({timeout_sec} s, code 124) : outil de test probablement figé, "
            "pas d'auto-correction (AUTOCORRECT_ON_TIMEOUT=true pour corriger quand même)")


class AutocorrectOutcome(NamedTuple):
    """Résultat de la boucle de test + auto-correction.

    modified_tests : fichiers de test modifiés par l'IA DE CORRECTION (pas par la tâche
    elle-même), non vide seulement si les tests ont fini par passer. Ils ne bloquent PAS le
    push : _test_commit_push les signale sur l'issue et dans la MR.

    oom : cause lisible si les tests ont été tués faute de mémoire (None sinon). Dans ce cas,
    pas (ou plus) d'auto-correction : le code n'est pas en cause.

    env_failure (lot 37) : cause lisible d'une panne d'environnement (registre npm
    inaccessible, disque plein, sandbox Chromium, paquet npm manquant — un IMPORT RELATIF
    manquant reste un bug de code) — pas d'auto-correction non plus, pour ne pas faire
    « corriger » du code sain.

    stop_reason (lot 43) : raison d'un arrêt ANTICIPÉ de la boucle de correction —
    budgets.stale_correction_verdict (diff inchangé, répétition d'un même état d'échec)
    ou budget épuisé (budget de temps cumulé, budget IA d'une tâche liée). None : la
    boucle s'est terminée par ses bornes historiques (tests passés, nombre d'essais).
    """

    result: CmdResult
    attempts: int
    modified_tests: tuple[ChangedTestFile, ...] = ()
    oom: str | None = None
    env_failure: str | None = None
    stop_reason: str | None = None


def test_with_autocorrect(
    config: Config, repo_name: str, repo_dir: Path, repo_type: str | None,
    *, task_budgets: list[budgets.TaskBudget] | None = None,
    run_tests: Callable[[Path, str | None, int], CmdResult],
    run_agent: Callable[..., tuple[int, str]],
    snapshot_tree: Callable[[Path], str | None],
) -> AutocorrectOutcome:
    """Lance les tests ; s'ils échouent, renvoie l'erreur à l'IA (model_fix)
    pour qu'elle corrige, puis retente — jusqu'à test_fix_max_attempts fois OU
    jusqu'à épuisement du budget de temps cumulé test_fix_max_total_sec, selon
    ce qui arrive en premier.

    Lot 43 (budgets) : la boucle s'arrête AUSSI —
    - quand le budget IA de TOUTES les tâches liées au repo est épuisé
      (TASK_BUDGET_TOTAL_SEC ; continuer ne servirait qu'une tâche déjà hors budget) ;
    - dès qu'une correction est PROUVÉE stérile : aucun fichier modifié
      (« diff inchangé ») ou retour à un état d'échec déjà observé avec la même
      erreur (« répétition » — empreinte de l'erreur + empreinte de l'arbre git).
      Les diagnostics des tentatives (empreintes, arbres, durées, codes de
      sortie) restent dans les logs ; un état JAMAIS vu avec un diff non vide
      reste autorisé : on n'arrête que du prouvé, jamais du probable.

    Retourne AutocorrectOutcome(result, attempts, modified_tests) : result est le dernier CmdResult de test
    (succès ou échec final), attempts le nombre de tentatives de correction
    effectuées (0 si les tests sont passés du premier coup, si
    test_fix_max_attempts=0, ou si le budget de temps était déjà épuisé).

    Garde-fou : l'état du dépôt est photographié juste avant la PREMIÈRE correction ; si les
    tests finissent par passer, les fichiers de test modifiés depuis par l'IA de correction
    sont listés dans modified_tests (ceux écrits par la tâche elle-même ne comptent pas).

    Coutures (lot 48) : `run_tests`, `run_agent` (appel IA gardé, cf. lot 20) et
    `snapshot_tree` sont fournis par l'appelant — pipeline passe ses propres
    références, ce qui préserve les points de patch historiques des tests."""
    result = run_tests(repo_dir, repo_type, config.timeout_test_sec)
    attempt = 0
    env_failure_reason: str | None = None
    stop_reason: str | None = None
    started_at = time.monotonic()
    # Lot 1 (E) : échéance unique pour les corrections ET les revérifications.
    deadline = started_at + config.test_fix_max_total_sec
    before_fix_tree: str | None = None  # photo du dépôt juste avant la 1re correction
    # Lot 43 : états d'échec déjà observés (empreinte erreur, empreinte arbre)
    # et arbre du dépôt juste avant la correction courante.
    seen_states: list[tuple[str, str]] = []
    tree_before_fix: str | None = None

    if not result.ok and repo_type not in tests_runner.KNOWN_REPO_TYPES:
        # Rien à corriger dans le code : c'est la config qui est fausse. Inutile de lancer l'IA.
        logger.error("[autocorrect] %s : type de repo %r inconnu — pas d'auto-correction", repo_name, repo_type)
        return AutocorrectOutcome(result, 0)

    oom: str | None = None if result.ok else resources.memory_failure_reason(result)
    if oom:
        # Un test tué par le noyau (OOM) n'est pas un bug à corriger : l'IA « corrigerait » du code sain.
        logger.error("[autocorrect] %s : tests tués faute de mémoire (%s) — pas d'auto-correction", repo_name, oom)
        return AutocorrectOutcome(result, 0, (), oom)

    env = None if result.ok else env_failure.classify_env_failure(result)
    if env:
        # Lot 37 : panne d'environnement (registre npm, disque plein, sandbox Chromium,
        # paquet manquant — mais PAS un import relatif manquant, qui reste un bug de code).
        # L'IA « corrigerait » du code sain : mêmes raisons que pour l'OOM.
        logger.error("[autocorrect] %s : panne d'environnement (%s) — pas d'auto-correction", repo_name, env.reason)
        return AutocorrectOutcome(result, 0, (), None, env.reason)

    timed_out = timeout_reason(result, config.timeout_test_sec)
    if timed_out:
        logger.error("[autocorrect] %s : %s", repo_name, timed_out)
        return AutocorrectOutcome(result, 0, (), None, timed_out)

    # /build-fix d'ECC (node/angular) si activé ; None : prompt de correction maison.
    fix_command = ecc.build_fix_command(config, repo_type)
    # Lot 31 : modèle de la boucle de correction — ECC_MODEL_BUILD_FIX ou ECC_MODEL
    # si posés, sinon MODEL_FIX (comportement historique).
    fix_model = ecc.ecc_model_for(config, "build_fix")
    while not result.ok and attempt < config.test_fix_max_attempts:
        elapsed = time.monotonic() - started_at
        if elapsed >= config.test_fix_max_total_sec:
            stop_reason = budgets.STOP_TIME_BUDGET
            logger.warning(
                "[autocorrect] %s : budget de temps cumulé épuisé (%.0fs/%ds) après %d tentative(s) "
                "— abandon même s'il restait des essais disponibles",
                repo_name, elapsed, config.test_fix_max_total_sec, attempt,
            )
            break
        if task_budgets and all(b.exhausted() for b in task_budgets):
            stop_reason = budgets.STOP_TASK_BUDGET
            logger.warning(
                "[autocorrect] %s : budget IA de(s) tâche(s) épuisé (%s) — arrêt de la correction "
                "après %d tentative(s)",
                repo_name,
                ", ".join(f"#{b.row}: {b.exhausted_reason()}" for b in task_budgets), attempt,
            )
            break

        if attempt == 0:
            # Après la tâche, avant toute correction : les tests écrits par la tâche elle-même
            # (souvent demandés dans l'issue) ne seront pas signalés, seuls ceux de l'IA de correction.
            before_fix_tree = snapshot_tree(repo_dir)
            tree_before_fix = before_fix_tree
        else:
            tree_before_fix = snapshot_tree(repo_dir)
        error_excerpt = (result.stderr or result.stdout or "erreur inconnue").strip()[-3000:]
        if attempt == 0:
            # Lot 43 : l'état d'échec INITIAL compte dans les états déjà vus —
            # une correction qui y ramènerait le dépôt est une répétition.
            seen_states.append((budgets.fingerprint(error_excerpt), tree_before_fix or ""))
        attempt += 1
        logger.warning(
            "[autocorrect] %s : tests en échec — tentative de correction %d/%d avec le modèle %s "
            "(budget écoulé : %.0fs/%ds)",
            repo_name, attempt, config.test_fix_max_attempts, fix_model,
            elapsed, config.test_fix_max_total_sec,
        )
        fix_prompt = (
            "Les tests unitaires ont échoué avec l'erreur ci-dessous. Corrige "
            "UNIQUEMENT le code nécessaire pour que les tests passent, sans changer "
            "le comportement fonctionnel demandé initialement et sans modifier les "
            "fichiers de test eux-mêmes sauf si l'erreur vient clairement d'eux. Toute "
            "modification d'un fichier de test (ou de sa configuration) sera signalée sur "
            "l'issue et dans la merge request pour relecture humaine.\n\n"
            "Distinction importante : « Cannot find module 'paquet' » avec un NOM DE PAQUET "
            "(sans ./) signale une dépendance non installée — un problème d'environnement, à "
            "signaler, pas à corriger en modifiant le code ; « Cannot find module './fichier' "
            "» (IMPORT RELATIF) est un bug du code, à corriger.\n\n"
            f"--- ERREUR DES TESTS ---\n{error_excerpt}"
        )
        fix_log_file = run_logs.allocate_log(config.log_dir, f"fix_{repo_name}_{attempt}",
                                             repo=repo_name, phase="autocorrect")
        devmode.log_step("Correction IA %d/%d sur %s : commande ECC=%s, modèle=%s",
                         attempt, config.test_fix_max_attempts, repo_name, fix_command or "aucune (prompt maison)",
                         fix_model, log=logger)
        devmode.log_prompt(f"de correction {attempt}/{config.test_fix_max_attempts} ({repo_name})", fix_prompt,
                           log=logger)

        # Le temps déjà écoulé grignote le budget restant pour cette tentative :
        # on ne laisse jamais un seul essai dépasser ce qui reste du budget
        # cumulé, même si timeout_dev_sec est plus généreux.
        remaining_budget = max(1, int(deadline - time.monotonic()))
        attempt_timeout = min(config.timeout_dev_sec, remaining_budget)

        fix_kwargs = ecc.run_task_kwargs(config)
        if fix_command:
            fix_kwargs["command"] = fix_command   # /build-fix d'ECC ; fix_prompt devient ses arguments

        def _record_fix(duration: float, code: int, *, correction: bool = True) -> None:
            # Lot 43 : comptabilisation du coût observable de la correction —
            # chaque tâche liée au repo, et le registre du run.
            for b in task_budgets or []:
                b.record_call(duration, correction=correction)
            budgets.record_ai_call(
                budgets.ACTION_FIX, fix_model, duration, code,
                issue=(task_budgets[0].row if task_budgets else None), repo=repo_name,
            )

        fix_started = budgets.now()
        fix_exit_code, fix_output = origin_runtime.tagged("test", run_agent,
            repo_dir, fix_prompt, fix_model, attempt_timeout, fix_log_file, **fix_kwargs,
        )
        _record_fix(budgets.now() - fix_started, fix_exit_code)
        if fix_exit_code != 0 and fix_command:
            # Commande ECC indisponible ou en échec : on rejoue CETTE tentative avec le prompt
            # maison, dans ce qui reste du budget, et on n'y revient plus pour ce repo.
            logger.warning(
                "[autocorrect] %s : /%s a échoué (tentative %d) — repli sur le prompt de correction",
                repo_name, fix_command, attempt,
            )
            fix_command = None
            remaining_budget = int(deadline - time.monotonic())
            if remaining_budget > 0:
                fix_started = budgets.now()
                fix_exit_code, fix_output = origin_runtime.tagged("technical", run_agent,
                    repo_dir, fix_prompt, fix_model, min(config.timeout_dev_sec, remaining_budget),
                    run_logs.allocate_log(config.log_dir, f"fix_{repo_name}_{attempt}_repli",
                                          repo=repo_name, phase="autocorrect-fallback"),
                    **ecc.run_task_kwargs(config),
                )
                _record_fix(budgets.now() - fix_started, fix_exit_code, correction=False)
        if fix_exit_code != 0:
            logger.error(
                "[autocorrect] %s : la correction IA a elle-même échoué (tentative %d) : %s",
                repo_name, attempt, fix_output[-300:].strip(),
            )
            # On ne s'arrête pas pour autant : on relance les tests tels quels
            # (le code n'a peut-être pas bougé, mais le prochain essai peut réussir).

        # Lot 43 : photo APRÈS le passage de l'IA de correction — elle nourrit la
        # détection de stérilité (diff inchangé / retour à un état déjà vu).
        tree_after_fix = snapshot_tree(repo_dir)

        # Lot 1 (E) : la revérification compte dans le budget cumulé (au plus 1 s de dépassement).
        retest_timeout = max(1, min(config.timeout_test_sec, int(deadline - time.monotonic())))
        result = run_tests(repo_dir, repo_type, retest_timeout)
        if not result.ok:
            oom = resources.memory_failure_reason(result)
            if oom:
                logger.error(
                    "[autocorrect] %s : tests tués faute de mémoire après la tentative %d (%s) — arrêt",
                    repo_name, attempt, oom,
                )
                break
            timed_out = timeout_reason(result, retest_timeout)
            if timed_out:
                logger.error("[autocorrect] %s : %s — arrêt après la tentative %d", repo_name, timed_out, attempt)
                env_failure_reason = timed_out
                break
            env = env_failure.classify_env_failure(result)
            if env:
                # Lot 37 : la correction a introduit/perturbé un problème d'environnement
                # (ou l'environnement a changé) — continuer ne ferait que brûler le budget.
                logger.error(
                    "[autocorrect] %s : panne d'environnement après la tentative %d (%s) — arrêt",
                    repo_name, attempt, env.reason,
                )
                env_failure_reason = env.reason
                break
            # Lot 43 : détection de correction stérile — l'IA n'a rien changé
            # (« diff inchangé ») ou le dépôt est revenu à un état d'échec déjà
            # observé avec la même erreur (« répétition »).
            error_sha_after = budgets.fingerprint((result.stderr or result.stdout or "erreur inconnue").strip())
            verdict = budgets.stale_correction_verdict(
                seen_states, error_sha_after, tree_before_fix, tree_after_fix,
            )
            if verdict:
                stop_reason = verdict
                logger.warning(
                    "[autocorrect] %s : %s — arrêt de la boucle de correction après %d tentative(s) "
                    "(erreur=%s, arbre %s→%s)",
                    repo_name, budgets.stop_reason_label(verdict), attempt, error_sha_after,
                    (tree_before_fix or "?")[:12], (tree_after_fix or "?")[:12],
                )
                break
            if tree_after_fix is not None:
                seen_states.append((error_sha_after, tree_after_fix))
        if result.ok:
            logger.info(
                "[autocorrect] %s : tests corrigés avec succès après %d tentative(s) (%.0fs écoulées)",
                repo_name, attempt, time.monotonic() - started_at,
            )

    modified_tests: tuple[ChangedTestFile, ...] = ()
    if result.ok and before_fix_tree is not None:
        modified_tests = changed_test_files(repo_dir, before_fix_tree)
        if modified_tests:
            logger.warning(
                "[autocorrect] %s : l'IA de correction a modifié %d fichier(s) de test (%s) — push "
                "accepté, signalé sur l'issue et dans la MR",
                repo_name, len(modified_tests), ", ".join(c.path for c in modified_tests[:10]),
            )
    return AutocorrectOutcome(result, attempt, modified_tests, oom, env_failure_reason, stop_reason)

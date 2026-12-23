"""Contrôles de sécurité Semgrep (SAST) et Trivy (dépendances, IaC) avant commit.

Où : après les tests verts et les critères d'acceptation, avant l'e2e et le commit. Les outils ne tournent ni dans
le pipeline (qui détient GITLAB_TOKEN) ni dans le conteneur de l'IA : ils tournent dans le service `scanner`
(docker-compose.scanner.yml), qui parle le même protocole que `agent` (agent_server.py) mais n'accepte que
`semgrep` et `trivy`, monte les dépôts en LECTURE SEULE et n'a aucun secret. Le pipeline l'appelle avec
SCANNER_RUNNER_URL / SCANNER_RUNNER_TOKEN, jamais avec ceux de l'agent.

Règles :
- périmètre : par défaut (SECURITY_SCAN_SCOPE=changed) seuls les constats sur les fichiers MODIFIÉS par la tâche
  bloquent. Un dépôt qui a déjà une dépendance vulnérable ne bloque donc pas toutes les tâches ;
  `--baseline-commit` de Semgrep n'est pas utilisable ici (le code n'est pas encore commité).
- un constat bloquant déclenche au plus SECURITY_FIX_MAX_ATTEMPTS corrections IA (puis tests + nouveau scan) ;
  s'il en reste, rien n'est poussé ;
- échec fermé (SECURITY_SCAN_BLOCKING=true, défaut) : outil injoignable, timeout, sortie illisible ou tronquée =
  pas de commit ;
- l'IA ne peut pas faire taire un outil : modifier `.semgrepignore`, `.semgrep*`, `.trivyignore*`, `trivy.y*ml`
  est un constat bloquant, et Semgrep tourne avec --disable-nosem (les commentaires `nosem` sont ignorés) ;
- les secrets ne sont pas traités ici (gitleaks, secret_scan.py) : Trivy ne lance que vuln et misconfig.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from opencode_pipeline.operational_limits import setting

from . import agent_runner, budgets, ecc, origin_runtime, run_logs
from .autocorrect import AutocorrectOutcome
from .config import Config
from .git_ops import redact_text, run
from .prompt_rules import PATH_RULE

logger = logging.getLogger(__name__)

TOKEN_ENV = "SCANNER_RUNNER_TOKEN"
MIN_TOKEN_LEN = 32
_MAX_TARGETS = setting('security_scan.max_targets', 300)
_MAX_FINDINGS_SHOWN = setting('security_scan.max_findings_shown', 15)
_MAX_MESSAGE = setting('security_scan.max_message', 240)
_SEMGREP_SEVERITIES = ("ERROR", "WARNING", "INFO")
_TRIVY_SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
_TRIVY_SCANNERS = ("vuln", "misconfig")
_SCOPES = ("changed", "all")
# Fichiers qui configurent les outils : les modifier = tenter de les faire taire.
_TOOL_CONFIG = re.compile(
    r"(^|/)(\.semgrepignore|\.semgrep(\.ya?ml)?|semgrep\.ya?ml|\.trivyignore(\.ya?ml)?|trivy\.ya?ml)$"
    r"|(^|/)\.semgrep/"
)
_SAFE_CONFIG = re.compile(r"^[A-Za-z0-9_./:@-]+$")

Runner = Callable[..., "subprocess.CompletedProcess[Any]"]


@dataclass(frozen=True)
class Finding:
    tool: str          # semgrep | trivy | pipeline
    rule: str
    severity: str
    path: str
    line: int
    message: str

    @property
    def where(self) -> str:
        return f"{self.path}:{self.line}" if self.line else self.path


@dataclass
class ScanReport:
    findings: list[Finding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)   # outil indisponible / sortie illisible
    tools: list[str] = field(default_factory=list)
    scanned: int = 0                                  # fichiers modifiés considérés (scope=changed)


@dataclass
class ScanGate:
    ok: bool
    report: ScanReport
    attempts: int = 0
    reason: str = ""
    outcome: AutocorrectOutcome | None = None


class ScanError(ValueError):
    pass


def enabled(config: Config) -> bool:
    return bool(config.semgrep_enabled or config.trivy_enabled)


# --- configuration -------------------------------------------------------------------------------------------
def _csv(value: str, allowed: Sequence[str], name: str) -> list[str]:
    items = [p.strip() for p in value.split(",") if p.strip()]
    bad = [i for i in items if i not in allowed]
    if not items or bad:
        raise ScanError(f"{name} invalide : {', '.join(bad) or 'vide'} (attendu parmi {', '.join(allowed)})")
    return items


def semgrep_configs(config: Config) -> list[str]:
    items = [p.strip() for p in config.semgrep_config.split(",") if p.strip()]
    if not items or any(not _SAFE_CONFIG.match(i) or i.startswith("-") for i in items):
        raise ScanError("SEMGREP_CONFIG invalide (noms de règles du registre, ex. p/default, séparés par des virgules)")
    return items


def validate_config(config: Config, environ: Mapping[str, str] | None = None) -> list[str]:
    """Problèmes de configuration (liste vide = cohérent). Ne contacte pas le service."""
    if not enabled(config):
        return []
    env = os.environ if environ is None else environ
    problems: list[str] = []
    if not config.scanner_runner_url:
        problems.append("SCANNER_RUNNER_URL absent")
    if len(env.get(TOKEN_ENV, "")) < MIN_TOKEN_LEN:
        problems.append(f"{TOKEN_ENV} absent ou trop court ({MIN_TOKEN_LEN} caractères minimum)")
    if config.security_scan_scope not in _SCOPES:
        problems.append(f"SECURITY_SCAN_SCOPE invalide (attendu : {', '.join(_SCOPES)})")
    try:
        if config.semgrep_enabled:
            semgrep_configs(config)
            _csv(config.semgrep_block_severities, _SEMGREP_SEVERITIES, "SEMGREP_BLOCK_SEVERITIES")
        if config.trivy_enabled:
            _csv(config.trivy_severity, _TRIVY_SEVERITIES, "TRIVY_SEVERITY")
            _csv(config.trivy_scanners, _TRIVY_SCANNERS, "TRIVY_SCANNERS")
    except ScanError as exc:
        problems.append(str(exc))
    return problems


def scanner_environ(config: Config, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    env = os.environ if environ is None else environ
    return {agent_runner.URL_ENV: config.scanner_runner_url, agent_runner.TOKEN_ENV: env.get(TOKEN_ENV, "")}


def health(config: Config, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    return agent_runner.health(scanner_environ(config, environ))


# --- périmètre -----------------------------------------------------------------------------------------------
def changed_paths(repo_dir: Path, base_tree: str | None, current_tree: str | None) -> list[str] | None:
    """Fichiers modifiés entre les deux arbres (None si indéterminable : l'appelant scanne tout)."""
    if not base_tree or not current_tree:
        return None
    res = run(["git", "diff", "--name-only", "--no-renames", "-z", base_tree, current_tree], cwd=repo_dir,
              timeout=120, may_fail=True)
    if res.exit_code != 0:
        return None
    return sorted({p for p in res.stdout.split("\0") if p})


def _norm(path: str) -> str:
    p = PurePosixPath(path.replace("\\", "/"))
    parts = [x for x in p.parts if x not in (".", "/")]
    return "/".join(parts)


# --- commandes -----------------------------------------------------------------------------------------------
def semgrep_command(config: Config, targets: Sequence[str]) -> list[str]:
    cmd = ["semgrep", "scan", "--json", "--quiet", "--metrics=off", "--disable-version-check", "--disable-nosem",
           "--timeout", "30"]
    for cfg in semgrep_configs(config):
        cmd += ["--config", cfg]
    return cmd + ["--", *targets]


def trivy_command(config: Config) -> list[str]:
    cmd = ["trivy", "fs", "--format", "json", "--quiet", "--no-progress",
           "--scanners", ",".join(_csv(config.trivy_scanners, _TRIVY_SCANNERS, "TRIVY_SCANNERS")),
           "--severity", ",".join(_csv(config.trivy_severity, _TRIVY_SEVERITIES, "TRIVY_SEVERITY")),
           "--timeout", f"{max(1, config.security_scan_timeout_sec // 60)}m"]
    if config.trivy_ignore_unfixed:
        cmd.append("--ignore-unfixed")
    return cmd + ["."]


# --- analyse des sorties -------------------------------------------------------------------------------------
def _clip(text: Any) -> str:
    return redact_text(" ".join(str(text or "").split()))[:_MAX_MESSAGE]


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _json(stdout: str, tool: str) -> dict[str, Any]:
    try:
        data = json.loads(stdout)
    except ValueError as exc:
        raise ScanError(f"sortie {tool} illisible (JSON invalide ou tronquée) : {exc}") from exc
    if not isinstance(data, dict):
        raise ScanError(f"sortie {tool} inattendue")
    return data


def parse_semgrep(stdout: str) -> list[Finding]:
    data = _json(stdout, "Semgrep")
    results = data.get("results")
    if not isinstance(results, list):
        raise ScanError("sortie Semgrep sans champ « results »")
    out: list[Finding] = []
    for r in results:
        if not isinstance(r, dict):
            continue
        extra = _obj(r.get("extra"))
        start = _obj(r.get("start"))
        line = start.get("line")
        out.append(Finding("semgrep", _clip(r.get("check_id") or "?")[:120], str(extra.get("severity") or "INFO").upper(),
                           _norm(str(r.get("path") or "?")), line if isinstance(line, int) else 0,
                           _clip(extra.get("message"))))
    return out


def parse_trivy(stdout: str) -> list[Finding]:
    data = _json(stdout, "Trivy")
    results = data.get("Results")
    if results is None:
        return []   # Trivy omet « Results » quand il n'y a rien à signaler
    if not isinstance(results, list):
        raise ScanError("sortie Trivy : « Results » inattendu")
    out: list[Finding] = []
    for res in results:
        if not isinstance(res, dict):
            continue
        target = _norm(str(res.get("Target") or "?"))
        for v in res.get("Vulnerabilities") or []:
            if not isinstance(v, dict):
                continue
            fixed = v.get("FixedVersion")
            msg = f"{v.get('PkgName', '?')} {v.get('InstalledVersion', '?')}" + (f" → corrigé en {fixed}" if fixed else "")
            title = v.get("Title")
            out.append(Finding("trivy", _clip(v.get("VulnerabilityID") or "?")[:120],
                               str(v.get("Severity") or "UNKNOWN").upper(), target, 0,
                               _clip(msg + (f" — {title}" if title else ""))))
        for m in res.get("Misconfigurations") or []:
            if not isinstance(m, dict):
                continue
            cause = _obj(m.get("CauseMetadata"))
            line = cause.get("StartLine")
            out.append(Finding("trivy", _clip(m.get("ID") or "?")[:120], str(m.get("Severity") or "UNKNOWN").upper(),
                               target, line if isinstance(line, int) else 0, _clip(m.get("Title") or m.get("Message"))))
    return out


# --- exécution -----------------------------------------------------------------------------------------------
def _call(runner: Runner, cmd: list[str], repo_dir: Path, timeout: float, environ: Mapping[str, str],
          tool: str) -> str:
    try:
        res = runner(cmd, cwd=repo_dir, timeout=timeout, capture_output=True, text=True, environ=environ)
    except subprocess.TimeoutExpired as exc:
        raise ScanError(f"{tool} : délai de {int(timeout)} s dépassé") from exc
    except FileNotFoundError as exc:
        raise ScanError(f"{tool} introuvable dans le service scanner (image à reconstruire)") from exc
    except (OSError, ValueError) as exc:
        raise ScanError(f"service scanner injoignable : {exc}") from exc
    if res.returncode not in (0, 1):   # 0 = ok ; 1 = constats avec --error (non utilisé) ; le reste = échec
        raise ScanError(f"{tool} a échoué (code {res.returncode}) : {_clip((res.stderr or '')[-400:])}")
    return str(res.stdout or "")


def _keep(findings: list[Finding], changed: set[str] | None) -> list[Finding]:
    return findings if changed is None else [f for f in findings if f.path in changed]


def run_scan(config: Config, repo_dir: Path, *, changed: Sequence[str] | None, runner: Runner | None = None,
             environ: Mapping[str, str] | None = None) -> ScanReport:
    """Un passage Semgrep + Trivy. Ne lève pas : les échecs d'outil vont dans `report.errors`."""
    report = ScanReport()
    run_remote = runner or agent_runner.run_remote
    env = scanner_environ(config, environ)
    scope_changed = config.security_scan_scope != "all" and changed is not None
    wanted = {_norm(p) for p in changed} if scope_changed and changed is not None else None
    report.scanned = len(wanted or ())
    if wanted is not None:
        tampered = sorted(p for p in wanted if _TOOL_CONFIG.search(p))
        for p in tampered:
            report.findings.append(Finding(
                "pipeline", "config-outil-securite-modifiee", "ERROR", p, 0,
                "fichier de configuration d'un outil de sécurité modifié par la tâche : refusé (ne peut pas faire "
                "taire Semgrep/Trivy)"))
    timeout = float(config.security_scan_timeout_sec)
    if config.semgrep_enabled:
        report.tools.append("semgrep")
        try:
            if wanted is not None and not wanted:
                targets: list[str] = []
            elif wanted is not None and len([p for p in wanted if (repo_dir / p).is_file()]) <= _MAX_TARGETS:
                targets = sorted(p for p in wanted if (repo_dir / p).is_file())   # fichiers supprimés exclus
            else:
                targets = ["."]
            if targets:
                block = set(_csv(config.semgrep_block_severities, _SEMGREP_SEVERITIES, "SEMGREP_BLOCK_SEVERITIES"))
                found = parse_semgrep(_call(run_remote, semgrep_command(config, targets), repo_dir, timeout, env,
                                            "Semgrep"))
                report.findings += [f for f in _keep(found, wanted) if f.severity in block]
        except ScanError as exc:
            report.errors.append(f"Semgrep : {exc}")
    if config.trivy_enabled:
        report.tools.append("trivy")
        try:
            found = parse_trivy(_call(run_remote, trivy_command(config), repo_dir, timeout, env, "Trivy"))
            report.findings += _keep(found, wanted)
        except ScanError as exc:
            report.errors.append(f"Trivy : {exc}")
    return report


def blocking(report: ScanReport, strict: bool) -> bool:
    return bool(report.findings) or (strict and bool(report.errors))


# --- rapport -------------------------------------------------------------------------------------------------
def build_fix_prompt(findings: Sequence[Finding]) -> str:
    lines = [f"- [{f.tool}/{f.severity}] {f.rule} — {f.where} : {f.message}" for f in findings[:_MAX_FINDINGS_SHOWN]]
    more = len(findings) - len(lines)
    if more > 0:
        lines.append(f"- … et {more} autre(s)")
    return (
        "Des contrôles de sécurité automatiques (Semgrep, Trivy) ont signalé des problèmes dans les fichiers que tu as "
        "modifiés :\n" + "\n".join(lines) + "\n\n"
        "Corrige la CAUSE dans le code : valide les entrées, évite l'API dangereuse, mets à jour la dépendance vers la "
        "version corrigée indiquée (et son lockfile). N'ajoute NI commentaire `nosem`/`nosemgrep`, NI fichier "
        "`.semgrepignore` / `.trivyignore`, NI désactivation de règle : ils sont ignorés et feraient refuser la tâche. "
        "Ne change pas le comportement demandé par la tâche. Ne touche pas aux tests sauf si la correction l'exige. "
        + PATH_RULE
    )


def report_note(repo_name: str, gate: ScanGate) -> str:
    rep = gate.report
    head = "✅ **Contrôles de sécurité passés**" if gate.ok else "❌ **Contrôles de sécurité non validés**"
    fixes = f" après {gate.attempts} correction(s)" if gate.attempts else ""
    tools = ", ".join(rep.tools) or "aucun outil"
    out = [f"{head} — `{repo_name}` ({tools}){fixes}"]
    if not gate.ok and gate.reason:
        out.append(f"\n{gate.reason}")
    if rep.findings:
        out.append("\n| Outil | Règle | Sévérité | Emplacement | Constat |\n|---|---|---|---|---|")
        for f in rep.findings[:_MAX_FINDINGS_SHOWN]:
            msg = f.message.replace("|", "\\|")
            out.append(f"| {f.tool} | `{f.rule}` | {f.severity} | `{f.where}` | {msg} |")
        if len(rep.findings) > _MAX_FINDINGS_SHOWN:
            out.append(f"\n… et {len(rep.findings) - _MAX_FINDINGS_SHOWN} autre(s) constat(s).")
    for err in rep.errors:
        out.append(f"\n⚠️ {err}")
    return "\n".join(out)


# --- porte ---------------------------------------------------------------------------------------------------
def run_gate(config: Config, repo_name: str, repo_dir: Path, *,
             run_agent: Callable[..., tuple[int, str]], snapshot_tree: Callable[[Path], str | None],
             base_tree: str | None, retest: Callable[[], AutocorrectOutcome],
             task_budgets: Sequence[budgets.TaskBudget] | None = None, runner: Runner | None = None,
             environ: Mapping[str, str] | None = None) -> ScanGate:
    """Scanne, corrige si besoin (borné), renvoie le verdict final. Ne lève jamais."""
    problems = validate_config(config, environ)
    if problems:
        return ScanGate(False, ScanReport(), 0, "Configuration des contrôles de sécurité invalide : " + " ; ".join(problems))
    strict = config.security_scan_blocking
    attempts = 0
    outcome: AutocorrectOutcome | None = None
    started = time.monotonic()
    report = ScanReport()
    for round_no in range(config.security_fix_max_attempts + 1):
        changed = changed_paths(repo_dir, base_tree, snapshot_tree(repo_dir))
        report = run_scan(config, repo_dir, changed=changed, runner=runner, environ=environ)
        if not blocking(report, strict):
            return ScanGate(True, report, attempts, "", outcome)
        if report.errors and strict and not report.findings:
            return ScanGate(False, report, attempts, "Contrôle impossible : commit refusé (échec fermé).", outcome)
        if not report.findings or round_no >= config.security_fix_max_attempts:
            break
        if task_budgets and all(b.exhausted() for b in task_budgets):
            return ScanGate(False, report, attempts, "Budget IA de la tâche épuisé : constats non corrigés.", outcome)
        attempts += 1
        remaining = max(1, int(config.test_fix_max_total_sec - (time.monotonic() - started)))
        fix_started = budgets.now()
        exit_code, output = origin_runtime.tagged("review", run_agent,
            repo_dir, build_fix_prompt(report.findings), config.model_fix, min(config.timeout_dev_sec, remaining),
            run_logs.allocate_log(config.log_dir, f"security_fix_{repo_name}_{attempts}", repo=repo_name,
                                  phase="security-fix"),
            **ecc.run_task_kwargs(config))
        duration = budgets.now() - fix_started
        for b in task_budgets or []:
            b.record_call(duration, correction=True)
        budgets.record_ai_call(budgets.ACTION_FIX, config.model_fix, duration, exit_code,
                               issue=(task_budgets[0].row if task_budgets else None), repo=repo_name)
        if exit_code != 0:
            logger.error("[security] %s : la correction a échoué (code %s) : %s", repo_name, exit_code,
                         redact_text((output or "")[-300:]).strip())
        outcome = retest()
        if not outcome.result.ok:
            return ScanGate(False, report, attempts, "Les tests échouent après la correction de sécurité.", outcome)
    if report.findings:
        return ScanGate(False, report, attempts, f"{len(report.findings)} constat(s) bloquant(s) restant(s).", outcome)
    return ScanGate(False, report, attempts, "Contrôle impossible : commit refusé (échec fermé).", outcome)

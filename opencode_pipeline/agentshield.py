"""
AgentShield (paquet npm `ecc-agentshield`, binaire `agentshield`) : scan DÉTERMINISTE de
la configuration d'agent d'un repo (AGENTS.md, .opencode/, opencode.json, MCP, hooks,
permissions, secrets), lancé avant que l'IA de tâche ne travaille dans ce repo.

Pourquoi : l'IA lit et applique la config d'agent du repo. Une config piégée (hook qui
exfiltre, MCP non épinglé, permission Bash(*), secret en clair) serait exécutée par l'agent
du pipeline. AgentShield ne lance aucun LLM : même entrée, même résultat.

Codes de sortie d'AgentShield : 0 = aucun constat critique, 2 = au moins un critique,
autre (1...) = erreur d'utilisation ou d'exécution.

Politique :
- critique + ECC_AGENTSHIELD_BLOCKING=true : la tâche passe en status::error, l'IA n'est pas lancée ;
- critique non bloquant, ou constats « high » : note informative sur l'issue ;
- scan impossible (binaire absent, timeout, sortie illisible) : note d'avertissement, rien
  n'est bloqué — --check-config le signale.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config
from .git_ops import run as run_cmd
from .hardening import untrusted_env

logger = logging.getLogger(__name__)

AGENTSHIELD_BIN = "agentshield"
EXIT_NO_CRITICAL = 0
EXIT_CRITICAL = 2
_SEVERITY_ORDER = ("critical", "high", "medium", "low", "info")
_SEVERITY_ICON = {"critical": "🔴", "high": "🟠", "medium": "🟡", "low": "⚪", "info": "⚪"}
_MAX_FINDINGS = 10


@dataclass
class ShieldOutcome:
    blocked: str | None = None   # raison du blocage (None : la tâche peut continuer)
    note: str | None = None      # Markdown à poster sur l'issue (None : rien à signaler)
    critical: int = 0
    high: int = 0
    scanned: bool = False        # un rapport a bien été lu


def scan_command(repo_dir: Path) -> list[str]:
    return [AGENTSHIELD_BIN, "scan", "--path", str(repo_dir), "--format", "json"]


def parse_report(stdout: str) -> dict[str, Any] | None:
    """Premier objet JSON de la sortie qui ressemble à un rapport (du texte peut précéder).

    Lot 73 : « ressemble à un rapport » exige une STRUCTURE — un `summary` dict OU une
    liste `findings`. Avant, une clé suffisait : `{'summary': null}` ou `{'summary': {}}`
    étaient acceptés, et un scan dégénéré (exit 0, rapport vide) passait pour
    « scanné et sain ». La complétude (les DEUX sections + filesScanned) est vérifiée
    par scan_repo — fail-closed."""
    # strict=False : accepte les caractères de contrôle bruts (tabulation, saut de ligne...) dans les
    # chaînes, que certains rapports contiennent dans `evidence` et que le mode strict rejette.
    decoder = json.JSONDecoder(strict=False)
    start = stdout.find("{")
    while start != -1:
        try:
            obj, _ = decoder.raw_decode(stdout, start)
        except ValueError:
            obj = None
        if (isinstance(obj, dict)
                and (isinstance(obj.get("summary"), dict) or isinstance(obj.get("findings"), list))):
            return obj
        start = stdout.find("{", start + 1)
    return None


def _findings(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [f for f in report.get("findings") or [] if isinstance(f, dict)]


def _count(report: dict[str, Any], severity: str) -> int:
    value = (report.get("summary") or {}).get(severity)
    if isinstance(value, int):
        return value
    return sum(1 for f in _findings(report) if f.get("severity") == severity)


_LOCKFILES = frozenset({"package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml"})
_SHA512_B64 = re.compile(r"[A-Za-z0-9+/]{86}==")
# Lot 73 : empreintes integrity dans UN lockfile, quel que soit son format —
# package-lock ("integrity": "sha512-..."), yarn.lock (integrity "sha512-..."),
# pnpm (integrity: sha512-...). La valeur citée par le constat doit s'y trouver.
_INTEGRITY_RE = re.compile(r"integrity[\"']?\s*[:=]\s*[\"']?(sha512-[A-Za-z0-9+/]{86}==)")
_LOCK_MAX_BYTES = 50 * 1024 * 1024


def _canonical_sha512_b64(encoded: str) -> str | None:
    """Base64 canonique d'un sha512 (64 octets), ou None — même discipline que la
    politique build (shield_policy) : une valeur malformée ne prouve rien."""
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    return encoded if len(raw) == 64 and base64.b64encode(raw).decode("ascii") == encoded else None


def _lockfile_integrity_values(repo_dir: Path, filename: str) -> frozenset[str]:
    """Empreintes sha512 (partie base64, préfixe « sha512- » retiré) RÉELLEMENT présentes
    dans `<repo>/<filename>`. Vide si le fichier est absent, un lien symbolique, trop
    grand ou illisible : sans preuve lisible, AUCUN constat n'est supprimé (fail-closed)."""
    path = repo_dir / filename
    try:
        if path.is_symlink() or not path.is_file():
            return frozenset()
        raw = path.read_bytes()
        if len(raw) > _LOCK_MAX_BYTES:
            return frozenset()
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return frozenset()
    values = set()
    for match in _INTEGRITY_RE.finditer(text):
        canonical = _canonical_sha512_b64(match.group(1)[len("sha512-"):])
        if canonical is not None:
            values.add(canonical)
    return frozenset(values)


def _is_lockfile_hash_false_positive(
    finding: dict[str, Any], integrity_by_lockfile: Mapping[str, frozenset[str]],
) -> bool:
    """Faux positif connu : les empreintes `integrity` (sha512, 88 caractères en base64
    terminés par « == ») des lockfiles ont la même forme qu'une clé de compte de stockage
    Azure, et AgentShield en signale une par dépendance.

    Lot 73 (fail-closed, constat opérateur : « une vraie clé Azure dans un
    package-lock.json est ignorée ») : le constat n'est supprimé QUE si la valeur citée
    (`fix.before`) se retrouve EXACTEMENT parmi les empreintes integrity du lockfile
    scanné — preuve par le fichier, plus une vérification de forme base64 canonique.
    Avant : la seule FORME sha512 (voire une valeur absente !) suffisait — une vraie clé
    Azure, indiscernable par la forme, était supprimée aussi. Tout ce qui n'est pas
    prouvé reste signalé : constat sans `fix`, valeur absente du lockfile, fichier
    illisible."""
    name = Path(str(finding.get("file") or "")).name.lower()
    if name not in _LOCKFILES or finding.get("category") != "secrets":
        return False
    if "azure" not in f"{finding.get('id', '')} {finding.get('title', '')}".lower():
        return False
    fix = finding.get("fix")
    before = fix.get("before") if isinstance(fix, dict) else None
    if not isinstance(before, str):
        return False  # sans valeur citée, pas de preuve possible : constat conservé
    candidate = before.strip().removeprefix("sha512-")
    if _SHA512_B64.fullmatch(candidate) is None:
        return False
    return candidate in integrity_by_lockfile.get(name, frozenset())


def drop_lockfile_false_positives(
    report: dict[str, Any], repo_dir: Path | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Copie du rapport sans les faux positifs PROUVÉS, compteurs du résumé corrigés.
    Renvoie aussi le nombre de constats retirés par gravité (vide si rien n'a été retiré).

    Lot 73 : `repo_dir` fournit les lockfiles RÉELS (preuve). None (appels historiques
    sans dépôt) : aucune preuve lisible → rien n'est supprimé."""
    findings = report.get("findings")
    if not isinstance(findings, list):
        return report, {}
    integrity: dict[str, frozenset[str]] = {}
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        name = Path(str(finding.get("file") or "")).name.lower()
        if name in _LOCKFILES and name not in integrity and repo_dir is not None:
            integrity[name] = _lockfile_integrity_values(repo_dir, name)
    kept = [f for f in findings
            if not (isinstance(f, dict) and _is_lockfile_hash_false_positive(f, integrity))]
    removed: dict[str, int] = {}
    for f in findings:
        if isinstance(f, dict) and _is_lockfile_hash_false_positive(f, integrity):
            sev = str(f.get("severity"))
            removed[sev] = removed.get(sev, 0) + 1
    if not removed:
        return report, {}
    cleaned = dict(report)
    cleaned["findings"] = kept
    summary = dict(report.get("summary") or {})
    for sev, n in removed.items():
        if isinstance(summary.get(sev), int):
            summary[sev] = max(summary[sev] - n, 0)
    if isinstance(summary.get("totalFindings"), int):
        summary["totalFindings"] = max(summary["totalFindings"] - sum(removed.values()), 0)
    cleaned["summary"] = summary
    return cleaned, removed


def _rank(finding: dict[str, Any]) -> int:
    sev = finding.get("severity")
    return _SEVERITY_ORDER.index(sev) if sev in _SEVERITY_ORDER else len(_SEVERITY_ORDER)


def format_findings(report: dict[str, Any], limit: int = _MAX_FINDINGS) -> str:
    """Liste Markdown des constats, du plus grave au moins grave, `limit` au plus."""
    findings = sorted(_findings(report), key=_rank)
    lines = []
    for f in findings[:limit]:
        sev = str(f.get("severity") or "?")
        title = str(f.get("title") or f.get("id") or "constat").replace("\n", " ")
        where = f" — `{str(f['file']).replace('`', '')}`" if f.get("file") else ""
        conf = f" ({f['runtimeConfidence']})" if f.get("runtimeConfidence") else ""
        lines.append(f"- {_SEVERITY_ICON.get(sev, '•')} **{sev}** {title}{where}{conf}")
    if len(findings) > limit:
        lines.append(f"- … et {len(findings) - limit} autre(s) (voir le rapport complet en relançant le scan)")
    return "\n".join(lines)


def unavailable_scan(repo_name: str, reason: str, blocking: bool) -> ShieldOutcome:
    verdict = "Tâche bloquée avant l'IA." if blocking else "Rien n'est bloqué (mode avertissement)."
    logger.warning("[AgentShield] %s : scan impossible (%s) — %s", repo_name, reason, verdict)
    return ShieldOutcome(
        note=f"🛡️ **AgentShield** sur `{repo_name}` : scan impossible ({reason}). {verdict}",
        blocked=f"AgentShield indisponible sur `{repo_name}` : {reason}" if blocking else None,
    )


def scan_repo(repo_dir: Path, config: Config) -> ShieldOutcome | None:
    """Scanne la config d'agent de `repo_dir`. None si AgentShield n'est pas activé.
    Ne lève pas d'exception en fonctionnement normal."""
    if not (config.ecc_enabled and config.ecc_agentshield_enabled):
        return None
    repo_name = repo_dir.name
    if shutil.which(AGENTSHIELD_BIN) is None:
        return unavailable_scan(repo_name, "binaire `agentshield` introuvable", config.ecc_agentshield_blocking)

    env = untrusted_env()
    env["AGENTSHIELD_NO_CTA"] = "1"   # pas de pied de page promotionnel
    # Le rapport est écrit dans un fichier et non lu sur un tube : Node tronque sa sortie au tampon du tube
    # (64 Kio sous Docker Desktop) quand il appelle process.exit() juste après l'écriture, ce qui rendait tout
    # rapport volumineux illisible (« rapport JSON illisible, 65536 caractères »). Avec un fichier, rien ne se
    # perd. Lot 29 (R7) : la redirection vers ce fichier est gérée par le pipeline (descripteur passé à
    # git_ops.run) — plus aucun `sh -c` dans le codebase, la commande reste une forme en liste. Fichier ouvert
    # O_NOFOLLOW/0600 (mkstemp puis réouverture durcie), fermé et supprimé dans tous les cas. Le code de
    # sortie d'AgentShield est conservé.
    fd, out_path = tempfile.mkstemp(prefix="agentshield-", suffix=".json")
    os.close(fd)
    cmd = scan_command(repo_dir)
    try:
        try:
            out_fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
            try:
                result = run_cmd(cmd, cwd=repo_dir, timeout=config.ecc_agentshield_timeout_sec,
                                 may_fail=True, env=env, stdout=out_fd)
            finally:
                os.close(out_fd)
        except OSError as exc:
            return unavailable_scan(repo_name, f"{type(exc).__name__}: {exc}", config.ecc_agentshield_blocking)
        try:
            with open(out_path, encoding="utf-8", errors="replace") as fh:
                report_text = fh.read()
        except OSError:
            report_text = ""
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass
    report_text = report_text or result.stdout or ""   # repli : sortie capturée (tests, ancienne image)
    if result.exit_code == 124 and "[timeout dépassé]" in result.stderr:
        return unavailable_scan(repo_name, f"timeout de {config.ecc_agentshield_timeout_sec}s", config.ecc_agentshield_blocking)
    if result.exit_code not in (EXIT_NO_CRITICAL, EXIT_CRITICAL):
        detail = (result.stderr or report_text).strip()[-200:]
        return unavailable_scan(repo_name, f"code {result.exit_code}" + (f" : {detail}" if detail else ""), config.ecc_agentshield_blocking)
    report = parse_report(report_text)
    if report is None:
        # Le détail va dans le log (pas dans la note GitLab) : taille, début et fin de la sortie.
        out = report_text
        logger.warning(
            "[AgentShield] %s : rapport illisible (exit_code=%s, %d caractères) début=%r fin=%r stderr=%r",
            repo_name, result.exit_code, len(out), out[:200], out[-200:], (result.stderr or "")[-200:],
        )
        return unavailable_scan(repo_name, f"rapport JSON illisible, {len(out)} caractères", config.ecc_agentshield_blocking)

    # Lot 73 (constat opérateur : « un rapport vide est accepté comme scanné et sain ») :
    # complétude obligatoire — résumé ET liste de constats, et une preuve que des fichiers
    # ont été scannés. Un rapport dégénéré ({} dont les sections sont absentes ou vides)
    # est un scan IMPOSSIBLE, pas un scan sain : même discipline que la politique build
    # (shield_policy.validate_report). Les rapports vraiment illisibles l'étaient déjà.
    summary_raw = report.get("summary")
    findings_raw = report.get("findings")
    files_scanned = summary_raw.get("filesScanned") if isinstance(summary_raw, dict) else None
    if not isinstance(findings_raw, list) or not isinstance(summary_raw, dict):
        return unavailable_scan(
            repo_name, "rapport AgentShield incomplet (résumé ou constats absents)",
            config.ecc_agentshield_blocking,
        )
    if type(files_scanned) is not int or files_scanned < 1:
        return unavailable_scan(
            repo_name, "rapport AgentShield sans fichiers scannés (filesScanned)",
            config.ecc_agentshield_blocking,
        )

    report, ignored = drop_lockfile_false_positives(report, repo_dir)
    ignored_total = sum(ignored.values())
    if ignored_total:
        logger.info(
            "[AgentShield] %s : %d faux positif(s) ignoré(s) (empreintes d'intégrité de lockfile prises pour des clés Azure)",
            repo_name, ignored_total,
        )
    critical = _count(report, "critical")
    # Le code de sortie fait foi, sauf si les seuls critiques du rapport étaient ces faux positifs.
    if result.exit_code == EXIT_CRITICAL and not (ignored.get("critical") and critical == 0):
        critical = max(critical, 1)
    high = _count(report, "high")
    medium = _count(report, "medium")
    outcome = ShieldOutcome(critical=critical, high=high, scanned=True)
    logger.info("[AgentShield] %s : %d critique(s), %d élevé(s), %d moyen(s)", repo_name, critical, high, medium)
    if not critical and not high:
        return outcome

    grade = (report.get("score") or {}).get("grade")
    header = (f"🛡️ **AgentShield** sur `{repo_name}`" + (f" — note {grade}" if grade else "")
              + f" : {critical} critique(s), {high} élevé(s), {medium} moyen(s).")
    if critical and config.ecc_agentshield_blocking:
        outcome.blocked = (f"AgentShield a trouvé {critical} constat(s) critique(s) dans la configuration "
                           f"d'agent de `{repo_name}`")
        verdict = ("⛔ Tâche bloquée : l'IA n'a pas été lancée dans ce repo. Corrige la configuration "
                   "d'agent du repo (ou mets ECC_AGENTSHIELD_BLOCKING=false).")
    elif critical:
        verdict = "ℹ️ Constat(s) critique(s) non bloquant(s) (ECC_AGENTSHIELD_BLOCKING=false)."
    else:
        verdict = "ℹ️ Informatif : rien n'est bloqué."
    skipped_line = (f"\n\n({ignored_total} faux positif(s) ignoré(s) : empreintes d'intégrité de lockfile "
                    "prises pour des clés Azure.)") if ignored_total else ""
    outcome.note = f"{header}\n\n{format_findings(report)}\n\n{verdict}{skipped_line}"
    return outcome



def _scans(scans: Mapping[str, ShieldOutcome | None] | None) -> list[ShieldOutcome]:
    return [o for o in (scans or {}).values() if o is not None]


def shield_history(scans: Mapping[str, ShieldOutcome | None] | None) -> dict[str, int] | None:
    """Résumé AgentShield d'un run, pour l'historique (None : AgentShield n'a pas tourné)."""
    outcomes = _scans(scans)
    if not outcomes:
        return None
    return {
        "scanned": sum(1 for o in outcomes if o.scanned),
        "unavailable": sum(1 for o in outcomes if not o.scanned),
        "critical": sum(o.critical for o in outcomes),
        "high": sum(o.high for o in outcomes),
        "blocked": sum(1 for o in outcomes if o.blocked),
    }


def shield_summary_line(scans: Mapping[str, ShieldOutcome | None] | None) -> str | None:
    """Ligne du récap Telegram (None : AgentShield n'a pas tourné)."""
    s = shield_history(scans)
    if s is None:
        return None
    parts = [f"{s['scanned']} repo(s) scanné(s)"]
    if s["unavailable"]:
        parts.append(f"{s['unavailable']} scan(s) impossible(s)")
    if s["blocked"]:
        icon = "⛔"
    elif s["critical"] or s["high"] or s["unavailable"]:
        icon = "⚠️"
    else:
        icon = "🛡️"
    line = f"{icon} AgentShield : " + ", ".join(parts) + f" — {s['critical']} critique(s), {s['high']} élevé(s)"
    if s["blocked"]:
        line += f" ; {s['blocked']} repo(s) bloqué(s), IA non lancée"
    return line

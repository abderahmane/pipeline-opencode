"""Politique du scan ECC au build : exception limitée aux SHA-512 npm vérifiés."""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

SEVERITIES = ("critical", "high", "medium", "low", "info")
TITLE = "Hardcoded Azure storage account key"
INTEGRITY_LINE = re.compile(r'^\s*"integrity"\s*:\s*"(sha512-[A-Za-z0-9+/]{86}==)"\s*,?\s*$')


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Clé JSON dupliquée")
        result[key] = value
    return result


def load_json(text: str) -> Any:
    """Un objet complet, sans JSON imbriqué de secours ni clés dupliquées."""
    return json.loads(text, object_pairs_hook=_unique_object)


def validate_report(report: Any, raw_rc: int, root: Path) -> dict[str, Any]:
    """Rapport/code incohérents ou incomplets : erreur, jamais validation implicite."""
    if raw_rc not in (0, 2):
        raise ValueError("AgentShield a échoué")
    if not isinstance(report, dict):
        raise ValueError("Rapport JSON invalide")
    if report.get("targetPath") != str(root.resolve()):
        raise ValueError("Cible du rapport incorrecte")
    findings = report.get("findings")
    summary = report.get("summary")
    if not isinstance(findings, list) or not isinstance(summary, dict):
        raise ValueError("Rapport incomplet")
    for finding in findings:
        if not isinstance(finding, dict) or finding.get("severity") not in SEVERITIES:
            raise ValueError("Constat invalide")
    for severity in SEVERITIES:
        count = sum(finding["severity"] == severity for finding in findings)
        if type(summary.get(severity)) is not int or summary[severity] != count:
            raise ValueError("Comptage incohérent")
    if type(summary.get("totalFindings")) is not int or summary["totalFindings"] != len(findings):
        raise ValueError("Total incohérent")
    if type(summary.get("filesScanned")) is not int or summary["filesScanned"] < 1:
        raise ValueError("Aucun fichier scanné")
    if (raw_rc == 2) != (summary["critical"] > 0):
        raise ValueError("Code de sortie incohérent")
    return report


def verified_integrity_lines(root: Path, reference: Path) -> dict[int, str]:
    """Seulement le lockfile ECC IDENTIQUE à celui du paquet npm vérifié au build.

    Pas d'exception générique pour les repos cibles : cette référence appartient aux
    outils de l'image, pas au repo. Un fichier changé ou un symlink n'est pas accepté.
    """
    candidate = root / "package-lock.json"
    try:
        if candidate.is_symlink() or reference.is_symlink():
            return {}
        raw = candidate.read_bytes()
        if raw != reference.read_bytes():
            return {}
        text = raw.decode("utf-8")
        lock = load_json(text)
        if not isinstance(lock, dict) or lock.get("lockfileVersion") not in (2, 3):
            return {}
        packages = lock.get("packages")
        if not isinstance(packages, dict):
            return {}
        values = set()
        for name, package in packages.items():
            if not isinstance(name, str) or not name.startswith("node_modules/") or not isinstance(package, dict):
                continue
            integrity = package.get("integrity")
            if isinstance(integrity, str):
                values.add(integrity)
        valid: dict[int, str] = {}
        for number, line in enumerate(text.splitlines(), 1):
            match = INTEGRITY_LINE.fullmatch(line)
            if not match or match[1] not in values:
                continue
            encoded = match[1][len("sha512-"):]
            digest = base64.b64decode(encoded, validate=True)
            if len(digest) == 64 and base64.b64encode(digest).decode("ascii") == encoded:
                valid[number] = encoded
        return valid
    except (OSError, ValueError, UnicodeError):
        return {}


def is_npm_false_positive(finding: dict[str, Any], verified: dict[int, str]) -> bool:
    """Preuve complète requise ; evidence tronquée ne suffit jamais."""
    if (finding.get("severity") != "critical"
            or finding.get("category") != "secrets"
            or finding.get("title") != TITLE
            or finding.get("file") != "package-lock.json"
            or not re.fullmatch(r"secrets-azure-key-\d+", str(finding.get("id", "")))):
        return False
    line = finding.get("line")
    if type(line) is not int or line not in verified:
        return False
    fix = finding.get("fix")
    return isinstance(fix, dict) and fix.get("before") == verified[line]


def apply_policy(report: dict[str, Any], root: Path, reference: Path) -> dict[str, Any]:
    """Rapport dérivé auditable ; le rapport brut n'est jamais modifié."""
    verified = verified_integrity_lines(root, reference)
    filtered = copy.deepcopy(report)
    kept = []
    suppressed = []
    for finding in filtered["findings"]:
        if is_npm_false_positive(finding, verified):
            suppressed.append({key: finding[key] for key in ("id", "file", "line")})
        else:
            kept.append(finding)
    filtered["findings"] = kept
    summary = filtered["summary"]
    summary["totalFindings"] = len(kept)
    for severity in SEVERITIES:
        summary[severity] = sum(finding["severity"] == severity for finding in kept)
    summary["autoFixable"] = sum(
        1 for finding in kept if isinstance(finding.get("fix"), dict) and finding["fix"].get("auto") is True
    )
    # Le score AgentShield ne peut pas être recalculé par cette politique.
    filtered["pipelinePolicy"] = {
        "name": "ecc-verified-npm-sha512-v1",
        "suppressedCount": len(suppressed),
        "suppressedFindings": suppressed,
        "referenceSha256": hashlib.sha256(reference.read_bytes()).hexdigest() if verified else None,
        "scoreBasis": "rapport brut AgentShield, score non recalculé",
    }
    return filtered


def evaluate_build(raw_text: str, raw_rc: int, root: Path, reference: Path) -> tuple[int, dict[str, Any]]:
    report = validate_report(load_json(raw_text), raw_rc, root)
    filtered = apply_policy(report, root, reference)
    return (2 if filtered["summary"]["critical"] else 0), filtered


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Politique AgentShield ECC vérifiée au build")
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--scan-rc", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        code, filtered = evaluate_build(
            args.raw.read_text(encoding="utf-8"), args.scan_rc, args.root, args.reference,
        )
        args.output.write_text(json.dumps(filtered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, UnicodeError):
        # Ne pas afficher le rapport brut ni une valeur pouvant être un secret.
        print("AgentShield : scan/politique invalide, validation refusée", file=sys.stderr)
        return 1
    summary = filtered["summary"]
    ignored = filtered["pipelinePolicy"]["suppressedCount"]
    print(f"AgentShield : {ignored} faux positif(s) npm vérifié(s) ; "
          f"{summary['critical']} critique(s) restant(s), {summary['high']} élevé(s)")
    return code


if __name__ == "__main__":
    raise SystemExit(main())

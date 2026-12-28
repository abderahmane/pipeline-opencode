"""Prepare evidence for an independent reviewer; never claim an external audit."""
from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from scripts import v2_ext_independent_audit as audit
from scripts.v2_ext_qualification_final import inventory, validate_groups
from scripts.v2_ext_release_preflight import REQUIREMENTS, parse_summary

REQUIRED_SCOPES = frozenset(('regression', 'live-contracts', 'security', 'configuration'))
BLOCKERS = frozenset((*REQUIREMENTS, 'complete_configurability', 'real_runner_integration'))


@dataclass(frozen=True, slots=True)
class Config:
    enabled: bool = False
    max_files: int = 10000
    max_file_bytes: int = 2 * 1024 * 1024
    max_report_bytes: int = 8 * 1024 * 1024

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError('invalid activation')
        for name in ('max_files', 'max_file_bytes', 'max_report_bytes'):
            val = getattr(self, name)
            if type(val) is not int or val <= 0:
                raise ValueError('invalid evidence budget')

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> Config:
        if not isinstance(data, dict) or set(data) - {f.name for f in fields(cls)}:
            raise ValueError('unknown handoff configuration')
        return cls(**data)


def build(root: Path, manifest: dict[str, Any], report: dict[str, Any], cfg: Config) -> dict[str, Any]:
    """Inputs are trusted local artifacts, not an attestation of test execution.

    The caller must keep the extraction quiescent, protect the artifacts and
    make the actual source and evidence available to the independent reviewer.
    No raw report, source, secret or approval token is transmitted here.
    """
    if not isinstance(cfg, Config) or not cfg.enabled:
        raise ValueError('handoff disabled')
    if (not isinstance(manifest, dict) or set(manifest) != {'files', 'groups'} or
            not isinstance(manifest['files'], dict) or len(manifest['files']) > cfg.max_files):
        raise ValueError('invalid manifest or budget')
    found = inventory(root, manifest['files'], cfg.max_file_bytes)
    validate_groups(found, manifest['groups'])
    if not isinstance(report, dict) or len(audit.canonical(report)) > cfg.max_report_bytes:
        raise ValueError('invalid report or budget')
    if (report.get('schema') != 'v3.29-isolated-qualification/1' or report.get('status') != 'completed' or
            report.get('release_status') != 'BLOCKED' or report.get('production_ready') is not False or
            report.get('publication_authorized') is not False or
            any(report.get(k) is not True for k in ('local_preflight_passed', 'source_unchanged',
                                                    'python_syntax_passed', 'javascript_syntax_passed'))):
        raise ValueError('inconsistent local preflight')
    missing = report.get('unverified_release_requirements')
    if not isinstance(missing, list) or not all(isinstance(x, str) for x in missing) or not BLOCKERS <= set(missing):
        raise ValueError('unverified requirements concealed')
    groups = report.get('test_groups')
    if not isinstance(groups, list) or len(groups) != len(manifest['groups']):
        raise ValueError('missing test group')
    for group, plan in zip(groups, manifest['groups'], strict=True):
        expected = plan['expected']
        if (not isinstance(group, dict) or group.get('modules') != plan['modules'] or
                type(group.get('expected')) is not int or group['expected'] != expected or
                type(group.get('exit_code')) is not int or group['exit_code'] != 0 or
                group.get('passed') is not True or 'failure' not in group or group['failure'] is not None or
                not isinstance(group.get('summary'), (list, tuple)) or
                any(type(n) is not int for n in group['summary']) or tuple(group['summary']) != (expected, 0, 0) or
                not isinstance(group.get('log'), str) or parse_summary(group['log']) != (expected, 0, 0)):
            raise ValueError('test evidence mismatch')
    return {'schema': 'v3-audit-handoff/1', 'candidate_sha256': audit.digest(found),
            'evidence': {'manifest': audit.digest(manifest), 'local-preflight': audit.digest(report)},
            'file_count': len(found), 'tests_reported_passed': sum(g['expected'] for g in manifest['groups']),
            'required_scopes': sorted(REQUIRED_SCOPES), 'unverified_release_requirements': sorted(set(missing)),
            'evidence_origin': 'caller-supplied-local-artifacts', 'test_execution_independently_verified': False,
            'independent_review_executed': False, 'release_status': 'BLOCKED', 'production_ready': False}


class Handoff:
    """Wrap an existing V2.27 controller without a new transport.

    The caller authenticates the operator. The public key is independently pinned
    in the underlying controller. Report authenticity never proves Claude usage.
    """
    def __init__(self, cfg: Config, controller: audit.Controller) -> None:
        if not isinstance(cfg, Config) or not isinstance(controller, audit.Controller):
            raise ValueError('validated handoff and audit controller required')
        if not REQUIRED_SCOPES <= set(controller.config.scopes):
            raise ValueError('mandatory review scopes missing')
        self.cfg = cfg
        self.controller = controller

    def prepare(self, root: Path, manifest: dict[str, Any], report: dict[str, Any], *,
                now: int, authorized: bool) -> dict[str, Any]:
        if authorized is not True:
            raise ValueError('operator authorization required')
        packet = build(root, manifest, report, self.cfg)
        request = self.controller.prepare(candidate_sha256=packet['candidate_sha256'],
                                          evidence=packet['evidence'], now=now)
        return {**request, 'packet': packet}

    def accept(self, root: Path, manifest: dict[str, Any], preflight: dict[str, Any],
               report: dict[str, Any], signature_hex: str, *, now: int, authorized: bool) -> dict[str, Any]:
        if authorized is not True:
            raise ValueError('operator authorization required')
        packet = build(root, manifest, preflight, self.cfg)
        return self.controller.accept(report, signature_hex, candidate_sha256=packet['candidate_sha256'],
                                      evidence=packet['evidence'], now=now)

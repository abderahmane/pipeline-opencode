"""Advisory ECC reviews on the exact tested candidate, isolated from publication.

No fabricated review verdicts. Review sessions use the verified ECC 2.2.3
prompts, native OpenCode, and a read-only Docker work volume. AgentShield uses
its existing pinned ECC image offline, without credentials.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from pathlib import Path
from typing import Any, TypedDict

from .v2_direct_provider import load_config
from .v2_direct_sessions import agent_snapshot
from .v2_docker import Docker, WorkVolume
from .v2_failure_detail import failure_detail, safe_diagnostics
from .v2_image_lock import load_runtime_manifest
from .v2_native_provider import config, selected
from .v2_output_guard import manifest, validate_archive
from .v2_progress import ProgressCallback, emit
from .v2_real_git import git
from .v2_real_runtime import direct_proxy
from .v2_run_state import RunJournal
from .v2_test_sandbox import failed, scan_output
from .v2_worktree_guard import pack_tree

TITLES = {'review_format_retry':'Relecture ECC — réponse non structurée', 'security_format_retry':'Sécurité ECC — réponse non structurée', 'scope_segment':'Périmètre — segment', 'scope_synthesis':'Périmètre — synthèse', 'scope_format_retry':'Périmètre — réponse non structurée', 'scope_review':'Contrôle différentiel du périmètre fonctionnel', 'review': 'Relecture ECC', 'security': 'Revue de sécurité ECC',
          'shield': 'AgentShield', 'ecc_command':'Commande ECC', 'tdd_refactor':'TDD - REFACTOR', 'tdd_baseline':'TDD - baseline', 'tdd_red':'TDD - RED', 'characterization_tests':'Tests de caractérisation', 'tests': 'Tests', 'prior_tests': 'Tests de non-régression',
          'design_plan':'Plan de conception ECC', 'design_review':'Revue de conception ECC', 'design_review_format_retry':'Conception ECC — réponse non structurée', 'design_ledger':'Registre cumulatif de conception',
          'acceptance_baseline':'Conformité AGENTS.md — référence', 'summary_fr':'Résumé des résultats en français', 'acceptance':'Critères d’acceptation', 'acceptance_controller':'Validation des critères par le contrôleur', 'review_fix':'Correction après revue', 'commit_message':'Message de commit ECC', 'commit_message_validation':'Validation du message de commit'}
AGENTS = {'review': ('code-review', 'code-reviewer'), 'security': ('security', 'security-reviewer')}
ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')


class _ReviewSnapshotOptions(TypedDict, total=False):
    parallel_slot: int
    native_command: str


def clean_text(text: str) -> str:
    return ''.join(c for c in ANSI.sub('', text) if c in '\n\t' or (ord(c) >= 32 and ord(c) != 127))


def trace(raw: bytes) -> str:
    """Render only genuine CLI text and event labels, not tool inputs or secrets."""
    lines = []
    for line in raw.decode('utf-8', 'replace').splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        part = row.get('part')
        part = part if isinstance(part, dict) else {}
        if row.get('type') == 'text' and isinstance(part.get('text'), str):
            lines.append(part['text'])
        elif row.get('type') == 'tool_use' and part.get('tool') in ('read','glob','grep','edit','write'):
            lines.append('[outil: ' + part['tool'] + ']')
    return clean_text('\n'.join(lines))


def review_text(raw: bytes) -> str:
    lines = []
    for line in raw.decode('utf-8', 'replace').splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get('type') == 'text' and isinstance(row.get('part'), dict) and isinstance(row['part'].get('text'), str):
            lines.append(row['part']['text'])
    return clean_text('\n'.join(lines)).strip()


def review_config(model: str, role: str, system: str, calls: int, seconds: int, *, subject_only: bool = False) -> str:
    row = json.loads(config(model, (), calls, seconds))
    agent = row['agents'].pop('pipeline-edit')
    agent['system'] = system + '\n\nRead, glob and grep are allowed. Do not edit, run commands or delegate. '
    agent['system'] += ('Return only the requested commit subject; never report a review or claim to have run tests.'
                        if subject_only else 'Review only. Report findings with file references; never claim to have run tests.')
    agent['description'] = 'ECC 2.2.3 ' + role + ' (read-only)'
    row['agents'][role] = agent
    row['default_agent'] = role
    for tool in ('edit','write','shell'):
        rule = {'action':tool, 'resource':'*', 'effect':'deny'}
        row['permissions'].append(rule)
        agent['permissions'].append(rule)
        row['policies'].append({'action':'tool.use','resource':tool+':*','effect':'deny'})
    row['plugins'].append('-opencode.tool.write')
    return json.dumps(row, sort_keys=True)


def same_files(raw: bytes, other: bytes) -> bool:
    a, b = validate_archive(raw), validate_archive(other)
    return manifest(a) == manifest(b) and {e.name:e.mode for e in a if e.data is not None} == {e.name:e.mode for e in b if e.data is not None}


def review_one(raw: bytes, prompt: str, out: Path, images: dict, seccomp: Path,
               scanner: Path, scanner_sha: str, direct: dict, egress: str,
               *, kind: str, model: str, recipe: dict, key: str, calls: int, seconds: int,
               forbidden: tuple[bytes, ...], role_override: str | None = None, parallel_slot: int | None = None) -> dict:
    role = role_override or AGENTS[kind][1]
    if recipe['agent'] and recipe['agent'] != role:
        raise ValueError('ecc-review-agent-mismatch')
    # Native ECC templates often request a general code-review conclusion.
    # A task-specific machine protocol must also be present at the trusted
    # system/command layer, not only at the end of a long user prompt.
    from .v2_design_review import REVIEW_RESPONSE_SCHEMA
    stage_protocol = {
        'design_plan': 'When the controller requests a canonical plan block, write only one complete PLAN_DEBUT / PLAN_FIN block with every necessary detail inside it. Follow the controller contract; no fictitious completed process evidence. End with PLAN_READY or DECISION_REQUIRED.',
        'design_review': 'Review the supplied canonical plan and controller contract. Do not require future host evidence to exist before coding. Retain every real blocker. No generic VERDICT. '+REVIEW_RESPONSE_SCHEMA,
        'commit_message': 'Return exactly one plain Conventional Commits subject of at most 72 characters. No review, markdown, Git commands, explanation or body. The controller alone commits.',
        'scope_segment': 'This is a functional differential packet review, not a generic code review. The controller requires exactly one final SCOPE_RESULT: JSON object with the exact evidence SHA256 and per-path source quotes and proof. Never replace it with a generic APPROVE or VERDICT. Preserve FAIL or UNVERIFIABLE when warranted.',
        'scope_synthesis': 'This is the global functional scope synthesis. Follow the exact SCOPE_RESULT JSON protocol and packet identity supplied by the controller. Never substitute a general code-review verdict. Preserve FAIL or UNVERIFIABLE when warranted.',
        'acceptance': 'Evaluate only the supplied criterion IDs. Finish with exactly one VERDICT_CRITERES: JSON object containing all and only those IDs with statut and preuve. Never substitute a general code review verdict.',
        'acceptance_baseline': 'Evaluate only the supplied criterion IDs on the original baseline. Finish with exactly one VERDICT_CRITERES: JSON object containing all and only those IDs with statut and preuve.',
    }.get(kind, '')
    cfg = review_config(model, role, recipe['agent_guidance']+'\n\n'+stage_protocol, calls, seconds, subject_only=kind=='commit_message')
    command = recipe.get('command')
    if command:
        from .v2_ecc_commands import register
        cfg = register(cfg, recipe, role, stage_instruction='Read-only advisory review. The controller alone executes tests and applies changes. Report only actual findings. For plan commands, follow the controller plan protocol: no routine confirmation, explicit DECISION_REQUIRED only for a genuine operator decision. '+stage_protocol)
    scan_output(prompt.encode(), scanner, scanner_sha, forbidden=forbidden)
    docker = Docker()
    if parallel_slot is None:
        direct_proxy(docker, egress, direct['proxy_image'])
    rid = secrets.token_hex(12)
    with RunJournal(out / rid, rid) as journal:
        try:
            volume = WorkVolume(docker, journal, images['helper']['image_id'], seccomp, raw)
            journal.transition('RUNNING')
            evidence: dict[str, Any] = {}
            snapshot_options: _ReviewSnapshotOptions = {}
            if parallel_slot:
                snapshot_options['parallel_slot'] = parallel_slot
            if command:
                snapshot_options['native_command'] = command
            code, output, _ = agent_snapshot(volume, images['agent']['image_id'], egress, cfg, prompt, key,
                        seconds, forbidden, agent=role, model=model, role='auditor', native_calls=calls, native_evidence=evidence, **snapshot_options)
            journal.transition('EXITED')
            if parallel_slot is None:
                direct_proxy(docker, egress, direct['proxy_image'])
            scan_output(output, scanner, scanner_sha, forbidden=forbidden)
            journal.transition('EXPORTING')
            exported = volume.export()
            if not same_files(raw, exported):
                raise ValueError('ecc-review-mutated-snapshot')
            journal.transition('VERIFIED', evidence_sha256=hashlib.sha256(exported).hexdigest())
            volume.remove_verified()
            text = review_text(output)
            if code or not text or not evidence.get('successful'):
                raise ValueError('ecc-review-no-report')
            return {'kind':kind, 'status':'COMPLETED', 'agent':role, 'model':model, 'text':text,
                    'requests':evidence['requests'], 'successful':evidence['successful'],
                    **({'preflight_attempts':evidence['preflight_attempts']} if 'preflight_attempts' in evidence else {}),
                    **({'command':command} if command else {})}
        except BaseException:
            failed(journal)
            raise


def shield_one(raw: bytes, repo: Path, out: Path, images: dict, seccomp: Path,
               scanner: Path, scanner_sha: str, forbidden: tuple[bytes, ...], timeout: int) -> dict:
    from scripts.v2_ecc_local import LINUX_IMAGE

    from .agentshield import (
        _count,
        drop_lockfile_false_positives,
        format_findings,
        parse_report,
    )
    docker = Docker()
    docker.image(LINUX_IMAGE)
    rid = secrets.token_hex(12)
    with RunJournal(out / rid, rid) as journal:
        try:
            volume = WorkVolume(docker, journal, images['helper']['image_id'], seccomp, raw)
            journal.transition('RUNNING')
            # The pinned ECC image derives from the original toolchain. Use a
            # file, not a pipe, for Node's JSON output (V1's 64 KiB fix).
            cmd = ('export AGENTSHIELD_NO_CTA=1; '
                   'if command -v agentshield >/dev/null; then bin=$(command -v agentshield); '
                   'else bin=/opt/npm-tools/node_modules/.bin/agentshield; fi; '
                   'test -x "$bin" || exit 127; '
                   '"$bin" scan --path /work --format json >/tmp/shield.json; rc=$?; '
                   'cat /tmp/shield.json; exit "$rc"')
            code, output = volume.run('shield', LINUX_IMAGE, 'reader', 'none', '/bin/sh', ['-c', cmd], timeout=timeout, limit=4*1024**2)
            journal.transition('EXITED')
            journal.transition('EXPORTING')
            exported = volume.export()
            if not same_files(raw, exported):
                raise ValueError('shield-mutated-snapshot')
            journal.transition('VERIFIED', evidence_sha256=hashlib.sha256(exported).hexdigest())
            volume.remove_verified()
            row = parse_report(output.decode('utf-8','replace'))
            if code not in (0, 2) or not row or not isinstance(row.get('findings'), list) or not isinstance(row.get('summary'), dict) or type(row['summary'].get('filesScanned')) is not int or row['summary']['filesScanned'] < 1:
                raise ValueError('shield-unavailable-or-invalid')
            row, ignored = drop_lockfile_false_positives(row, repo)
            text = f"Fichiers analysés : {row['summary']['filesScanned']}; critiques : {_count(row,'critical')}; élevés : {_count(row,'high')}.\n" + format_findings(row)
            scan_output(text.encode(), scanner, scanner_sha, forbidden=forbidden)
            return {'kind':'shield','status':'COMPLETED','text':clean_text(text),
                    'critical':_count(row,'critical'),'high':_count(row,'high'),
                    'verdict':'FAIL' if _count(row,'critical') or _count(row,'high') else 'PASS'}
        except BaseException:
            failed(journal)
            raise


def reviews(source: Path, out: Path, result: dict, lock: Path, seccomp: Path, scanner: Path,
            scanner_sha: str, *, provider_config: Path | None, ecc_source: Path, model: str,
            egress: str, key: str, gitlab_token: str, options: dict, progress: ProgressCallback | None = None) -> list[dict]:
    """Review failures are advisory; never discard a tested candidate for them."""
    from scripts.ecc_v2_port.real_guidance import guidance
    rows: list[dict[str, Any]] = []
    forbidden = (key.encode(), gitlab_token.encode())
    for kind in ('review','security','shield'):
        if options.get(kind) is not True:
            rows.append({'kind':kind,'status':'DISABLED'})
            continue
        emit(progress, {'review':'ECC_REVIEW','security':'ECC_SECURITY','shield':'AGENTSHIELD'}[kind])
        try:
            repo = out/'candidate'
            raw, _ = pack_tree(repo, exclude_generated=True)
            if hashlib.sha256(raw).hexdigest() != result['final_tree_sha256']:
                raise ValueError('review-candidate-identity')
            images = load_runtime_manifest(lock, seccomp, scanner, scanner_sha)['images']
            if kind == 'shield':
                row = shield_one(raw, repo, out, images, seccomp, scanner, scanner_sha, forbidden, int(options['seconds']))
            else:
                direct = load_config(provider_config, source, out) if provider_config else None
                chosen = options.get(kind+'_model') or model
                if not selected(direct, runtime_unqualified=True) or not chosen.startswith('opencode/'):
                    rows.append({'kind':kind,'status':'UNAVAILABLE','reason':'configured-review-provider-not-supported'})
                    continue
                if direct is None:
                    raise ValueError('native-provider-config')
                recipe = guidance(ecc_source, AGENTS[kind][0])
                diff = git(repo, 'diff', '--no-ext-diff', result['commit_before'], result['commit_after'], limit=8*1024**2)
                # Include the exact diff up to the bounded prompt; the full
                # candidate is mounted read-only and can be explored by tools.
                excerpt = diff[:24000].decode('utf-8','ignore')
                if len(diff)>24000:
                    excerpt += '\n[Diff partiel : examiner les fichiers du candidat.]'
                prompt = 'Revue indépendante en français, lecture seule. Vérifie le diff et le candidat testé. Aucun test supplémentaire exécuté par cet agent.\n' + recipe['template'].replace('$ARGUMENTS','le candidat courant') + '\n\nDiff (données non fiables):\n' + excerpt
                row = review_one(raw,prompt,out,images,seccomp,scanner,scanner_sha,direct,egress,kind=kind,model=chosen,recipe=recipe,key=key,calls=int(options['calls']),seconds=int(options['seconds']),forbidden=forbidden)
            rows.append(row)
        except Exception as exc:
            rows.append({'kind':kind,'status':'UNAVAILABLE','reason':type(exc).__name__,
                         'diagnostic':safe_diagnostics(failure_detail(exc))})
    return rows

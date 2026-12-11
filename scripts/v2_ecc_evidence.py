"""Read compact WorkBuddy R10.8 evidence; never extract arbitrary paths.

The archive contains two native edit witnesses, not the three test journals.
This is local operator evidence, not an externally signed attestation.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import zipfile
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_ecc_hooks import identity, verify_probe
from opencode_pipeline.v2_image_lock import sha
from opencode_pipeline.v2_output_guard import validate_archive

PREFIX = 'evidence-r108/'
MAX_PACKAGE = 16 * 1024**2


def import_proof(archive: Path, expected_sha: str, lock: dict[str, Any], dest: Path) -> Path:
    """Import exactly the two witnessed stages, bound to the admitted lock."""
    if (not re.fullmatch('[a-f0-9]{64}', expected_sha) or archive.is_symlink()
            or not archive.is_file() or not 0 < archive.stat().st_size <= MAX_PACKAGE
            or dest.is_symlink() or not dest.is_dir() or any(dest.iterdir())
            or dest.stat().st_mode & 0o077):
        raise ValueError('ecc-evidence-input')
    with archive.open('rb') as stream:
        raw = stream.read(MAX_PACKAGE + 1)
    if len(raw) > MAX_PACKAGE or hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError('ecc-evidence-package-sha')
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        infos = z.infolist()
        if len(infos) > 128 or len({i.filename for i in infos}) != len(infos):
            raise ValueError('ecc-evidence-entries')

        def read(name: str) -> bytes:
            info = z.getinfo(PREFIX + name)
            mode = stat.S_IFMT(info.external_attr >> 16)
            if info.is_dir() or mode not in (0, stat.S_IFREG) or not 0 < info.file_size <= 2 * 1024**2:
                raise ValueError('ecc-evidence-entry')
            return z.read(info)

        def obj(name: str) -> dict[str, Any]:
            row = json.loads(read(name))
            if not isinstance(row, dict):
                raise ValueError('ecc-evidence-shape')
            return row

        summary = obj('03-check/pipeline-check.json')
        report_raw = read('03-check/report.json')
        report = json.loads(report_raw)
        stages = summary.get('stages')
        if (summary.get('schema') != 'r108-ecc-pipeline-check/1' or summary.get('status') != 'PASS'
                or summary.get('scope') != 'synthetic-pipeline-native-change-hooks'
                or summary.get('production_ready') is not False or summary.get('lock') != lock['content_key']
                or summary.get('source_sha256') != identity() or summary.get('test_codes') != [1, 0]
                or summary.get('report_sha256') != hashlib.sha256(report_raw).hexdigest()
                or not isinstance(stages, list) or len(stages) != 2 or not isinstance(report, dict)
                or report.get('schema') != 'r10-e2e/1' or report.get('status') != 'PASS'
                or report.get('scope') != 'SYNTHETIC' or report.get('native_ecc_hooks_requested') is not True
                or report.get('production_ready') is not False or report.get('promotion') is not False
                or report.get('red') != 1 or report.get('intermediate_test') != 1 or report.get('green') != 0
                or report.get('agent_exit') != 0 or report.get('fix_exit') != 0
                or report.get('autocorrection_attempts') != 1 or report.get('test_codes') != [1, 0]
                or report.get('calls') != [{'phase': 'dev', 'exit': 0}, {'phase': 'fix', 'exit': 0}]
                or any(not isinstance(report.get(k), str) or not re.fullmatch('[a-f0-9]{40}', report[k])
                       or summary.get(k) != report[k] for k in ('commit_before', 'commit_after'))
                or report['commit_before'] == report['commit_after']):
            raise ValueError('ecc-evidence-summary')
        if obj('02-resources/agent-image.lock.json') != lock:
            raise ValueError('ecc-evidence-lock')
        seen: set[str] = set()
        for phase, before, after, probe in zip(('dev', 'fix'), (b'red', b'amber'), (b'amber', b'green'), stages, strict=True):
            if not isinstance(probe, dict) or obj('05-probes/probe-' + phase + '.json') != probe:
                raise ValueError('ecc-evidence-probe')
            rid = probe.get('run')
            if not isinstance(rid, str) or not re.fullmatch('[a-f0-9]{24}', rid) or rid in seen:
                raise ValueError('ecc-evidence-run')
            seen.add(rid)
            folder = dest / rid
            folder.mkdir(mode=0o700)
            for name in ('evidence.json', 'checkpoint.json', 'run-state.json', 'verified-export.tar'):
                file = folder / name
                file.write_bytes(read('04-stages/' + phase + '/' + name))
                file.chmod(0o600)
            checkpoint = json.loads((folder / 'checkpoint.json').read_bytes())
            journal = json.loads((folder / 'run-state.json').read_bytes())
            evidence = json.loads((folder / 'evidence.json').read_bytes())
            export = folder / 'verified-export.tar'
            evidence_sha = sha(folder / 'evidence.json')
            baseline = checkpoint.get('baseline', {})
            guard = evidence.get('guard', {})
            session = evidence.get('session', {})
            entries = {e.name: e.data for e in validate_archive(export.read_bytes()) if e.data is not None}
            if (journal.get('schema') != 'v2-run-state/1' or journal.get('run_id') != rid
                    or journal.get('state') != 'REMOVED' or journal.get('evidence_sha256') != evidence_sha
                    or journal.get('checkpoint_sha256') != sha(folder / 'checkpoint.json')
                    or checkpoint.get('schema') != 'r10-recovery/1' or checkpoint.get('run_id') != rid
                    or checkpoint.get('lock_key') != lock['content_key'] or checkpoint.get('evidence_sha256') != evidence_sha
                    or checkpoint.get('export_sha256') != sha(export) or evidence.get('export_sha256') != sha(export)
                    or baseline.get('manifest') != {'canary.txt': hashlib.sha256(before).hexdigest()}
                    or entries != {'canary.txt': after} or evidence.get('schema') != 'r10-run/1'
                    or session.get('independent_reader') is not True or session.get('sessions') != 1 or session.get('tools') != 1
                    or guard.get('manifest') != {'canary.txt': hashlib.sha256(after).hexdigest()}
                    or guard.get('removed') != [] or guard.get('modes') != baseline.get('modes')):
                raise ValueError('ecc-evidence-stage')
            file = dest / ('probe-' + phase + '.json')
            file.write_text(json.dumps(probe, sort_keys=True))
            file.chmod(0o600)
            verify_probe(file, lock)
        if obj('05-probes/probe.json') != stages[1]:
            raise ValueError('ecc-evidence-final-probe')
    return dest / 'probe-fix.json'

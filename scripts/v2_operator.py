"""Explicit V2 operator entrypoint. No fallback, no implicit paid calls."""
from __future__ import annotations

import argparse
import json
import sys
import traceback
import zipfile
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_progress import snapshot


def preflight(lock: Path, seccomp: Path, scanner: Path, scanner_sha: str, ecc_source: Path) -> dict[str, Any]:
    """Read-only check of already-admitted resources; no test or provider run."""
    from opencode_pipeline.v2_docker import Docker
    from opencode_pipeline.v2_image_lock import load_lock
    from scripts.ecc_v2_port.real_guidance import guidance

    result: dict[str, Any] = {"status": "MISSING", "ecc_guidance": False, "lock": False, "images": {},
              "production_ready": False, "native_ecc_in_pipeline": False}
    try:
        guidance(ecc_source, "tdd")
        result["ecc_guidance"] = True
        admitted = load_lock(lock, seccomp, scanner, scanner_sha)
        result["lock"] = True
        docker = Docker()
        for role, image in admitted["images"].items():
            try:
                docker.image(image["image_id"])
                result["images"][role] = "PRESENT"
            except (OSError, RuntimeError, ValueError):
                result["images"][role] = "MISSING_OR_MISMATCH"
        if len(result["images"]) == 4 and all(v == "PRESENT" for v in result["images"].values()):
            result["status"] = "RESOURCES_PRESENT"
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        result["error_type"] = type(exc).__name__
    return result

PAGE = '''<!doctype html><html lang="fr"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenCode V2 — Pilot</title><style>
body{font:16px system-ui,sans-serif;max-width:620px;margin:24px auto;padding:0 16px;color:#17212c;background:#f7f9fb}
h1{font-size:24px} section{background:white;border:1px solid #dce3eb;border-radius:12px;padding:16px;margin:16px 0}
li{margin:9px 0} small{color:#536475} #phase{font-weight:700;font-size:24px}
</style><h1>OpenCode V2 — Pilot</h1><p>ECC : recettes vérifiées ; les hooks natifs optionnels ont leurs preuves séparées.</p>
<section><small id="eccmode">Mode ECC</small><p></p><small>Dernière étape enregistrée</small><p id="phase">Chargement…</p><small id="stamp"></small></section>
<section><h2>Historique des étapes</h2><ol id="history"></ol></section>
<p id="notice">Lecture seule. Aucun accès aux agents, secrets ou commandes.</p>
<script>
const labels={STARTING:'Démarrage',ISSUE_ADMISSION:'Admission GitLab',ADMISSION:'Admission du dépôt',DEVELOPMENT:'Développement',TESTS:'Tests',CORRECTION:'Autocorrection',RETEST:'Nouveaux tests',COMMIT:'Commit',BUNDLE:'Bundle de revue',DRAFT_PUBLICATION:'Publication du brouillon',LOCAL_PASS:'Pilote local réussi',DRAFT_PASS:'Brouillon vérifié',FAIL:'Échec',INTERRUPTED:'Interrompu'};
async function refresh(){try{const r=await fetch('/status',{cache:'no-store'});if(!r.ok)throw Error();const s=await r.json();
document.getElementById('phase').textContent=labels[s.phase]||'Inconnu';
document.getElementById('eccmode').textContent=s.ecc_mode==='native_hooks_requested'?'Hooks natifs demandés (preuve séparée)':'Recettes ECC seules';
document.getElementById('stamp').textContent=new Date(s.updated*1000).toLocaleString()+' — dernière observation, pas un signal de vie';
const l=document.getElementById('history');l.replaceChildren();for(const e of s.history){const i=document.createElement('li');i.textContent=(labels[e.phase]||'Inconnu')+' · '+new Date(e.at*1000).toLocaleTimeString();l.append(i);}
}catch{document.getElementById('phase').textContent='État indisponible';document.getElementById('stamp').textContent='';}}
refresh();setInterval(refresh,2500);
</script></html>'''.encode()


def serve(root: Path, port: int, *, reader: Callable[[Path], dict[str, Any]] = snapshot,
          page: bytes = PAGE) -> None:
    # A local trusted operator may tunnel this loopback port over SSH. Do not
    # expose directly to the public Internet, a Docker network or an agent.
    reader(root)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            if self.headers.get('Host') not in (f'127.0.0.1:{port}', f'localhost:{port}'):
                self.send_error(403)
                return
            if self.path == '/':
                raw, kind = page, 'text/html; charset=utf-8'
            elif self.path == '/status':
                try:
                    raw = json.dumps(reader(root), allow_nan=False).encode()
                except (OSError, ValueError):
                    self.send_error(503)
                    return
                kind = 'application/json'
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(raw)

    with HTTPServer(('127.0.0.1', port), Handler) as server:
        print(f'Local read-only monitor: http://127.0.0.1:{port}', flush=True)
        server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ('ecc-run', 'ecc-issue-run'):
        # Explicit ECC route: native hooks are mandatory, no advisory fallback.
        if not any(a == '--ecc-joint-evidence' or a.startswith('--ecc-joint-evidence=') for a in args[1:]):
            raise SystemExit('ecc-run requires --ecc-joint-evidence and --ecc-evidence-sha256')
        args[0] = args[0].removeprefix('ecc-')
    if args and args[0] in ('run', 'issue-run', 'recover-publication'):
        # All admission/credential/publication flags remain owned by the
        # existing CLI. In particular no authorization flags are synthesized.
        from scripts.v2_real_git import main as pilot
        if args[0] != 'recover-publication' and not any(a == '--ecc-command' or a.startswith('--ecc-command=') for a in args):
            args += ['--ecc-command', 'tdd']
        try:
            return pilot(args)
        except Exception as exc:
            # No raw exception, arguments, source text or environment: these
            # may contain credentials or task content. Report trusted code
            # locations only, including failures before the pilot emits JSON.
            root = Path(__file__).resolve().parents[1]
            frames = []
            for frame in traceback.extract_tb(exc.__traceback__):
                try:
                    relative = Path(frame.filename).resolve().relative_to(root)
                except (OSError, ValueError):
                    continue
                if relative.parts[0] in ('scripts', 'opencode_pipeline'):
                    frames.append(f'{relative.as_posix()}:{frame.lineno}')
            result = {'status': 'FAIL', 'published': False, 'production_ready': False,
                      'error_type': type(exc).__name__, 'error_location': frames[-1] if frames else None}
            from opencode_pipeline.v2_failure_detail import (
                failure_detail,
                safe_diagnostics,
            )
            detail = safe_diagnostics(failure_detail(exc))
            # Expose only allowlisted, internal resume-admission reason codes.
            if detail.get('reason', '').startswith('acceptance-resume-gates-required-'):
                result['failure_detail'] = detail
            print(json.dumps(result, sort_keys=True))
            return 1
    p = argparse.ArgumentParser(description=__doc__, epilog='ecc-run / ecc-issue-run: real pilot with mandatory joint evidence; run / issue-run: existing optional native hooks. Same flags as scripts.v2_real_git; ECC tdd recipe by default (requires --ecc-source).')
    sub = p.add_subparsers(dest='action', required=True)
    monitor = sub.add_parser('monitor', help='Serve a redacted progress file on loopback only')
    monitor.add_argument('--directory', type=Path, required=True)
    monitor.add_argument('--port', type=int, default=8787)
    status = sub.add_parser('status', help='Print redacted current phase')
    status.add_argument('--directory', type=Path, required=True)
    check = sub.add_parser('check', help='Check existing ECC export and admitted Docker resources without new qualification')
    for name in ('lock', 'seccomp', 'scanner', 'ecc-source'):
        check.add_argument('--' + name, type=Path, required=True)
    check.add_argument('--scanner-sha256', required=True)
    probe = sub.add_parser('ecc-native-check', help='One offline native ECC hook check with existing admitted roles')
    for name in ('out', 'lock', 'seccomp', 'scanner'):
        probe.add_argument('--' + name, type=Path, required=True)
    probe.add_argument('--scanner-sha256', required=True)
    joint = sub.add_parser('ecc-pipeline-check', help='One offline development, failing test, correction and commit with native ECC hooks')
    for name in ('out', 'lock', 'seccomp', 'scanner'):
        joint.add_argument('--' + name, type=Path, required=True)
    joint.add_argument('--scanner-sha256', required=True)
    a = p.parse_args(args)
    if a.action == 'ecc-pipeline-check':
        from scripts.v2_ecc_pipeline_check import check_pipeline
        result = check_pipeline(a.out.resolve(), a.lock.resolve(), a.seccomp.resolve(), a.scanner.resolve(), a.scanner_sha256)
        print(json.dumps(result, sort_keys=True))
        return int(result['status'] != 'PASS')
    if a.action == 'ecc-native-check':
        from scripts.v2_ecc_native_check import probe_hooks
        result = probe_hooks(a.out.resolve(), a.lock.resolve(), a.seccomp.resolve(), a.scanner.resolve(), a.scanner_sha256)
        print(json.dumps(result, sort_keys=True))
        return int(result['status'] != 'PASS')
    if a.action == 'check':
        row = preflight(a.lock, a.seccomp, a.scanner, a.scanner_sha256, a.ecc_source)
        print(json.dumps(row, sort_keys=True))
        return int(row['status'] != 'RESOURCES_PRESENT')
    if a.action == 'status':
        print(json.dumps(snapshot(a.directory.absolute()), sort_keys=True))
    else:
        if not 1024 <= a.port <= 65535:
            p.error('invalid port')
        serve(a.directory.absolute(), a.port)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

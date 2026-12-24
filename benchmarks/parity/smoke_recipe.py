"""One synthetic V1 end-to-end smoke recipe (explicit opt-in, never a campaign).

Run on a dedicated Linux Docker host with the reviewed offline image and a
fresh cgroup parent. Preparing the recipe alone invokes no container or agent.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from benchmarks.parity import sandbox
from benchmarks.parity.delivery_evidence import inspect_delivery
from benchmarks.parity.schema import digest, plan, read_json, valid_id
from scripts.safe_git import _bounded_git

REPO = 'benchfixture'
TASK = 'smoke'
CRITERION = (b'from pathlib import Path\nimport sys\nroot = Path(sys.argv[1])\n'
             b'paths = {p.relative_to(root).as_posix() for p in root.rglob("*")}\n'
             b'raise SystemExit(0 if paths == {"result.txt"} and '
             b'(root / "result.txt").read_bytes() == b"new\\n" else 1)\n')


def prepare(root: Path, image: str, *, repo: str = REPO) -> dict:
    if repo not in (REPO, "fixture-backend", "fixture-frontend"):
        raise ValueError("synthetic repository required")
    if root.absolute() != root.resolve():
        raise ValueError('fresh canonical private recipe directory required')
    sandbox._separate(root, Path(__file__).resolve().parents[2])
    if not sandbox._IMAGE.fullmatch(image):
        raise ValueError('immutable local image ID required')
    root.mkdir(mode=0o700, exist_ok=False)
    source = root / 'source'
    corpus = root / 'corpus'
    source.mkdir(mode=0o700)
    corpus.mkdir(mode=0o700)
    _bounded_git(('init',), source)
    _bounded_git(('symbolic-ref', 'HEAD', 'refs/heads/main'), source)
    (source / 'result.txt').write_bytes(b'old\n')
    _bounded_git(('add', '--', 'result.txt'), source)
    _bounded_git(('-c', 'user.name=Bench fixture', '-c', 'user.email=fixture@example.invalid',
                  'commit', '-m', 'synthetic starting point'), source)
    commit = _bounded_git(('rev-parse', 'HEAD'), source).strip()
    raw = (f'---\nrepos: {repo}\n---\n## Description\nSynthetic smoke\n'
           '## Prompt\nReplace only result.txt with new followed by a newline.\n').encode()
    (corpus / f'{TASK}.md').write_bytes(raw)
    (corpus / 'verify.py').write_bytes(CRITERION)
    acceptance = [{'path': 'result.txt', 'sha256': hashlib.sha256(b'new\n').hexdigest()}]
    manifest = plan({'schema': 'bench-corpus/v2', 'synthetic': True, 'tasks': [
        {'id': TASK, 'category': 'correction-simple', 'commit': commit,
         'task_file': f'{TASK}.md', 'task_sha256': hashlib.sha256(raw).hexdigest(),
         'acceptance': acceptance, 'criteria_sha256': digest(acceptance)}]}, corpus, 42, 5, ('v1',))
    (root / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    launch = sandbox.prepare_v1(manifest, corpus, manifest['runs'][0]['id'], source,
                                root / 'run', 'docs', image)
    return {'manifest': manifest, 'launch': launch}


def execute(root: Path, prepared: dict, image: str, delegation: Path, timeout: int) -> dict:
    manifest = prepared['manifest']
    launch = prepared['launch']
    run = root / 'run'
    report: dict = {'schema': 'bench-v1-smoke/v1', 'synthetic': True, 'campaign_admissible': False,
                    'smoke_passed': False, 'stage': 'v1'}
    try:
        diagnostic = sandbox.run_v1_diagnostic(launch, run, delegation, timeout)
        report['diagnostic'] = diagnostic
        if diagnostic['offline_diagnostic_passed'] is not True:
            return report
        report['stage'] = 'delivery'
        history = read_json(run / 'state', '.pipeline-history.jsonl')
        run_id = history.get('run_id')
        if not isinstance(run_id, str) or not valid_id(run_id):
            raise ValueError('valid V1 run ID required')
        delivery = inspect_delivery(manifest, root / 'corpus', launch['repetition_id'], root / 'source',
                                    REPO, run / 'data', run / 'state', run_id)
        report['delivery'] = delivery
        if delivery['content_replay']['criteria_passed'] is not True:
            return report
        report['stage'] = 'functional'
        functional = sandbox.run_functional(root / 'source', manifest['corpus']['tasks'][0],
                                             run / 'data' / 'results' / TASK, root / 'functional',
                                             root / 'corpus' / 'verify.py', hashlib.sha256(CRITERION).hexdigest(),
                                             image, timeout, patch_name=delivery['metrics']['patch_name'])
        report['functional'] = functional
        report['smoke_passed'] = functional['functional_exit_success'] is True
        return report
    finally:
        # Preserve partial evidence on failure; never turn it into a pass.
        (root / 'smoke.json').write_text(json.dumps(report, indent=2) + '\n')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--image', required=True)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--cgroup-delegate', type=Path)
    parser.add_argument('--timeout', type=int, default=900)
    args = parser.parse_args()
    if args.execute != (args.cgroup_delegate is not None) or not 1 <= args.timeout <= 3600:
        parser.error('execution requires a dedicated cgroup parent and bounded timeout')
    root = args.out.absolute()
    prepared = prepare(root, args.image)
    if args.execute:
        assert args.cgroup_delegate is not None
        result = execute(root, prepared, args.image, args.cgroup_delegate, args.timeout)
        if not result['smoke_passed']:
            raise SystemExit('Synthetic smoke failed; inspect smoke.json; campaign remains disabled.')
    print('Synthetic recipe only; campaign admission remains disabled.')


if __name__ == '__main__':
    main()

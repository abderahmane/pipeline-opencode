"""Offline campaign coordinator. The CLI cannot invoke an AI or a forge."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from collections.abc import Callable
from pathlib import Path

from benchmarks.parity.collect import collect
from benchmarks.parity.report import markdown, report
from benchmarks.parity.schema import plan, read_json, validate_manifest, validate_run

Executor = Callable[[dict, Path], None]


def write_once(path: Path, data: str) -> None:
    """Atomic publication without replacing a completed record."""
    tmp = path.with_name(path.name + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp, path, follow_symlinks=False)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        tmp.unlink()


def json_text(data: dict) -> str:
    return json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + '\n'


def campaign(manifest: dict, corpus_root: Path, output: Path, executor: Executor,
             canaries: tuple[bytes, ...] = ()) -> dict:
    validate_manifest(manifest, corpus_root)
    if not manifest['corpus']['synthetic']:
        raise ValueError('real campaigns not enabled: corpus approval, cost ceiling and isolation adapter required')
    repository = Path(__file__).resolve().parents[2]
    if output.absolute() != output.resolve() or repository in (output, *output.parents):
        raise ValueError('output must be outside the source repository without symlinks')
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    if output.stat().st_mode & 0o077:
        raise ValueError('private campaign directory required')
    fd = os.open(output / '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _campaign_locked(manifest, output, executor, canaries)
    finally:
        os.close(fd)


def _campaign_locked(manifest: dict, output: Path, executor: Executor,
                     canaries: tuple[bytes, ...]) -> dict:
    manifest_path = output / 'manifest.json'
    if manifest_path.exists():
        if read_json(output, 'manifest.json') != manifest:
            raise ValueError('campaign manifest mismatch')
    else:
        write_once(manifest_path, json_text(manifest))
    rows = []
    if (output / 'STOP').exists():
        raise ValueError('campaign stopped; human investigation required')
    for run in manifest['runs']:
        name = run['id']  # validated segments; ':' avoids ambiguous concatenation
        row_path = output / f'{name}.json'
        evidence = output / name
        if row_path.exists():
            row = read_json(output, row_path.name)
            validate_run(row, manifest)
            if row['id'] != run['id'] or row != collect(manifest, run, evidence, canaries):
                raise ValueError('persisted run evidence mismatch')
        else:
            if evidence.exists():
                # An interrupted external attempt is never replayed automatically.
                raise ValueError('unfinished attempt; review evidence before starting a new campaign')
            evidence.mkdir(mode=0o700)
            try:
                executor(run, evidence)
                row = collect(manifest, run, evidence, canaries)
                write_once(row_path, json_text(row))
            except Exception:
                write_once(output / 'STOP', 'execution or evidence rejected\n')
                raise
        rows.append(row)
        if row['status'] == 'security-stop':
            write_once(output / 'STOP', 'security observation failed\n')
            raise ValueError('security observation failed; campaign stopped')
    result = report(manifest, rows)
    for name, content in (('report.json', json_text(result)), ('report.md', markdown(result))):
        path = output / name
        if path.exists():
            if path.is_symlink() or path.read_text(encoding='utf-8') != content:
                raise ValueError('existing report mismatch')
        else:
            write_once(path, content)
    return result


def fake_executor(run: dict, evidence: Path) -> None:
    """Explicit test double, not a fake real measurement."""
    candidate = evidence / 'candidate'
    candidate.mkdir(mode=0o700)
    write_once(candidate / 'result.txt', 'accepted\n')
    write_once(evidence / 'candidate.patch', 'synthetic fixture, not a Git patch\n')
    write_once(evidence / 'history.json', json_text({
        'run_id': run['id'], 'dry_run': False, 'duration_sec': 10 + run['repetition'],
        'ai': {'calls': 2, 'retries': 0, 'failed': 0, 'timeouts': 0, 'total_sec': 5},
    }))
    write_once(evidence / 'observation.json', json_text({
        'run_id': run['id'], 'violations': 0, 'tree_restored': True, 'active_sessions': 0,
    }))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--synthetic', action='store_true', required=True)
    args = parser.parse_args()
    root = args.corpus.absolute().parent
    corpus = read_json(root, args.corpus.name)
    if corpus.get('synthetic') is not True:
        parser.error('only explicitly synthetic fixtures are enabled')
    manifest = plan(corpus, root, args.seed, 5, ('fake-a', 'fake-b'))
    campaign(manifest, root, args.out.absolute(), fake_executor)


if __name__ == '__main__':
    main()

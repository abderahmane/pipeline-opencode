"""Offline ECC compatibility observations, not a promotion or qualification gate."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, cast

AGENT = 'sha256:ceb4611f534981fd8d40c128962a0ffa6cf6f02e5d31fc51ffce0a88e892e1c5'
BINARY_SHA = '9e0cb0e096666f955c3f72d1b517fd2cb5cca65c2876e1012492d955fc974a7b'
ECC = '/opt/npm-tools/node_modules/ecc-universal'
PROBE = r'''set -eu
mode="$1"
exe="$2"
mkdir -p /tmp/ecc-probe /home/node/.config/opencode
cd /tmp/ecc-probe
git init -q
printf 'def add(a,b): return a+b\n' > example.py
# Only image-installed assets, never the operator's home or project.
export HOME=/home/node OPENCODE_CONFIG_DIR=/opt/ecc/opencode
export XDG_CONFIG_HOME=/home/node/.config XDG_DATA_HOME=/home/node/.local/share
export XDG_STATE_HOME=/home/node/.local/state XDG_CACHE_HOME=/home/node/.cache
unset OPENCODE_CONFIG_CONTENT OPENCODE_CONFIG OPENCODE_RUNTIME
printf '\n=== version ===\n'
version=$(timeout 20 "$exe" --version)
printf '%s\n' "$version"
case "$mode:$version" in
  v1:1.18.34|v1:'opencode v1.18.34'|v2:2.3.0|v2:'opencode v2.3.0') ;;
  *) echo 'Unexpected runtime version'; exit 2;;
esac
node -p '"ECC installed: " + require("/opt/npm-tools/node_modules/ecc-universal/package.json").version'
test "$(node -p 'require("/opt/npm-tools/node_modules/ecc-universal/package.json").version')" = 2.2.3
printf '\n=== ECC files present (not evidence of execution) ===\n'
for d in command commands agent agents skill skills plugin plugins tools; do
  if [ -d "$OPENCODE_CONFIG_DIR/$d" ]; then
    printf '%s: ' "$d"
    find "$OPENCODE_CONFIG_DIR/$d" -type f | wc -l
  fi
done
observe() {
  label=$1; shift
  printf '\n=== %s ===\n' "$label"
  rc=0
  timeout 75 "$exe" "$@" > /tmp/observation.out 2>/tmp/observation.err || rc=$?
  printf 'exit=%s stdout_bytes=%s stderr_bytes=%s\n' "$rc" "$(wc -c </tmp/observation.out)" "$(wc -c </tmp/observation.err)"
  # Do not disclose config values, provider credentials, or arbitrary logs.
  python3 - "$label" <<'PYCODE'
import json, pathlib, re, sys
out = pathlib.Path('/tmp/observation.out').read_text(errors='replace')
err = pathlib.Path('/tmp/observation.err').read_text(errors='replace')
for token in ('PluginModule.LoadError', 'failed to load plugin', 'SchemaError', 'Cannot find module', 'Cannot find package', 'EACCES', 'EROFS', 'ECONNREFUSED', 'Plugin.define'):
    if token.lower() in (out+'\n'+err).lower():
        print('diagnostic:', token)
try:
    data = json.loads(out)
except ValueError:
    print('json_output: no')
else:
    print('json_output:', type(data).__name__)
    if isinstance(data,dict):
        print('config_sections:', ','.join(sorted(k for k in data if k in {'plugin','plugins','command','commands','agent','agents','skills','tools','permissions','policies'})))
    names = ('plan','tdd','code-review','security','build-fix')
    for name in names:
        print('mentions_command_'+name+':', bool(re.search(r'"'+re.escape(name)+r'"',out)))
PYCODE
}
if [ "$mode" = v1 ]; then
  observe config debug config
else
  observe config debug config --standalone
  observe agents debug agents --standalone
  observe plugin_list plugin list --builtin
fi
printf '\nObservations only; loading, hooks, tools and memory not qualified.\n'
'''


def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(['docker', *args], check=True, **kwargs)


def image_id(ref: str) -> str:
    result = run(['image', 'inspect', '--format', '{{.Id}}', ref], capture_output=True, text=True, timeout=30)
    value = result.stdout.strip()
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', value):
        raise ValueError('Unexpected image identifier')
    return cast(str, value)


def probe_args(image: str, name: str, mode: str, binary: Path | None) -> list[str]:
    args = ['run', '--rm', '-i', '--name', name, '--network', 'none', '--read-only',
            '--user', '1000:1000', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--pids-limit', '128', '--memory', '2g',
            '--tmpfs', '/tmp:rw,exec,nosuid,nodev,mode=1777,size=512m',
            '--tmpfs', '/home/node:rw,exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=512m']
    exe = '/usr/local/bin/opencode'
    if binary is not None:
        exe = '/opt/opencode-v2-ecc-probe'
        args += ['--mount', f'type=bind,source={binary},target={exe},readonly']
    return args + ['--entrypoint', '/bin/sh', image, '-s', '--', mode, exe]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--v1-image', default='opencode-pipeline:latest')
    parser.add_argument('--out', type=Path, default=Path.home() / 'Downloads')
    parser.add_argument('--export-ecc', action='store_true', help='Export only published ECC package files, no personal config')
    args = parser.parse_args()
    out = Path(tempfile.mkdtemp(prefix='R102C-ECC-', dir=args.out.resolve()))
    print(f'Reports: {out}', flush=True)
    containers = []
    try:
        v1, v2 = image_id(args.v1_image), image_id(AGENT)
        if v2 != AGENT or v1 == v2:
            raise ValueError('Wrong image identity')
        (out / 'images.json').write_text(json.dumps({'v1': v1, 'v2': v2}, indent=2))
        with tempfile.TemporaryDirectory(prefix='binary-', dir=out) as temp:
            binary = Path(temp) / 'opencode'
            cid = run(['create', '--network', 'none', v2], capture_output=True, text=True, timeout=30).stdout.strip()
            containers.append(cid)
            run(['cp', f'{cid}:/usr/local/bin/opencode', str(binary)], timeout=120)
            with binary.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if digest != BINARY_SHA:
                raise ValueError(f'V2 binary SHA256 mismatch: {digest}')
            binary.chmod(0o555)
            print(f'V2 binary SHA256 verified: {digest}', flush=True)
            for mode, mounted in [('v1', None), ('v2', binary)]:
                name = 'ecc-probe-' + out.name.lower() + '-' + mode
                containers.append(name)
                print(f'Observing {mode} (no network or provider calls)', flush=True)
                with (out / f'{mode}.log').open('wb') as log:
                    result = subprocess.run(['docker', *probe_args(v1, name, mode, mounted)],
                                            input=PROBE.encode(), stdout=log, stderr=subprocess.STDOUT, timeout=300)
                print(f'{mode} exit={result.returncode}; see {mode}.log', flush=True)
            if args.export_ecc:
                # The package comes from the immutable V1 image, not from a mounted home.
                name = run(['create', '--network', 'none', v1], capture_output=True, text=True, timeout=30).stdout.strip()
                containers.append(name)
                with tempfile.TemporaryDirectory(prefix='source-', dir=out) as src:
                    p = Path(src)
                    for part in ('.opencode', 'scripts', 'package.json'):
                        run(['cp', f'{name}:{ECC}/{part}', str(p / part)], timeout=120)
                    # Refuse external links; do not dereference or archive any symlink.
                    for item in p.rglob('*'):
                        if item.is_symlink() and not item.resolve().is_relative_to(p):
                            raise ValueError('External ECC source link; export refused')
                    import zipfile
                    with zipfile.ZipFile(out / 'ecc-source.zip', 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                        for item in sorted(p.rglob('*')):
                            if item.is_symlink() or not item.is_file() or 'node_modules' in item.parts:
                                continue
                            archive.write(item, item.relative_to(p))
        print('Diagnostic complete; no functional PASS is inferred.', flush=True)
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'Diagnostic incomplete: {exc}', flush=True)
        return 1
    finally:
        for name in reversed(containers):
            try:
                subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=30, check=False)
            except (OSError, subprocess.SubprocessError):
                pass


if __name__ == '__main__':
    raise SystemExit(main())

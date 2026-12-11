"""R10.3 isolated ECC port exercise with the two existing local Docker images."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import tempfile
import zipfile
from pathlib import Path

from v2_ecc_mac_probe import AGENT, BINARY_SHA, image_id, probe_args, run

BOOT = r'''set -eu
export HOME=/home/node XDG_CONFIG_HOME=/home/node/.config XDG_DATA_HOME=/home/node/.local/share
export XDG_STATE_HOME=/home/node/.local/state XDG_CACHE_HOME=/home/node/.cache
export ECC_V2_PORT_EXPERIMENT=1
unset OPENCODE_CONFIG_CONTENT OPENCODE_CONFIG OPENCODE_RUNTIME
mkdir -p "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME"
case "$(/opt/opencode-v2-ecc-probe --version)" in 'opencode v2.3.0'|2.3.0) ;; *) exit 2;; esac
python3 - <<'PYCODE'
import hashlib,json,pathlib
r=pathlib.Path('/opt/npm-tools/node_modules/ecc-universal')
assert json.loads((r/'package.json').read_text())['version']=='2.2.3'
manifest=json.loads(pathlib.Path('/opt/ecc-port/source-sha256.json').read_text())
for name,sha in manifest.items():
    assert hashlib.sha256((r/name).read_bytes()).hexdigest()==sha,name
print('ECC original source identities verified:',len(manifest),flush=True)
PYCODE
exec python3 /opt/ecc-port/native_smoke.py
'''


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workflows', action='store_true', help='R10.4 priority commands, skill and restart proof')
    parser.add_argument('--v1-image', default='opencode-pipeline')
    parser.add_argument('--out', type=Path, default=Path.home()/'Downloads')
    args = parser.parse_args()
    out = Path(tempfile.mkdtemp(prefix='R104-ECC-' if args.workflows else 'R103-ECC-', dir=args.out.resolve()))
    archive = out.with_suffix('.zip')
    print(f'Reports: {out}', flush=True)
    port = Path(__file__).resolve().parent/'ecc_v2_port'
    containers: list[str] = []
    rc = 1
    try:
        v1, v2 = image_id(args.v1_image), image_id(AGENT)
        if v2 != AGENT or v1 == v2:
            raise ValueError('Unexpected image identity')
        (out/'images.json').write_text(json.dumps({'v1':v1,'v2':v2,'binary_sha256':BINARY_SHA},indent=2))
        with tempfile.TemporaryDirectory(prefix='binary-',dir=out) as tmp:
            binary = Path(tmp)/'opencode'
            cid = run(['create','--network','none',v2],capture_output=True,text=True,timeout=30).stdout.strip()
            containers.append(cid)
            run(['cp',f'{cid}:/usr/local/bin/opencode',str(binary)],timeout=120)
            with binary.open('rb') as stream:
                digest = hashlib.file_digest(stream,'sha256').hexdigest()
            if digest != BINARY_SHA:
                raise ValueError('OpenCode binary SHA256 mismatch')
            binary.chmod(0o555)
            name = 'ecc-r103-'+out.name.lower()
            containers.append(name)
            command = probe_args(v1,name,'v2',binary)
            at = command.index('--entrypoint')
            command[at:at] = ['--mount',f'type=bind,source={port},target=/opt/ecc-port,readonly']
            with (out/'native.log').open('wb') as log:
                result = subprocess.run(['docker',*command],input=(('export ECC_V2_WORKFLOWS=1\n' if args.workflows else '')+BOOT).encode(),stdout=log,stderr=subprocess.STDOUT,timeout=280 if args.workflows else 220)
                rc = result.returncode
            print(f'Native offline exercise exit={rc}; see native.log',flush=True)
    except (OSError,ValueError,subprocess.SubprocessError) as exc:
        (out/'host-error.txt').write_text(str(exc)+'\n')
        print(f'Incomplete: {exc}',flush=True)
        rc = 1
    finally:
        for name in reversed(containers):
            try:
                subprocess.run(['docker','rm','-f',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,check=False)
            except (OSError,subprocess.SubprocessError):
                pass
        with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED) as z:
            for p in sorted(out.iterdir()):
                if p.is_file():
                    z.write(p,p.name)
        print(f'Evidence ZIP: {archive}',flush=True)
    return rc


if __name__ == '__main__':
    raise SystemExit(main())

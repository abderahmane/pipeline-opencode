#!/bin/sh
set -eu
# No operator prompts, credentials, arbitrary project or provider.
if [ "$#" -ne 0 ]; then
    echo 'R10.5 candidate: offline exercise only' >&2
    exit 2
fi
export HOME=/home/node XDG_CONFIG_HOME=/home/node/.config XDG_DATA_HOME=/home/node/.local/share
export XDG_STATE_HOME=/home/node/.local/state XDG_CACHE_HOME=/home/node/.cache
export ECC_V2_PORT_EXPERIMENT=1 ECC_V2_WORKFLOWS=1 ECC_V2_PACKAGED=1
unset OPENCODE_CONFIG_CONTENT OPENCODE_CONFIG OPENCODE_RUNTIME
mkdir -p "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME"
python3 - <<'PYCODE'
import hashlib,json,pathlib
p=pathlib.Path('/opt/opencode-v2-ecc-probe')
if hashlib.sha256(p.read_bytes()).hexdigest()!='9e0cb0e096666f955c3f72d1b517fd2cb5cca65c2876e1012492d955fc974a7b':
    raise ValueError('OpenCode binary identity')
r=pathlib.Path('/opt/npm-tools/node_modules/ecc-universal')
manifest=json.loads(pathlib.Path('/opt/ecc-port/source-sha256.json').read_text())
for name,sha in manifest.items():
    if hashlib.sha256((r/name).read_bytes()).hexdigest()!=sha:
        raise ValueError('ECC source identity: '+name)
print('ECC original source identities verified:',len(manifest),flush=True)
PYCODE
exec python3 /opt/ecc-port/native_smoke.py

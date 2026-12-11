"""Build and exercise an isolated R10.5 ECC image from existing local images."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .v2_ecc_mac_probe import AGENT, BINARY_SHA, image_id, probe_args, run
else:
    if __package__:
        from .v2_ecc_mac_probe import AGENT, BINARY_SHA, image_id, probe_args, run
    else:
        from v2_ecc_mac_probe import AGENT, BINARY_SHA, image_id, probe_args, run

PORT = Path(__file__).resolve().parent/'ecc_v2_port'


def build_context(target: Path) -> None:
    dest = target/'port'
    dest.mkdir()
    # Only explicit build inputs; never send the repository, env or user home.
    files = ('boot-r105.sh', 'bridge.mjs', 'catalog.py', 'catalog-sha256.json', 'index.js',
             'memory.mjs', 'native_smoke.py', 'package.json', 'source-sha256.json',
             'workflow_probe.mjs', 'workflows.py', 'vault.mjs', 'vault-sha256.json')
    for name in files:
        shutil.copyfile(PORT/name, dest/name)
    (dest/'tools').mkdir()
    for name in ('check-coverage', 'dependency-analyzer', 'format-code', 'git-summary',
                 'lint-check', 'run-tests', 'security-audit'):
        shutil.copyfile(PORT/'tools'/f'{name}.mjs', dest/'tools'/f'{name}.mjs')
    shutil.copyfile(PORT/'Dockerfile.r105', target/'Dockerfile')


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--v1-image', default='opencode-pipeline')
    p.add_argument('--out', type=Path, default=Path.home()/'Downloads')
    args = p.parse_args()
    out = Path(tempfile.mkdtemp(prefix='R105-ECC-', dir=args.out.resolve()))
    archive = out.with_suffix('.zip')
    base_tag = 'opencode-r105-local-base:'+out.name.lower()
    image_tag = 'opencode-v2-ecc-r105:'+out.name.lower()
    container = 'ecc-'+out.name.lower()
    source_container = None
    created_base = False
    rc = 1
    print(f'Reports: {out}', flush=True)
    try:
        v1, v2 = image_id(args.v1_image), image_id(AGENT)
        if v1 == v2 or v2 != AGENT:
            raise ValueError('image identity')
        with tempfile.TemporaryDirectory(prefix='context-', dir=out) as tmp:
            ctx = Path(tmp)
            build_context(ctx)
            source_container = run(['create','--network','none',v2],capture_output=True,text=True,timeout=30).stdout.strip()
            binary = ctx/'opencode'
            run(['cp',f'{source_container}:/usr/local/bin/opencode',str(binary)],timeout=120)
            with binary.open('rb') as stream:
                if hashlib.file_digest(stream,'sha256').hexdigest() != BINARY_SHA:
                    raise ValueError('OpenCode binary SHA256 mismatch')
            binary.chmod(0o555)
            manifest = {f.relative_to(ctx).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
                        for f in sorted(ctx.rglob('*')) if f.is_file()}
            (out/'context-sha256.json').write_text(json.dumps(manifest,indent=2)+'\n')
            run(['tag',v1,base_tag],timeout=30)
            created_base = True
            if image_id(base_tag) != v1:
                raise ValueError('base tag identity')
            # Classic builder explicitly reuses the already local image. No npm,
            # APK install or online build; all inputs are in the small context.
            with (out/'build.log').open('wb') as log:
                run(['build','--network','none','--pull=false','--build-arg',f'BASE_IMAGE={base_tag}',
                     '-t',image_tag,str(ctx)],env={**os.environ,'DOCKER_BUILDKIT':'0'},
                    stdout=log,stderr=subprocess.STDOUT,timeout=240)
            if image_id(base_tag) != v1:
                raise ValueError('base tag changed during build')
            image = image_id(image_tag)
            info = json.loads(run(['image','inspect',image],capture_output=True,text=True,timeout=30).stdout)[0]
            base = json.loads(run(['image','inspect',v1],capture_output=True,text=True,timeout=30).stdout)[0]
            base_layers, image_layers = base['RootFS']['Layers'], info['RootFS']['Layers']
            if image_layers[:len(base_layers)] != base_layers or info['Config']['User'] != '1000:1000':
                raise ValueError('candidate image ancestry or user')
            if info['Config']['Entrypoint'] != ['/opt/ecc-port/boot-r105.sh']:
                raise ValueError('candidate entrypoint')
            (out/'images.json').write_text(json.dumps({'v1':v1,'v2_source':v2,'candidate':image,
                'candidate_tag':image_tag,'binary_sha256':BINARY_SHA,'base_layers':base_layers,
                'candidate_layers':image_layers},indent=2)+'\n')
            # Same hardened run as R10.4, but no host bind mounts: the plugin and
            # binary now come from the built image. Default entrypoint is tested.
            command = probe_args(image,container,'v2',None)
            command = command[:command.index('--entrypoint')]+[image]
            with (out/'native.log').open('wb') as log:
                result = subprocess.run(['docker',*command],stdin=subprocess.DEVNULL,
                    stdout=log,stderr=subprocess.STDOUT,timeout=280)
            rc = result.returncode
            print(f'Packaged native exercise exit={rc}; see native.log',flush=True)
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        (out/'host-error.txt').write_text(str(exc)+'\n')
        print(f'Incomplete: {exc}',flush=True)
        rc = 1
    finally:
        for name in (container,source_container):
            if name:
                try:
                    subprocess.run(['docker','rm','-f',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,check=False)
                except (OSError,subprocess.SubprocessError):
                    pass
        if created_base:
            try:
                subprocess.run(['docker','image','rm',base_tag],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,check=False)
            except (OSError,subprocess.SubprocessError):
                pass
        with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED) as z:
            for f in sorted(out.iterdir()):
                if f.is_file():
                    z.write(f,f.name)
        print(f'Evidence ZIP: {archive}',flush=True)
    return rc


if __name__ == '__main__':
    raise SystemExit(main())

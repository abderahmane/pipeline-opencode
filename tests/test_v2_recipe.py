import importlib.util
import subprocess
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('v2_recipe', Path(__file__).resolve().parents[1]/'scripts/v2_recipe.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


def test_fixed_smoke_no_access():
    args = r.smoke_args('sha256:'+'a'*64, 'pilot')
    assert '--network=none' in args and '--read-only' in args and '--pull=never' in args
    assert '--cap-drop=ALL' in args and '--user=1000:1000' in args
    assert not any(x in args for x in ('--privileged','--volume','-v','--env-file','--entrypoint'))


@pytest.mark.parametrize('mode', ['ok','fail','timeout','dirty','same','label','entrypoint','leftover'])
def test_recipe_never_approves_production(monkeypatch,tmp_path,mode):
    lock = tmp_path/'package-lock.json'
    lock.write_text('{}')
    monkeypatch.setattr(r,'LOCK',lock)
    import hashlib
    revision = 'c'*40
    labels = {'pipeline.v2.revision':revision, 'pipeline.v2.lock-sha256':hashlib.sha256(lock.read_bytes()).hexdigest()}
    if mode=='label':
        labels['pipeline.v2.revision']='different'
    def info(tag):
        return {'Id':'sha256:'+('a' if tag=='v2' or mode=='same' else 'b')*64,
                'Config':{'Labels':labels,'Entrypoint':[] if mode=='entrypoint' else ['tini','--','python3','-m','opencode_pipeline.opencode_v2_preflight'],'Cmd':[]}}
    monkeypatch.setattr(r,'image_info',info)
    def command(*args):
        if args[:2]==('git','rev-parse'):
            return revision
        if args[:2]==('git','status'):
            return ' M file' if mode=='dirty' else ''
        if args[:2]==('docker','ps'):
            return container_name[0] if mode=='leftover' else ''
        return ''
    monkeypatch.setattr(r,'command',command)
    container_name=[]
    def run(args,**kw):
        if args[:2]==('docker','run'):
            container_name.append(args[args.index('--name')+1])
            if mode=='timeout':
                raise subprocess.TimeoutExpired(args,600)
        return subprocess.CompletedProcess(args, 1 if mode=='fail' else 0)
    monkeypatch.setattr(r.subprocess,'run',run)
    if mode in ('dirty','same','label','entrypoint','leftover'):
        with pytest.raises((ValueError,RuntimeError)):
            r.recipe('v2','v1')
    else:
        report = r.recipe('v2','v1')
        assert report['production_ready'] is False and report['remaining']
        assert report['configuration_smoke_passed'] is (mode=='ok')
        assert report['configuration_smoke_exit']=={'ok':0,'fail':1,'timeout':124}[mode]

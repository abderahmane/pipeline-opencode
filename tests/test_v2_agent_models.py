import json

import pytest

from opencode_pipeline import v2_ecc_commands as ecc
from opencode_pipeline import v2_phase_services as svc
from scripts import v2_actions as actions


def test_every_ecc_role_can_select_own_model():
    models = {role: ('opencode/big-pickle' if i % 2 else 'openrouter/example/free:free') for i, role in enumerate(sorted(ecc.roles()))}
    assert len(models) == 25
    options = actions.review_options({'ECC_AGENT_MODELS':json.dumps(models)}, 'opencode/dev')
    assert options['agent_models'] == models
    for role, model in models.items():
        assert ecc.model_for(options, {'agent':role}, 'opencode/dev') == model
    assert ecc.model_for({}, {'agent':'planner'}, 'opencode/dev') == 'opencode/dev'


@pytest.mark.parametrize('raw', ['[]','{"invented":"opencode/dev"}', '{"planner":"evil/model"}', '{"planner":1}', '{"planner":"opencode/"}', '{"planner":"opencode/x","planner":"opencode/y"}'])
def test_model_map_fails_closed(raw):
    with pytest.raises(ValueError, match='ecc-agent-model-map'):
        ecc.agent_models(raw)


def test_readonly_role_routes_to_own_provider(tmp_path, monkeypatch):
    from opencode_pipeline import v2_native_provider as native
    from scripts.ecc_v2_port import real_guidance
    keyfile=tmp_path/'router.key'
    keyfile.write_text('router-secret')
    keyfile.chmod(0o600)
    direct={'provider':'opencode','base_url':native.ROUTES['opencode'][0],'proxy_image':'sha256:'+'a'*64}
    options=actions.review_options({'ECC_AGENT_MODELS':'{"security-reviewer":"openrouter/example/free:free"}'},'opencode/big-pickle')
    options['native_key_files']={'openrouter':str(keyfile)}
    monkeypatch.setattr(real_guidance,'guidance',lambda *a:{'agent':'security-reviewer','command':'security'})
    def review(*args,**kw):
        assert args[7]['provider']=='openrouter'
        assert kw['key']=='router-secret' and kw['model']=='openrouter/example/free:free'
        assert kw['role_override']=='security-reviewer'
        return {'status':'COMPLETED'}
    monkeypatch.setattr(svc,'review_one',review)
    service=svc.Services(tmp_path,{},tmp_path/'seccomp',tmp_path/'scanner','a'*64,direct,'network','zen-secret',tmp_path/'ecc.zip',options,None,{'iid':1,'project':'example/app'},'opencode/big-pickle')
    assert service.call_row(b'fixture','security','review',command='security')['status']=='COMPLETED'
    options['native_key_files']={}
    assert service.call_row(b'fixture','security','review',command='security')['status']=='UNAVAILABLE'

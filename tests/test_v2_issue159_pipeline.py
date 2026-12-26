"""Controller-level Node recipe for the #159 regression.

Real local Git and Node tests, synthetic provider, Docker/scan and GitLab
boundaries. No network, actual credentials or real external publication.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_phase_services as svc
from opencode_pipeline import v2_real_flow as flow
from opencode_pipeline import v2_real_git as real
from opencode_pipeline import v2_real_publish as pub
from opencode_pipeline import v2_tdd as tdd
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts.v2_actions import review_options
from tests.test_v2_design_convergence import alias_verdict, plan, verdict
from tests.test_v2_real_publish import Forge
from tests.test_v2_semantic_scope import native_row

MODEL = 'opencode/big-pickle'
BASE = """function list(todos) { return todos.slice(); }
module.exports = { list };
"""
GREEN = BASE + """module.exports.stats = function(todos) {
  const terminees = todos.filter(t => t.done).length;
  return { total: todos.length, terminees, en_cours: todos.length - terminees };
};
"""
REFACTOR = GREEN.replace('const terminees = todos.filter(t => t.done).length;',
                         'const terminees = todos.reduce((n, t) => n + Number(t.done), 0);')
OLD_TEST = """const test = require('node:test');
const assert = require('node:assert/strict');
const {list} = require('../src/app');
test('existing list behavior', () => assert.deepEqual(list([1,2]), [1,2]));
"""
NEW_TEST = """const test = require('node:test');
const assert = require('node:assert/strict');
const {stats} = require('../src/app');
test('todo-stats.test.js - counters and no mutation', () => {
  const todos = [{done:true},{done:false},{done:false}];
  assert.deepEqual(stats(todos), {total:3,terminees:1,en_cours:2});
  assert.deepEqual(stats([]), {total:0,terminees:0,en_cours:0});
  assert.deepEqual(todos,[{done:true},{done:false},{done:false}]);
});
"""


@pytest.mark.skipif(shutil.which('node') is None, reason='Node is not installed')
@pytest.mark.parametrize('variant', ['pass', 'security-block', 'scope-block', 'acceptance-block'])
def test_native_node_issue_to_draft_mr(tmp_path, monkeypatch, variant):
    source = tmp_path/'source'
    (source/'src').mkdir(parents=True)
    (source/'test').mkdir()
    (source/'src/app.js').write_text(BASE)
    (source/'test/old.test.js').write_text(OLD_TEST)
    real.git(source,'init')
    real.git(source,'add','--','src/app.js','test/old.test.js')
    real.git(source,'commit','-m','baseline')
    oid = real.git(source,'rev-parse','HEAD').decode().strip()
    out = tmp_path/'live'
    key, gitlab_key = tmp_path/'model-key', tmp_path/'gitlab-key'
    for path in (key,gitlab_key):
        path.write_text('synthetic-'+path.name)
        path.chmod(0o600)

    # Both credentials and all external operations are test doubles.
    forge = Forge(oid,'0'*40)
    forge.issue.update(iid=159,title='Add todo counters',description=(
        'Add stats while preserving existing behavior.\n\n## Critères d\'acceptation\n'
        '- Les compteurs sont corrects\n'
        '- Tous les tests passent\n'
        '- Cycle TDD RED → GREEN → REFACTOR réellement observé\n'
        '- Revues ECC et AgentShield exécutées\n'
        '- Résumé des résultats en français\n'))
    monkeypatch.setattr(pub,'GitLab',lambda *a:forge)
    pushes=[]
    def push(repo,base,project,branch,commit,token):
        assert real.git(repo,'rev-parse','HEAD').decode().strip()==commit
        pushes.append(commit)
        forge.after, forge.branch = commit, branch
        forge.refs[branch]=commit
    monkeypatch.setattr(pub,'push_new',push)
    monkeypatch.setattr(flow,'load_config',lambda *a:{
        'provider':'opencode','base_url':'https://opencode.ai/inference/openai/v1','proxy_image':'synthetic'})
    for module in (flow,real):
        monkeypatch.setattr(module,'load_runtime_manifest',lambda *a:{'images':{}})
        monkeypatch.setattr(module,'Docker',lambda:SimpleNamespace())
    monkeypatch.setattr(real,'scan_archive',lambda *a:{'status':'PASS'})
    monkeypatch.setattr('opencode_pipeline.v2_test_sandbox.scan_archive',lambda *a:{'status':'PASS'})
    monkeypatch.setattr('opencode_pipeline.v2_test_sandbox.scan_output',lambda *a,**kw:None)
    monkeypatch.setattr(svc,'scan_output',lambda *a,**kw:None)
    monkeypatch.setattr('scripts.ecc_v2_port.real_guidance.guidance',lambda _,command:{
        'command':command,'agent':'tdd-guide' if command=='tdd' else 'refactor-cleaner','template':'$ARGUMENTS'})
    monkeypatch.setattr(svc,'shield_one',lambda *a,**kw:{
        'kind':'shield','status':'COMPLETED','verdict':'PASS'})

    test_runs=[]
    def run_tests(repo,*a,**kw):
        # Only run code authored in this fixture. No target or model code.
        files = sorted(str(p.relative_to(repo)) for p in (repo/'test').glob('*.test.js'))
        if kw.get('omit_new_tests'):
            files = ['test/old.test.js']
        argv = ['node','--version'] if kw.get('probe_only') else ['node','--test','--test-reporter=tap',*files]
        proc = subprocess.run(argv,cwd=repo,capture_output=True,text=True,timeout=10)
        test_runs.append((files,proc.returncode))
        return SimpleNamespace(exit_code=proc.returncode,stdout=proc.stdout,stderr=proc.stderr)
    for module in (flow,real,tdd):
        monkeypatch.setattr(module,'run_tests_v2',run_tests)

    generations=[]
    def produce(raw,prompt,dest,allowed,*a,**kw):
        number=len(generations)
        generations.append(kw.get('command_recipe',{}).get('command'))
        folder=tmp_path/f'fixture-{number}'
        shutil.copytree(source,folder,ignore=shutil.ignore_patterns('.git'))
        (folder/'test/todo-stats.test.js').write_text(NEW_TEST)
        (folder/'src/app.js').write_text((BASE,GREEN,REFACTOR)[number])
        path=dest/f'candidate-{number}.tar'
        path.write_bytes(pack_tree(folder,exclude_generated=True)[0])
        return path
    monkeypatch.setattr(flow,'produce',produce)

    reviewed=[]
    def review(self,raw,kind,prompt,**kw):
        reviewed.append(kind)
        if kind=='design_plan':
            text=plan('Add only the counter function, preserve list behavior, cover empty/mixed input and no mutation in new tests.')
        elif kind=='design_review':
            if kw['command']=='security' and variant=='security-block':
                text=verdict('fail',[{'gravite':'eleve','texte':'Synthetic blocker remains open.'}])
            else:
                text=alias_verdict(findings=[{'gravite':'faible','texte':'Check the HTTP result status explicitly.'}])
        elif kind in ('review','security'):
            text='VERDICT: PASS'
        elif kind=='acceptance':
            text='VERDICT_CRITERES: '+json.dumps({'criteres':[{
                'id':'159.1','statut':'unmet' if variant=='acceptance-block' else 'met',
                'preuve':'test/todo-stats.test.js asserts exact counters'}]})
        elif kind in ('scope_segment','scope_synthesis'):
            return native_row(kind,prompt,'FAIL' if variant=='scope-block' else 'PASS')
        elif kind=='commit_message':
            text='feat: add todo counters'
        else:
            pytest.fail('unexpected role '+kind)
        return {'kind':kind,'status':'COMPLETED','model':MODEL,'requests':1,'successful':1,'text':text}
    monkeypatch.setattr(svc.Services,'call_row',review)

    options=review_options({'DESIGN_REVIEW_ENABLED':'true','DESIGN_REVIEW_MODE':'fast',
        'DESIGN_REVIEW_MAX_CYCLES':'0','ECC_TDD_REQUIRED':'true','ECC_PARALLEL_AUDITS':'false',
        'ECC_COMMIT_MESSAGE_ENABLED':'true','ACCEPTANCE_STRICT':'true',
        'ECC_REVIEW_FIX_MAX_ATTEMPTS':'0','ACCEPTANCE_FIX_MAX_ATTEMPTS':'0'},MODEL)
    phases=[]
    result=pub.issue_run(source,oid,out,('src/app.js','test/todo-stats.test.js'),
        tmp_path/'lock',tmp_path/'seccomp',tmp_path/'scanner','a'*64,
        base=forge.base,project='team/code',target='main',issue_project='team/tasks',iid=159,
        authors=('trusted',),gitlab_key=gitlab_key,publish=True,authorized=True,key_file=key,
        model=MODEL,egress='synthetic',provider_config=tmp_path/'provider.json',test_profile='node-native',
        new_files=('test/todo-stats.test.js',),runtime_unqualified=True,
        review_options=options,ecc_source=tmp_path/'ecc.zip',progress=phases.append)
    assert real.git(source,'rev-parse','HEAD').decode().strip()==oid
    assert (source/'src/app.js').read_text()==BASE
    assert forge.refs['main']==oid
    if variant=='security-block':
        assert result['reason']=='design-findings-unresolved' and not generations
        assert 'DEVELOPMENT' not in phases
    else:
        assert generations==['tdd',None,'refactor-clean']
        assert any(code==1 and 'test/todo-stats.test.js' in files for files,code in test_runs)
        assert test_runs[-1][1]==0
        assert result['tdd_status']=='RED_GREEN_REFACTOR_OBSERVED'
    if variant=='pass':
        assert result['status']=='PASS' and result['published'] and not result['production_ready'], result
        assert result['semantic_scope']['status']=='PASS'
        assert len(pushes)==len(forge.posts)==1 and forge.mr['draft']
        assert phases.index('DESIGN_REVIEW_SECURITY')<phases.index('TDD_RED')<phases.index('DEVELOPMENT')
        assert phases.index('TDD_GREEN')<phases.index('TDD_REFACTOR')<phases.index('SEMANTIC_SCOPE')
        assert phases.index('SEMANTIC_SCOPE')<phases.index('COMMIT')<phases.index('DRAFT_PUBLICATION')
        assert (out/'candidate/test/old.test.js').read_text()==OLD_TEST
        assert (out/'candidate/test/todo-stats.test.js').read_text()==NEW_TEST
        assert real.git(out/'candidate','log','-1','--format=%s').decode().strip()=='feat: add todo counters'
    else:
        assert result['status']=='BLOCKED' and not result['published'], result
        assert not pushes and not forge.posts and 'DRAFT_PUBLICATION' not in phases
        if variant=='scope-block':
            assert result['reason']=='semantic-scope-out-of-scope'
        elif variant=='acceptance-block':
            assert result['reason']=='acceptance-findings-unresolved'

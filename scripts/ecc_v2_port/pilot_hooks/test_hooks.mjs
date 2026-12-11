import assert from 'node:assert/strict';
import {test} from 'node:test';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {install, installOperational} from './index.js';
function fixture(){
  const root=fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(),'ecc-native-hook-')));
  const file=path.join(root,'app.py');fs.writeFileSync(file,'x=1\n');
  const hooks={},events=[],map=new Map();
  const ctx={location:{directory:root},tool:{hook:async(n,fn)=>hooks[n]=fn},storage:{get:async k=>map.get(k),set:async(k,v)=>map.set(k,structuredClone(v)),remove:async k=>map.delete(k)}};
  return {root,file,hooks,events,map,ctx,cleanup:()=>fs.rmSync(root,{recursive:true,force:true})};
}
test('native hook contract records edits, restores memory, does not expose file content',async()=>{
  const f=fixture();try{
    const stop=await install(f.ctx,e=>f.events.push(e),f.root);
    const e={tool:'edit',sessionID:'session',callID:'call',input:{path:f.file}};
    f.hooks['execute.before'](e);fs.writeFileSync(f.file,'x=2\n');
    await f.hooks['execute.after']({...e,status:'completed'});
    assert.deepEqual(f.events.map(x=>x.event),['setup','before','memory','after']);
    assert.equal(f.events[1].id,f.events[3].id);
    assert.equal(JSON.stringify(f.events).includes(f.file),false);
    assert.deepEqual([...f.map.values()][0].files,[['app.py','modified']]);stop();
  }finally{f.cleanup();}
});
test('rejects tools outside the boundary, duplicate, failed and unmatched calls',async()=>{
  const f=fixture();try{
    await install(f.ctx,e=>f.events.push(e),f.root);
    const e={tool:'edit',sessionID:'session',callID:'call',input:{path:f.file}};
    assert.throws(()=>f.hooks['execute.before']({...e,tool:'shell'}));
    assert.throws(()=>f.hooks['execute.before']({...e,input:{path:'/etc/passwd'}}));
    // Use a separate ID: the rejected call is never accepted as a successful event.
    const valid={...e,callID:'valid'};f.hooks['execute.before'](valid);
    assert.throws(()=>f.hooks['execute.before'](valid));
    await assert.rejects(f.hooks['execute.after']({...valid,callID:'other',status:'completed'}));
    await f.hooks['execute.after']({...valid,status:'error'});
    assert.equal(f.events.at(-1).event,'failed');assert.equal(f.map.size,0);
  }finally{f.cleanup();}
});

test('operational hooks allow navigation and record new files without blocking recoverable errors',async()=>{
  const f=fixture();try{
    await installOperational(f.ctx,e=>f.events.push(e),f.root);
    for(const tool of ['read','glob','grep']) {
      const e={tool,input:{pattern:'**/*'}};
      assert.doesNotThrow(()=>f.hooks['execute.before'](e));
      await f.hooks['execute.after']({...e,status:'completed'});
    }
    const e={tool:'write',sessionID:'session',callID:'new',input:{filePath:'new.js'}};
    f.hooks['execute.before'](e);fs.writeFileSync(path.join(f.root,'new.js'),'x=2\n');
    await f.hooks['execute.after']({...e,status:'completed'});
    assert.deepEqual([...f.map.values()][0].files,[['new.js','added']]);
    const fail={...e,callID:'failed',input:{filePath:'not-created.js'}};
    f.hooks['execute.before'](fail);await f.hooks['execute.after']({...fail,status:'error'});
    assert.equal(f.events.at(-1).event,'failed');
  }finally{f.cleanup();}
});

test('profiles minimal standard strict and disabled hooks select actual advisory events',async()=>{
  const previous=[process.env.ECC_HOOK_PROFILE,process.env.ECC_DISABLED_HOOKS];
  try{
    for(const [profile,disabled,expected] of [
      ['minimal','',[]],['standard','',['console-warning','doc-warning']],
      ['strict','',['console-warning','format-recommended','typecheck-recommended','doc-warning']],
      ['strict','post:edit:format,post:edit:console-warn,pre:write:doc-file-warning',['typecheck-recommended']]]){
      process.env.ECC_HOOK_PROFILE=profile;process.env.ECC_DISABLED_HOOKS=disabled;
      const f=fixture();try{
        await installOperational(f.ctx,e=>f.events.push(e),f.root);
        for(const [name,text] of [['app.ts','console.log(1)'],['notes.md','doc']]){
          const event={tool:'write',sessionID:'session',callID:name,input:{filePath:name}};
          f.hooks['execute.before'](event);fs.writeFileSync(path.join(f.root,name),text);
          await f.hooks['execute.after']({...event,status:'completed'});
        }
        assert.deepEqual(f.events.filter(e=>e.event==='advice').map(e=>e.kind),expected);
      }finally{f.cleanup();}
    }
  }finally{
    for(const [key,val] of [['ECC_HOOK_PROFILE',previous[0]],['ECC_DISABLED_HOOKS',previous[1]]]){
      if(val===undefined)delete process.env[key];else process.env[key]=val;
    }
  }
});

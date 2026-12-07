// Restricted port of ECC 2.2.3 change tracking, using the R10.4 session store.
// No custom tools, shell, approval overrides, remote calls or delegation.
import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { sessionMemory } from './memory.mjs';
const PILOT_ROOT = '/work';
const log = '/tmp/r107-ecc-events.jsonl';
const digest = x => createHash('sha256').update(x).digest('hex');
export function install(ctx, report, root = PILOT_ROOT) {
  if (fs.realpathSync(ctx.location.directory) !== root) throw Error('ECC pilot root');
  const memory = sessionMemory(ctx.storage, root);
  const pending = new Map();
  const seen = new Set();
  const identity = e => {
    const id = e.id ?? e.callID;
    if (typeof id !== 'string' || !id || id.length > 256 || typeof e.sessionID !== 'string' || !e.sessionID || e.sessionID.length > 256) throw Error('ECC pilot identity');
    return digest(JSON.stringify([e.sessionID, id]));
  };
  const file = e => {
    const p = e.input?.path ?? e.input?.filePath ?? e.input?.file_path;
    if (typeof p !== 'string' || !p.startsWith(root+'/') || p.length > 512 || fs.realpathSync(p)!==p || !fs.statSync(p).isFile()) throw Error('ECC pilot edit path');
    const rel = path.relative(root,p);
    if (!rel || rel.startsWith('../') || rel.split('/').some(x=>!x||x.startsWith('.')||x==='node_modules')) throw Error('ECC pilot edit scope');
    return rel;
  };
  return (async () => {
    await ctx.tool.hook('execute.before', e => {
      if (!['read','edit'].includes(e.tool)) throw Error('ECC pilot unexpected tool');
      const id = identity(e);
      if (seen.has(id) || seen.size >= 128) throw Error('ECC pilot duplicate or limit');
      seen.add(id);
      pending.set(id,{tool:e.tool,rel:e.tool==='edit'?file(e):null});
      report({event:'before',tool:e.tool,id});
    });
    await ctx.tool.hook('execute.after', async e => {
      const id=identity(e), entry=pending.get(id);
      if (!entry || entry.tool!==e.tool) throw Error('ECC pilot unmatched hook');
      pending.delete(id);
      if (e.status!=='completed') { report({event:'failed',tool:e.tool,id}); return; }
      if(entry.rel){
        await memory.record(e.sessionID,entry.rel,'modified');
        const restored=await memory.load(e.sessionID);
        if(restored.get(entry.rel)!=='modified') throw Error('ECC pilot memory');
        report({event:'memory',tool:'edit',id});
      }
      report({event:'after',tool:e.tool,id});
    });
    report({event:'setup'});
    return ()=>pending.clear();
  })();
}
export default {id:'ecc.r107.pilot-hooks',async setup(ctx){
  const fd=fs.openSync(log,'wx',0o600); fs.closeSync(fd);
  return install(ctx,row=>fs.appendFileSync(log,JSON.stringify(row)+'\n',{mode:0o600}));
}};

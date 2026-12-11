// R10.4: bounded session-local change metadata, not conversation/learning memory.
import {createHash} from 'node:crypto';
import path from 'node:path';
const digest = value => createHash('sha256').update(value).digest('hex');
const kinds = new Set(['added','modified','deleted']);
function valid(p) {
  return typeof p === 'string' && p.length <= 512 && p.length > 0 &&
    !path.isAbsolute(p) && !/[\x00-\x1f\x7f\\]/.test(p) &&
    p.split('/').every(x => x && !x.startsWith('.') && x !== 'node_modules');
}
export function sessionMemory(storage, root) {
  const prefix = 'r104-changes/'+digest(root)+'/';
  const key = s => {
    if (typeof s !== 'string' || !s || s.length > 256) throw Error('invalid session');
    return prefix+digest(s);
  };
  const queues = new Map();
  async function serial(s, fn) {
    const k=key(s), previous=queues.get(k)||Promise.resolve();
    const task=previous.catch(()=>{}).then(()=>fn(k));
    queues.set(k,task);
    try{return await task;}finally{if(queues.get(k)===task)queues.delete(k);}
  }
  async function read(k){
    const v=await storage.get(k);
    if(v===undefined || v===null)return new Map();
    if(v.version!==1||!Array.isArray(v.files)||v.files.length>512)throw Error('invalid ECC memory');
    const out=new Map();
    for(const row of v.files){
      if(!Array.isArray(row)||row.length!==2||!valid(row[0])||!kinds.has(row[1])||out.has(row[0]))throw Error('invalid ECC memory entry');
      out.set(row[0],row[1]);
    }
    return out;
  }
  return {
    load:s=>serial(s,read),
    record:(s,p,t)=>serial(s,async k=>{
      if(!valid(p)||!kinds.has(t))throw Error('invalid ECC memory change');
      const current=await read(k);
      if(!current.has(p)&&current.size>=512)throw Error('ECC memory full');
      current.set(p,current.get(p)==='added'&&t==='modified'?'added':t);
      await storage.set(k,{version:1,files:[...current]});
      return current;
    }),
    remove:s=>serial(s,k=>storage.remove(k)),
  };
}

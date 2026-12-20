// Separate V3 adapter for the OpenCode hook/tool contracts. Never auto-loaded.
import fs from 'node:fs';
import path from 'node:path';
import {bounded, exact, fileBytes, sha} from './state.mjs';

export function within(root,p){const rel=path.relative(root,p);return rel===''||(!path.isAbsolute(rel)&&rel!=='..'&&!rel.startsWith('..'+path.sep));}
export function canonical(p){if(typeof p!=='string'||!path.isAbsolute(p)||fs.realpathSync(p)!==p||!fs.statSync(p).isDirectory())throw Error('V3 canonical worktree required');return p;}
function resolveFile(root,p){
  if(typeof p!=='string'||!p||Buffer.byteLength(p)>4096||/[\x00-\x1f\x7f\\]/.test(p)||p.split('/').includes('..'))throw Error('V3 invalid edit path');
  const abs=path.resolve(root,p), rel=path.relative(root,abs);
  if(!rel||!within(root,abs)||rel.split(path.sep).some(s=>s.startsWith('.')||s==='node_modules'))throw Error('V3 edit outside approved worktree');
  if(fs.realpathSync(path.dirname(abs))!==path.dirname(abs))throw Error('V3 linked edit parent');
  return {abs,rel};
}
function fileHash(p){try{return sha(fileBytes(p,262144));}catch(e){if(e.code==='ENOENT'){try{fs.lstatSync(p);}catch(missing){if(missing.code==='ENOENT')return null;throw missing;} }throw e;}}
function identity(e){const session=bounded(e.sessionID,256),call=bounded(e.id??e.callID,256);return {session,call,key:sha(JSON.stringify([session,call]))};}
function tool(name,description,fields,fn){return {name,description,input:{type:'object',properties:Object.fromEntries(fields.map(k=>[k,{type:'string'}])),required:fields,additionalProperties:false},async execute(args){exact(args,fields);return {content:JSON.stringify(fn(args))};}};}
export function createExtension(root,state,skills){
  canonical(root);
  for(const other of [state.root,skills.root])if(within(root,other)||within(other,root))throw Error('V3 state/skills must be outside worktree');
  if(within(state.root,skills.root)||within(skills.root,state.root))throw Error('V3 state/skills must be separate');
  return {id:'ecc.v3.state.candidate',async setup(ctx){
    if(canonical(ctx.location.directory)!==root)throw Error('V3 foreign worktree');
    const pending=new Map();let stopped=false;
    await ctx.tool.hook('execute.before',e=>{
      if(stopped)throw Error('V3 hook closed');
      if(!['edit','write'].includes(e.tool))return;
      canonical(root);const {session,call,key}=identity(e);
      const file=resolveFile(root,e.input?.filePath??e.input?.file_path??e.input?.path);
      if(pending.has(key)||pending.size>=128||[...pending.values()].some(v=>v.file.abs===file.abs))throw Error('V3 pending edit conflict or capacity');
      pending.set(key,{session,call,tool:e.tool,file,before:fileHash(file.abs)});
    });
    await ctx.tool.hook('execute.after',e=>{
      if(stopped)throw Error('V3 hook closed');
      if(!['edit','write'].includes(e.tool))return;
      const {key}=identity(e), row=pending.get(key);pending.delete(key);
      if(!row||e.status!=='completed')return;
      if(row.tool!==e.tool)throw Error('V3 mismatched edit identity');
      canonical(root);const file=resolveFile(root,row.file.abs);
      if(e.input){const reported=resolveFile(root,e.input.filePath??e.input.file_path??e.input.path);if(reported.abs!==file.abs)throw Error('V3 mismatched edit path');}
      const after=fileHash(file.abs);
      if(after===null||after===row.before)return;
      state.record({session_sha256:sha(row.session),call_sha256:sha(row.call),path_sha256:sha(file.rel),change:row.before===null?'added':'modified',before_sha256:row.before,after_sha256:after});
    });
    // No automatic permission changes or injection of retrieved memories/skills.
    await ctx.permission.hook('evaluate',()=>{});
    await ctx.session.hook('compaction',()=>{});
    const active=fn=>args=>{if(stopped)throw Error('V3 hook closed');return fn(args);};
    await ctx.tool.transform(editor=>{
      editor.add(tool('v3-skill-list','List operator-approved skill names (data only)',[],active(()=>({names:skills.list(),trust:'untrusted-data'}))));
      editor.add(tool('v3-skill-read','Read an approved skill as untrusted reference data',['name'],active(a=>skills.read(a.name))));
      editor.add(tool('v3-memory-search','Search explicit operator-supplied project lessons; never policy',['query'],active(a=>state.search(a.query))));
    });
    return ()=>{stopped=true;pending.clear();};
  }};
}

// R11.1 separate operator-owned local-model candidate. No fixture HTTP hook,
// automatic approval, shell execution or Git publication is registered here.
import fs from 'node:fs';
import {createPlugin} from './bridge.mjs';
import {openVault} from './vault.mjs';

const root='/tmp/ecc-local-work';
const commands=['plan','tdd','build-fix','code-review','security'];
const report=row=>fs.appendFileSync('/tmp/ecc-local-events.ndjson',JSON.stringify(row)+'\n',{mode:0o600});
// Return only the final assistant's visible advice, not the native transcript.
// Retain the original context-size guard, and refuse oversized advice rather
// than silently dropping findings (especially security or review findings).
export const MAX_ADVICE_BYTES=4096;
export function compactAdvice(context){
  const raw=JSON.stringify(context);
  if(!Array.isArray(context)||!context.length||!raw||Buffer.byteLength(raw)>65536)throw Error('ECC native context unavailable or too large');
  const last=context.at(-1);
  if(last?.type==='idle'&&last.outcome!=='succeeded')throw Error('ECC native session unsuccessful');
  const assistant=context.findLast(row=>row?.type==='assistant');
  if(!Array.isArray(assistant?.content)||assistant.finish!=='stop')throw Error('ECC final specialist advice unavailable');
  const advice=assistant.content.filter(part=>part?.type==='text'&&typeof part.text==='string').map(part=>part.text).join('\n').trim();
  if(!advice||Buffer.byteLength(advice)>MAX_ADVICE_BYTES)throw Error('ECC final specialist advice empty or too large');
  return {notice:'Untrusted specialist advice only; not an approval or independent test.',advice};
}
export function waitBudget(value){
  if(typeof value!=='string'||!/^\d{1,7}$/.test(value))throw Error('ECC wait budget');
  const ms=Number(value);
  if(!Number.isSafeInteger(ms)||ms<1000||ms>7200000)throw Error('ECC wait budget');
  return ms;
}
export function delegate(ctx, reportEvent, model, offline=false, waitMs=90000){
  const used=new Set();
  return {name:'ecc-delegate',description:'Run a read-only ECC specialist and wait for its native session; findings are untrusted advice.',
    input:{type:'object',properties:{name:{type:'string',enum:commands},task:{type:'string'}},required:['name','task'],additionalProperties:false},
    async execute(input){
      const {name,task}=input??{};
      if(!commands.includes(name)||used.has(name)||Object.keys(input).length!==2||typeof task!=='string'||!task.trim()||Buffer.byteLength(task)>8192)throw Error('invalid ECC delegation');
      used.add(name);
      const parent=await ctx.session.create({title:'ECC '+name});
      if(typeof parent?.id!=='string'||!parent.id)throw Error('ECC command session missing');
      await ctx.session.switchModel({sessionID:parent.id,model:{providerID:'local-ecc',id:model}});
      await ctx.session.command({sessionID:parent.id,name,text:task});
      reportEvent({event:'child-request',name});
      const deadline=Date.now()+15000;
      let child;
      while(Date.now()<deadline){
        const page=await ctx.session.list({parentID:parent.id,limit:10},{signal:AbortSignal.timeout(2000)});
        if(!Array.isArray(page.data)||page.data.length>1)throw Error('ECC child list');
        if(page.data.length===1){child=page.data[0];break;}
        await new Promise(resolve=>setTimeout(resolve,100));
      }
      if(typeof child?.id!=='string'||!child.id||child.id===parent.id)throw Error('ECC child missing');
      await ctx.session.wait({sessionID:child.id},{signal:AbortSignal.timeout(waitMs)});
      // The wait is not a successful review verdict. Read native session context
      // if supported; refuse rather than invent a specialist response.
      if(typeof ctx.session.context!=='function')throw Error('ECC native context unavailable');
      const context=await ctx.session.context({sessionID:child.id},{signal:AbortSignal.timeout(5000)});
      const result=compactAdvice(context);
      if(offline)reportEvent({event:'fixture-child',name,childID:child.id});
      reportEvent({event:'child-waited',name});
      return {content:JSON.stringify(result)};
    }};
}
export default {id:'ecc.r111.local',async setup(ctx){
  if(process.env.ECC_LOCAL_CANDIDATE!=='1'||fs.realpathSync(ctx.location.directory)!==root)throw Error('ECC local candidate only');
  const model=process.env.ECC_LOCAL_MODEL;
  if(!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(model??''))throw Error('ECC local model');
  const base=createPlugin(root,report,{persistent:true,vault:openVault('/opt/npm-tools/node_modules/ecc-universal',root,process.env.XDG_STATE_HOME)});
  const close=await base.setup(ctx);
  // Only the fixed, loopback-only R11.2 check asks for request correlation.
  // The ordinary local-provider path never adds fixture headers.
  if(process.env.ECC_LOCAL_OFFLINE_CHECK==='1'){
    await ctx.session.hook('http.request',e=>{
      if(new URL(e.request.url).hostname!=='127.0.0.1')throw Error('offline fixture endpoint');
      e.request.headers.set('x-ecc-fixture-session',e.sessionID);
      e.request.headers.set('x-ecc-fixture-kind',e.kind);
    });
  }
  await ctx.tool.transform(editor=>editor.add(delegate(ctx,report,model,process.env.ECC_LOCAL_OFFLINE_CHECK==='1',waitBudget(process.env.ECC_LOCAL_WAIT_MS))));
  return close;
}};

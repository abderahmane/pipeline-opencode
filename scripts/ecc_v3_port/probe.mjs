// V3 native probe. Only fixed public fixture data; never enabled in V2.
import fs from 'node:fs';

const ROOT='/tmp/ecc-v2-work';
const MODEL={providerID:'ecc-fixture',id:'probe'};
const PARENT='v3-ecc-parent';

export function validateContext(rows, spec){
  if(!Array.isArray(rows)||!rows.length||Buffer.byteLength(JSON.stringify(rows))>262144)throw Error('V3 context limit');
  const users=rows.filter(r=>r?.type==='user');
  if(users.length!==1||typeof users[0].text!=='string'||!users[0].text.includes(spec.expected))throw Error('V3 command expansion missing');
  const last=rows.at(-1);
  const assistants=rows.filter(r=>r?.type==='assistant');
  if(last?.type!=='idle'||last.outcome!=='succeeded'||assistants.length!==1)throw Error('V3 native terminal missing');
  const a=assistants[0];
  if(a.agent!==spec.agent||a.model?.providerID!==MODEL.providerID||a.model?.id!==MODEL.id||a.finish!=='stop'||!Array.isArray(a.content)||a.content.some(p=>p?.type==='tool'))throw Error('V3 native agent identity');
  const text=a.content.filter(p=>p?.type==='text').map(p=>p.text).join('');
  if(text!==spec.marker)throw Error('V3 native response mismatch');
}

export function commandProbe(ctx,spec,report){
  let used=false;
  return {name:'v3-ecc-probe',description:'Exercise one fixed native ECC command offline',input:{type:'object',properties:{},required:[],additionalProperties:false},
    async execute(input){
      if(used||!input||Array.isArray(input)||typeof input!=='object'||Object.keys(input).length)throw Error('V3 fixed probe only');
      used=true;
      const root=await ctx.session.create({title:'V3 fixed command fixture'});
      if(typeof root?.id!=='string'||!root.id)throw Error('V3 root missing');
      await ctx.session.switchModel({sessionID:root.id,model:MODEL});
      await ctx.session.command({sessionID:root.id,name:spec.command,text:spec.argument});
      let target=root.id;
      if(spec.child){
        const deadline=Date.now()+15000;
        let child;
        while(Date.now()<deadline){
          const page=await ctx.session.list({parentID:root.id,limit:10},{signal:AbortSignal.timeout(2000)});
          if(!Array.isArray(page.data)||page.data.length>1)throw Error('V3 ambiguous child');
          if(page.data.length===1){child=page.data[0];break;}
          await new Promise(resolve=>setTimeout(resolve,100));
        }
        if(typeof child?.id!=='string'||!child.id||child.id===root.id)throw Error('V3 child missing');
        target=child.id;
      }
      await ctx.session.wait({sessionID:target},{signal:AbortSignal.timeout(30000)});
      if(target!==root.id)await ctx.session.wait({sessionID:root.id},{signal:AbortSignal.timeout(30000)});
      const page=await ctx.session.list({parentID:root.id,limit:10},{signal:AbortSignal.timeout(2000)});
      if(!Array.isArray(page.data)||(spec.child?(page.data.length!==1||page.data[0]?.id!==target):page.data.length!==0))throw Error('V3 session tree mismatch');
      const context=await ctx.session.context({sessionID:target},{signal:AbortSignal.timeout(5000)});
      validateContext(context,spec);
      report({event:'v3-command',root:root.id,target,agent:spec.agent,command:spec.command});
      return {content:'V3_PROBE_OK'};
    }};
}

export default {id:'ecc.v3.offline',async setup(ctx){
  if(process.env.V3_ECC_OFFLINE!=='1'||fs.realpathSync(ctx.location.directory)!==ROOT)throw Error('V3 fixture only');
  const spec=JSON.parse(fs.readFileSync('/v3-input/plan.json','utf8'));
  const report=row=>fs.appendFileSync('/tmp/v3-events.ndjson',JSON.stringify(row)+'\n',{mode:0o600});
  await ctx.session.hook('http.request',e=>{
    if(new URL(e.request.url).hostname!=='127.0.0.1')throw Error('V3 non-loopback provider');
    e.request.headers.set('x-ecc-fixture-session',e.sessionID);
    e.request.headers.set('x-ecc-fixture-kind',e.kind);
  });
  if(spec.kind==='tools'){
    const {createPlugin}=await import('./bridge.mjs');
    return await createPlugin(ROOT,report).setup(ctx);
  }
  if(!['command','agent'].includes(spec.kind)||spec.config.default_agent&&spec.config.default_agent!==PARENT)throw Error('V3 fixture spec');
  await ctx.tool.transform(editor=>editor.add(commandProbe(ctx,spec,report)));
  report({event:'v3-setup'});
}};

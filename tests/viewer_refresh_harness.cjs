'use strict';
const fs=require('node:fs'), os=require('node:os'), path=require('node:path');
const http=require('node:http'), vm=require('node:vm');
const {spawn}=require('node:child_process');

async function servedClient(source) {
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'viewer-refresh-'));
  fs.mkdirSync(path.join(dir,'logs'));fs.writeFileSync(path.join(dir,'history'),'');
  const child=spawn(process.execPath,[path.join(source,'log-viewer.js')], {
    env:{PATH:process.env.PATH,LOG_DIR:path.join(dir,'logs'),HISTORY_FILE:path.join(dir,'history'),
      LOG_VIEWER_HOST:'127.0.0.1',LOG_VIEWER_PORT:'0'},stdio:['ignore','pipe','pipe']
  });
  try {
    const port=await new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>reject(new Error('Viewer startup timeout')),5000);
      let output='';
      child.once('error',e=>{clearTimeout(timer);reject(e);});
      child.stdout.on('data',b=>{
        output+=b;
        const m=output.match(/127\.0\.0\.1:(\d+)/);
        if(m){clearTimeout(timer);resolve(Number(m[1]));}
      });
    });
    const html=await new Promise((resolve,reject)=>{
      http.get({host:'127.0.0.1',port,path:'/'},res=>{
        let body='';res.on('data',b=>body+=b);res.on('end',()=>resolve(body));res.on('error',reject);
      }).on('error',reject);
    });
    // Lot 82 : le script client porte un nonce CSP (`<script nonce="...">`) —
    // le banc extrait le CODE sans évaluer la CSP (limite DOM simulé, lot 80).
    const match=html.match(/<script[^>]*>([\s\S]*?)<\/script>/);
    if(!match) throw new Error('Client script absent');
    return match[1];
  } finally {
    if(child.exitCode===null) await new Promise(resolve=>{child.once('exit',resolve);child.kill();});
    fs.rmSync(dir,{recursive:true,force:true});
  }
}
async function flush(){for(let i=0;i<8;i++) await new Promise(r=>setImmediate(r));}
function response(data,status=200,headers={}) {
  return {ok:status>=200&&status<300,status,headers:{get:key=>headers[key]||null},
    json:async()=>data,text:async()=>String(data)};
}
function chunk(text='new',extra={}) {
  return response({generation:'g',anchor:'a'.repeat(64),next_offset:Buffer.byteLength(text),
    reset:true,more:false,data:Buffer.from(text).toString('base64'),...extra});
}
async function harness(client,options={}) {
  let now=Date.parse('2026-10-10T15:40:00Z'), counter=0;
  const deadlines=new Map(), intervals=[], calls=[], elements=new Map(), listeners=new Map(), windowEvents=new Map();
  const el=()=>({textContent:'',innerHTML:'',hidden:false,className:'view active',value:'',
    children:[],scrollTop:0,clientHeight:1,scrollHeight:1,appendChild(x){this.children.push(x);}});
  const get=id=>{if(!elements.has(id)) elements.set(id,el());return elements.get(id);};
  let handler=options.handler||(url=>response(url.startsWith('api/stats')?{total_runs:0}:
    url.startsWith('api/history-page')?{records:[],snapshot:'s',next_offset:null}:[]));
  const doc={hidden:!!options.hidden,getElementById:get,createElement:el,querySelectorAll:()=>[],
    addEventListener(name,fn){listeners.set(name,fn);}};
  class ClockDate extends Date {static now(){return now;}}
  const ctx=vm.createContext({
    document:doc, window:{addEventListener(name,fn){windowEvents.set(name,fn);}},
    location:{search:options.search||'',pathname:'/prefix/'},history:{replaceState(){}},
    URL,URLSearchParams,TextDecoder,atob,AbortController,Date:ClockDate,
    setTimeout(fn,delay){const id=++counter;deadlines.set(id,{at:now+delay,fn});return id;},
    clearTimeout(id){deadlines.delete(id);},setInterval(fn,delay){intervals.push({fn,delay});},
    fetch:(url,config)=>{calls.push({url,config});return Promise.resolve().then(()=>handler(url,config));},
  });
  const run=code=>vm.runInContext(code,ctx);
  vm.runInContext(client,ctx);await flush();
  return {get,doc,calls,intervals,deadlines,run,setHandler(fn){handler=fn;},
    async tick(ms) {
      const target=now+ms;
      while(true) {
        let next;
        for(const [id,event]of deadlines) if(event.at<=target&&(!next||event.at<next.event.at))next={id,event};
        if(!next)break;now=next.event.at;deadlines.delete(next.id);next.event.fn();await flush();
      }
      now=target;await flush();
    },
    async hidden(value){doc.hidden=value;listeners.get('visibilitychange')?.();await flush();},
    async windowEvent(name){windowEvents.get(name)?.();await flush();},
    async poll(){for(const item of intervals)item.fn();await flush();},
    async close(){doc.hidden=true;listeners.get('visibilitychange')?.();await flush();}
  };
}
module.exports={servedClient,harness,response,chunk,flush};
// Host operator only. No GitLab, provider, subprocess or network operations.
import {TextDecoder} from 'node:util';
import {fileBytes} from './state.mjs';
import {loadStateConfig} from './state-config.mjs';
const [config,action,...args]=process.argv.slice(2);
try{
  const {state,skills}=loadStateConfig(config);
  let result;
  if(action==='remember'&&args.length===1){
    const data=JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(fileBytes(args[0],16384,true)));
    result={id:state.remember(data),status:'STORED_LOCAL_DATA'};
  }else if(action==='search'&&args.length===1){result=state.search(args[0]);}
  else if(action==='changes'&&!args.length){result={changes:state.changes(),independent_attestation:false};}
  else if(action==='skills'&&!args.length){result={names:skills.list(),trust:'untrusted-data'};}
  else throw Error('V3 expected remember FILE | search QUERY | changes | skills');
  console.log(JSON.stringify(result,null,2));
}catch{console.error('V3 state command refused: invalid configuration, input or local state');process.exitCode=2;}

// Experimental opt-in native entrypoint; not a production or V2 plugin.
import {loadStateConfig} from './state-config.mjs';
import {createExtension} from './extension.mjs';
// Ancien nom accepté avec avertissement ; deux valeurs différentes ou
// V2_LEGACY_CONFIG=reject sont refusées (même règle que v2_legacy_names.py).
export function setting(name,former,env=process.env){
  const value=env[name]||'',old=env[former]||'',policy=env.V2_LEGACY_CONFIG||'accept';
  if(policy!=='accept'&&policy!=='reject')throw Error('invalid-v2-legacy-config');
  if(value&&old&&value!==old)throw Error('legacy-setting-conflict');
  if(!old||value)return value||undefined;
  if(policy==='reject')throw Error('legacy-setting-rejected');
  process.stderr.write(`V2 | réglage ancien lu : ${former} ; renommez-le en ${name}\n`);
  return old;
}

export default {id:'ecc.v2.state.candidate',async setup(ctx){
  if(setting('V2_ECC_STATE_CANDIDATE','V3_ECC_STATE_CANDIDATE')!=='1')throw Error('V2 state candidate not enabled');
  const {worktree,state,skills}=loadStateConfig(setting('V2_ECC_STATE_CONFIG','V3_ECC_STATE_CONFIG'));
  return await createExtension(worktree,state,skills).setup(ctx);
}};

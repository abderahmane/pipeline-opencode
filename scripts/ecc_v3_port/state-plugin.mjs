// Experimental opt-in native entrypoint; not a production or V2 plugin.
import {loadStateConfig} from './state-config.mjs';
import {createExtension} from './extension.mjs';
export default {id:'ecc.v3.state.candidate',async setup(ctx){
  if(process.env.V3_ECC_STATE_CANDIDATE!=='1')throw Error('V3 state candidate not enabled');
  const {worktree,state,skills}=loadStateConfig(process.env.V3_ECC_STATE_CONFIG);
  return await createExtension(worktree,state,skills).setup(ctx);
}};

import fs from 'node:fs';
import {openVault} from './vault.mjs';
import {createPlugin} from './bridge.mjs';
// This entrypoint is NOT a production plugin. It can only load in our offline Docker fixture.
if(process.env.ECC_V2_PORT_EXPERIMENT!=='1')throw Error('ECC preview disabled outside explicit test');
export default createPlugin('/tmp/ecc-v2-work',record=>{
  fs.appendFileSync('/tmp/ecc-v2-events.ndjson',JSON.stringify(record)+'\n',{mode:0o600});
},{profile:process.env.ECC_HOOK_PROFILE,disabled:process.env.ECC_DISABLED_HOOKS,vault:process.env.ECC_V2_PACKAGED==='1'?openVault('/opt/npm-tools/node_modules/ecc-universal','/tmp/ecc-v2-work',process.env.XDG_STATE_HOME):undefined,persistent:process.env.ECC_V2_WORKFLOWS==='1',workflows:process.env.ECC_V2_WORKFLOWS==='1'});

// Explicit operator configuration. No discovery in the target repository.
import path from 'node:path';
import {TextDecoder} from 'node:util';
import {exact, fileBytes, openSkills, openState} from './state.mjs';
import {canonical, within} from './extension.mjs';

export function loadStateConfig(file){
  if(typeof file!=='string'||!path.isAbsolute(file))throw Error('V3 absolute configuration path required');
  const cfg=JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(fileBytes(file,65536,true)));
  exact(cfg,['schema','worktree','project','stateRoot','skillsRoot','skillPins']);
  if(cfg.schema!=='v3-ecc-state-config/1')throw Error('V3 configuration schema');
  const worktree=canonical(cfg.worktree),stateRoot=canonical(cfg.stateRoot),skillsRoot=canonical(cfg.skillsRoot);
  if(within(worktree,file)||within(stateRoot,file)||within(skillsRoot,file))throw Error('V3 configuration must be separate');
  for(const [a,b] of [[worktree,stateRoot],[worktree,skillsRoot],[stateRoot,skillsRoot]]){
    if(within(a,b)||within(b,a))throw Error('V3 overlapping directories');
  }
  const skills=openSkills(skillsRoot,cfg.skillPins),state=openState(stateRoot,cfg.project);
  return {worktree,skills,state};
}

// Test-only caller of the actual V2 command API; never enabled in the pilot.
const allowed=['plan','tdd','code-review','security','build-fix'];
export async function registerWorkflowProbe(ctx, report){
  const used=new Set();
  await ctx.tool.transform(editor=>editor.add({name:'ecc-command-probe',description:'Run one fixed ECC command in a separate synthetic session',
    input:{type:'object',properties:{name:{type:'string',enum:allowed}},required:['name'],additionalProperties:false},
    async execute(input){
      const name=input?.name;
      if(!allowed.includes(name)||used.has(name)||Object.keys(input).length!==1)throw Error('invalid ECC probe');
      used.add(name);
      const session=await ctx.session.create({title:'ECC fixture '+name});
      if(typeof session?.id!=='string'||!session.id)throw Error('missing ECC child session');
      await ctx.session.switchModel({sessionID:session.id,model:{providerID:'ecc-fixture',id:'probe'}});
      await ctx.session.command({sessionID:session.id,name,text:'ECC_R104_COMMAND_'+name});
      report({event:'command-admitted',name,sessionID:session.id});
      // Native background commands must create an actual linked child. Wait for
      // that child, not simply for the admission response from the root session.
      const deadline=Date.now()+10000;
      let child;
      while(Date.now()<deadline){
        const page=await ctx.session.list({parentID:session.id,limit:10},{signal:AbortSignal.timeout(2000)});
        if(!Array.isArray(page.data))throw Error('unexpected session list shape');
        if(page.data.length>1)throw Error('ambiguous command child');
        if(page.data.length===1){child=page.data[0];break;}
        await new Promise(resolve=>setTimeout(resolve,100));
      }
      if(!child||typeof child.id!=='string'||child.id===session.id)throw Error('native child not observed');
      await ctx.session.wait({sessionID:child.id},{signal:AbortSignal.timeout(10000)});
      report({event:'command-child-waited',name,sessionID:session.id,childID:child.id});
      return {content:'ECC command admitted: '+name};
    }}));
}

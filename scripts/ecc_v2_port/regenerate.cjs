const fs=require('fs'), path=require('path'), ts=require('typescript');
// Run with TypeScript 5.8.3 available: node regenerate.cjs /path/to/ecc-source/.opencode/tools ./tools
const src=process.argv[2], out=process.argv[3];
if(!src||!out)throw Error('source and output directories required');
fs.mkdirSync(out,{recursive:true});
for(const n of fs.readdirSync(src).filter(n=>n.endsWith('.ts')&&!['index.ts','changed-files.ts'].includes(n))){
 const text=fs.readFileSync(path.join(src,n),'utf8');
 const sf=ts.createSourceFile(n,text,ts.ScriptTarget.Latest,true);let obj;
 function visit(node){if(ts.isCallExpression(node)&&node.expression.getText(sf)==='tool'){if(obj)throw Error('duplicate');obj=node.arguments[0]}ts.forEachChild(node,visit)}visit(sf);
 if(!obj||!ts.isObjectLiteralExpression(obj))throw Error(n);
 const arg=obj.properties.find(p=>p.name?.getText(sf)==='args');
 if(!arg||!ts.isObjectLiteralExpression(arg.initializer))throw Error(n+' args');
 const properties={},required=[];
 for(const p of arg.initializer.properties){let e=p.initializer, schema={}, optional=false;while(ts.isCallExpression(e)&&ts.isPropertyAccessExpression(e.expression)){const name=e.expression.name.text;const a=e.arguments[0];if(name==='describe')schema.description=a.text;else if(name==='optional')optional=true;else if(name==='enum'){schema.type='string';schema.enum=a.elements.map(x=>x.text)}else if(['string','number','boolean'].includes(name))schema.type=name;else throw Error(name);e=e.expression.expression;}
 if(e.getText(sf)!=='tool.schema'||!schema.type)throw Error(n+' schema');properties[p.name.getText(sf)]=schema;if(!optional)required.push(p.name.getText(sf));}
 let modified=text.slice(0,arg.getStart(sf))+'input: '+JSON.stringify({type:'object',properties,required,additionalProperties:false},null,2)+text.slice(arg.end);
 modified=modified.replace(/^import \{ tool, type ToolDefinition \} from "@opencode-ai\/plugin\/tool"\r?\n/m,'').replace(/: ToolDefinition = tool\(\{/,' = ({');
 // Keep the exact original implementation, except bound git subprocess duration and disable external diff.
 if(n==='git-summary.ts') modified=modified.replace('execFileSync("git", args, { cwd, encoding: "utf-8", stdio:', 'execFileSync("git", ["--no-pager", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", ...args], { cwd, timeout: 3000, maxBuffer: 1024 * 1024, encoding: "utf-8", stdio:').replace('"--cached", "--stat"','"--cached", "--no-ext-diff", "--no-textconv", "--stat"').replace('`${baseBranch}...HEAD`, "--stat"','`${baseBranch}...HEAD`, "--no-ext-diff", "--no-textconv", "--stat"');
 const result=ts.transpileModule(modified,{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.ESNext},reportDiagnostics:true});
 if(result.diagnostics?.length) throw Error(JSON.stringify(result.diagnostics));
 fs.writeFileSync(path.join(out,n.replace(/\.ts$/,'.mjs')),'// Adapted from ECC 2.2.3 (Affaan Mustafa / ECC contributors, MIT).\n'+result.outputText);
}

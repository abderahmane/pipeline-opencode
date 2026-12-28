// Trusted local native OpenCode 2.x guard. No custom provider and no spoofed headers.
import fs from 'node:fs';
import path from 'node:path';
const log = '/tmp/r1221-native-http.jsonl';
const armFile = '/tmp/r1221-native-armed';
const routes = {opencode:{origin:'https://opencode.ai',paths:['/inference/openai/v1/chat/completions','/zen/v1/chat/completions','/inference/v1/chat/completions'],env:'OPENCODE_API_KEY'},openrouter:{origin:'https://openrouter.ai',paths:['/api/v1/chat/completions'],env:'OPENROUTER_API_KEY'}};
const zero = value => typeof value === 'number' && Number.isFinite(value) && value === 0;
// Native Model.Info.cost contains tiers with input/output and cache.read/write.
// No cache price means no cache charge; all published tiers must be zero.
export function free(model) {
  return Array.isArray(model?.cost) && model.cost.length > 0 && model.cost.every(t =>
    zero(t?.input) && zero(t?.output) && t.cache && typeof t.cache === 'object' &&
    Object.values(t.cache).every(zero));
}
export async function install(ctx, report, options, phase = () => {}) {
  phase("options");
  const {provider, id, calls, seconds, key, root = '/work', preflight = false, armed = () => true} = options;
  if (!Object.hasOwn(routes,provider) || !id || !Number.isSafeInteger(calls) || calls < 1 ||
      !Number.isSafeInteger(seconds) || seconds < 1 || !key) throw Error('native-guard-setup');
  let attempts = 0;
  const deadline = Date.now()+seconds*1000;
  const deny = reason => { report({event:'denied',reason}); throw Error(reason); };
  // Remove all alternative models, including any paid title/summary fallback.
  // Keep the selected native definition, not a synthetic zero-price override.
  let admitted = false;
  phase("model");
  await ctx.model.transform(editor => {
    admitted = false;
    for (const model of editor.list()) {
      if (model.providerID !== provider || model.id !== id || !free(model)) {
        editor.remove(model.providerID, model.id);
      } else admitted = true;
    }
    if (admitted) editor.default.set(provider,id);
  });
  const identity = event => {
    if (event.model?.providerID !== provider || event.model?.id !== id) deny('native-model-mismatch');
  };
  phase("session-hooks");
  await ctx.session.hook('http.request', async event => {
    if (preflight || !armed()) deny('native-request-refused');
    identity(event);
    if (!admitted) deny('native-price-unverified');
    const request = event.request;
    const url = new URL(request.url);
    if (url.origin !== routes[provider].origin || url.username || url.password || request.method !== 'POST' ||
        !routes[provider].paths.includes(url.pathname)) {
      deny('native-request-refused');
    }
    const raw = await request.clone().text();
    let body;
    try { body = JSON.parse(raw); } catch { deny('native-request-refused'); }
    if (body?.model !== id || raw.includes(key)) deny('native-model-mismatch');
    if (attempts >= calls || Date.now() >= deadline) deny('native-budget-exhausted');
    attempts++;
    report({event:'request'});
  });
  await ctx.session.hook('http.response', event => {
    identity(event);
    report({event:'response',status:event.response.status});
  });
  // No retries outside the immutable native-request budget. Every HTTP attempt
  // is counted by the hook; no unsupported alternative streaming transport.
  await ctx.session.hook('retry', event => { event.decision = {retry:false}; });
  await ctx.session.hook('experimental.ws.handshake', () => deny('native-unsupported-transport'));
  // Repository navigation and creation are ordinary tools. Only the
  // credential-bearing/runtime trees and escaping mutations are forbidden.
  const within = (p, base) => p === base || p.startsWith(base + '/');
  const readable = [root, '/usr/share/doc', '/opt/opencode-v2'];
  const secret = /^(?:\.git|\.ssh|\.env(?:\..*)?|\.npmrc|\.netrc|\.aws|\.gnupg|\.kube|\.docker|\.git-credentials|\.pypirc|\.pgpass|\.vault-token|\.terraform|\.gcloud|id_rsa.*|id_ed25519.*|id_ecdsa.*|\.opencode|opencode\.jsonc?|\.mcp\.json|.*\.(?:pem|key|p12|pfx)|credentials.*\.json|secrets\.json)$/i;
  phase("tool-hook");
  await ctx.tool.hook('execute.before', event => {
    const tool = event.tool;
    if (!['read','edit','write','glob','grep'].includes(tool)) deny('native-tool-protected');
    const mutate = ['edit','write'].includes(tool);
    const input = event.input ?? {};
    // Glob patterns are not a second path escape. Relative patterns and
    // nested wildcards are unrestricted inside the chosen directory.
    if (tool === 'glob' && typeof input.pattern === 'string' &&
        (path.isAbsolute(input.pattern) || input.pattern.split(/[\\/]/).includes('..'))) deny('native-protected-path');
    const p = input.path ?? input.filePath ?? input.file_path ?? input.directory ??
      (['glob','grep'].includes(tool) ? root : undefined);
    if (typeof p !== 'string' || !p) deny('native-protected-path');
    const absolute = path.resolve(root,p);
    const bases = mutate ? [root] : readable;
    if (!bases.some(base=>within(absolute,base))) deny('native-protected-path');
    if (absolute.split('/').some(part=>secret.test(part))) deny('native-protected-path');
    // Resolve the nearest existing parent: write may create a new file or
    // directory, and read of an absent file should return a normal tool error.
    let parent = absolute;
    while (true) {
      try {
        const real = fs.realpathSync(parent);
        if (real !== parent || !bases.some(base=>within(real,base))) deny('native-protected-path');
        break;
      } catch (err) {
        if (err.code !== 'ENOENT' || parent === path.dirname(parent)) deny('native-protected-path');
        parent = path.dirname(parent);
      }
    }
  });
  phase("report");
  report({event:'setup'});
}
export default {id:'pipeline.r1221.native-guard',async setup(ctx) {
  // Do not reuse or overwrite an existing evidence file.
  try {
    const fd = fs.openSync(log,'wx',0o600); fs.closeSync(fd);
  } catch {
    console.error('native-guard-log-open');
    process.exit(70);
  }
  let current = 'options';
  const report = row => fs.appendFileSync(log,JSON.stringify(row)+'\n',{mode:0o600});
  const armed = process.env.PIPELINE_NATIVE_REQUIRE_ARM === '1' ? () => {
    try {
      const info = fs.lstatSync(armFile);
      return info.isFile() && !info.isSymbolicLink() && info.size === 5 &&
        fs.readFileSync(armFile, 'utf8') === 'ready';
    } catch { return false; }
  } : () => true;
  const full = process.env.PIPELINE_NATIVE_MODEL || '';
  const split = full.indexOf('/');
  const provider = full.slice(0,split), id = full.slice(split+1);
  try {
    await install(ctx,report,{provider,id,calls:Number(process.env.PIPELINE_NATIVE_CALLS),
      seconds:Number(process.env.PIPELINE_NATIVE_SECONDS),key:routes[provider] ? process.env[routes[provider].env] : undefined,
      preflight:process.env.PIPELINE_NATIVE_PREFLIGHT==='1',armed}, step => { current = step; });
  } catch {
    // Native client must not proceed on a partially installed cost guard.
    try { report({event:'denied',reason:'native-guard-setup'}); } catch { /* still fail closed */ }
    console.error('native-guard-setup', 'native-guard-' + current);
    process.exit(70);
  }
}};

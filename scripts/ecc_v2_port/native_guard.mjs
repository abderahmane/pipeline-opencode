// Trusted local native OpenCode 2.x guard. No custom provider and no spoofed headers.
import fs from 'node:fs';
import path from 'node:path';
const log = '/tmp/r1221-native-http.jsonl';
const zero = value => typeof value === 'number' && Number.isFinite(value) && value === 0;
// Native Model.Info.cost contains tiers with input/output and cache.read/write.
// No cache price means no cache charge; all published tiers must be zero.
export function free(model) {
  return Array.isArray(model?.cost) && model.cost.length > 0 && model.cost.every(t =>
    zero(t?.input) && zero(t?.output) && t.cache && typeof t.cache === 'object' &&
    Object.values(t.cache).every(zero));
}
export async function install(ctx, report, options) {
  const {provider, id, calls, seconds, key, root = '/work', preflight = false} = options;
  if (provider !== 'opencode' || !id || !Number.isSafeInteger(calls) || calls < 1 ||
      !Number.isSafeInteger(seconds) || seconds < 1 || !key) throw Error('native-guard-setup');
  let attempts = 0;
  const deadline = Date.now()+seconds*1000;
  const deny = reason => { report({event:'denied',reason}); throw Error(reason); };
  // Remove all alternative models, including any paid title/summary fallback.
  // Keep the selected native definition, not a synthetic zero-price override.
  let admitted = false;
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
  await ctx.session.hook('http.request', async event => {
    if (preflight) deny('native-request-refused');
    identity(event);
    if (!admitted) deny('native-price-unverified');
    const request = event.request;
    const url = new URL(request.url);
    if (url.origin !== 'https://opencode.ai' || url.username || url.password || request.method !== 'POST' ||
        !['/inference/openai/v1/chat/completions','/zen/v1/chat/completions','/inference/v1/chat/completions'].includes(url.pathname)) {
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
  await ctx.tool.hook('execute.before', event => {
    if (!['read','edit'].includes(event.tool)) deny('native-read-outside-work');
    const p = event.input?.path ?? event.input?.filePath ?? event.input?.file_path;
    if (typeof p !== 'string' || !p) deny('native-read-outside-work');
    const absolute = path.resolve(root,p);
    let real;
    try { real = fs.realpathSync(absolute); } catch { deny('native-read-outside-work'); }
    if (real !== absolute || !(real === root || real.startsWith(root+'/'))) deny('native-read-outside-work');
  });
  report({event:'setup'});
}
export default {id:'pipeline.r1221.native-guard',async setup(ctx) {
  const fd = fs.openSync(log,'wx',0o600); fs.closeSync(fd);
  const report = row => fs.appendFileSync(log,JSON.stringify(row)+'\n',{mode:0o600});
  const [provider,id] = (process.env.PIPELINE_NATIVE_MODEL || '').split('/');
  try {
    await install(ctx,report,{provider,id,calls:Number(process.env.PIPELINE_NATIVE_CALLS),
      seconds:Number(process.env.PIPELINE_NATIVE_SECONDS),key:process.env.OPENCODE_API_KEY,
      preflight:process.env.PIPELINE_NATIVE_PREFLIGHT==='1'});
  } catch {
    // Native client must not proceed on a partially installed cost guard.
    report({event:'denied',reason:'native-guard-setup'});
    console.error('native-guard-setup');
    process.exit(70);
  }
}};

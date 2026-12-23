const http = require('http');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
// C15: operator-only numeric configuration; never read issue content.
const C15_LIMITS = JSON.parse(process.env.OPENCODE_LIMITS_JSON || '{}');
if (!C15_LIMITS || typeof C15_LIMITS !== 'object' || Array.isArray(C15_LIMITS)) throw new Error('invalid operational limits');
function operationalLimit(name, fallback) {
  const value = Object.hasOwn(C15_LIMITS, name) ? C15_LIMITS[name] : fallback;
  if (!Number.isSafeInteger(value) || value <= 0) throw new Error('invalid operational limit: ' + name);
  return value;
}


// Même séparation que Config : logs dans DATA_DIR, historique dans STATE_DIR,
// avec repli DATA_DIR quand STATE_DIR est vide. HISTORY_FILE/LOG_DIR gardent priorité.
const DATA_DIR = process.env.DATA_DIR || '/data';
const STATE_DIR = process.env.STATE_DIR || DATA_DIR;
const LOG_DIR = process.env.LOG_DIR || path.join(DATA_DIR, '.pipeline-logs');
const HISTORY_FILE = process.env.HISTORY_FILE || path.join(STATE_DIR, '.pipeline-history.jsonl');
const PORT = Number(process.env.LOG_VIEWER_PORT || 7000);
const HOST = process.env.LOG_VIEWER_HOST || '127.0.0.1';
const PASSWORD = process.env.LOG_VIEWER_PASSWORD || '';
const USERNAME = process.env.LOG_VIEWER_USER || 'logs';
const MAX_LOG_BYTES = operationalLimit("log_viewer.max_log_bytes", 8 * 1024 * 1024);
const MAX_HISTORY_BYTES = operationalLimit("log_viewer.max_history_bytes", 64 * 1024 * 1024);
const LOG_NAME = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}\.log$/;
const LOCAL_HOSTS = new Set(['127.0.0.1', '::1', 'localhost']);

class HttpError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

function checkConfig() {
  if (!Number.isInteger(PORT) || PORT < 0 || PORT > 65535) {
    throw new Error('LOG_VIEWER_PORT invalide');
  }
  if (!LOCAL_HOSTS.has(HOST) && !PASSWORD) {
    throw new Error('LOG_VIEWER_PASSWORD requis hors loopback');
  }
  if (!Number.isInteger(AUTH_MAX_FAILURES) || AUTH_MAX_FAILURES < 1 || AUTH_MAX_FAILURES > 1000) throw new Error('Limite auth invalide');
  if (!USERNAME || USERNAME.includes(':') || /[\r\n]/.test(USERNAME + PASSWORD)) {
    throw new Error('Identifiants du visualiseur invalides');
  }
}

function authorized(req) {
  if (!PASSWORD) return true; // seulement en loopback, vérifié avant listen()
  const header = req.headers.authorization || '';
  const match = /^Basic ([A-Za-z0-9+/]+={0,2})$/i.exec(header);
  if (!match || header.length > 4096) return false;
  const supplied = Buffer.from(match[1], 'base64');
  const expected = Buffer.from(USERNAME + ':' + PASSWORD, 'utf8');
  const digest = b => crypto.createHash('sha256').update(b).digest();
  return crypto.timingSafeEqual(digest(supplied), digest(expected));
}

function integerParam(url, name, fallback, max) {
  const values = url.searchParams.getAll(name);
  if (values.length === 0) return fallback;
  if (values.length !== 1 || !/^[1-9][0-9]*$/.test(values[0])) {
    throw new HttpError(400, 'paramètre invalide : ' + name);
  }
  const n = Number(values[0]);
  if (!Number.isSafeInteger(n) || n > max) {
    throw new HttpError(400, 'paramètre hors limites : ' + name);
  }
  return n;
}

function fileError(error) {
  if (['ENOENT', 'ENOTDIR', 'ELOOP', 'EACCES', 'EPERM'].includes(error.code)) {
    return new HttpError(404, 'introuvable');
  }
  return error;
}

// Nom simple, chemin réel confiné, pas de symlink ni de hardlink.
// O_NONBLOCK évite de bloquer sur un FIFO avant fstat().
function openLog(id) {
  if (!LOG_NAME.test(id)) throw new HttpError(400, 'nom de log invalide');
  let fd;
  let directoryFd;
  try {
    const root = fs.realpathSync(LOG_DIR);
    const candidate = path.resolve(root, id);
    const real = fs.realpathSync(candidate);
    if (real !== candidate || !real.startsWith(root + path.sep)) {
      throw new HttpError(404, 'introuvable');
    }
    // Linux (image Alpine) : ancre le parent par descripteur pour éviter une
    // substitution du dossier entre la vérification et l'ouverture du fichier.
    directoryFd = fs.openSync(root,
      fs.constants.O_RDONLY | fs.constants.O_DIRECTORY | fs.constants.O_NOFOLLOW);
    const anchored = '/proc/self/fd/' + directoryFd + '/' + id;
    fd = fs.openSync(anchored,
      fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
    const info = fs.fstatSync(fd);
    if (!info.isFile() || info.nlink !== 1) throw new HttpError(404, 'introuvable');
    return { fd, info };
  } catch (error) {
    if (fd !== undefined) fs.closeSync(fd);
    throw fileError(error);
  } finally {
    if (directoryFd !== undefined) fs.closeSync(directoryFd);
  }
}

function readLog(id) {
  const { fd, info } = openLog(id);
  try {
    // Conserve la fin du log (plus utile pour une sortie en cours), mémoire bornée.
    const length = Math.min(info.size, MAX_LOG_BYTES);
    const buffer = Buffer.alloc(length);
    const n = fs.readSync(fd, buffer, 0, length, Math.max(0, info.size - length));
    return (info.size > length ? '[log tronqué : derniers 8 MiB]\n' : '') +
      buffer.subarray(0, n).toString('utf8');
  } finally { fs.closeSync(fd); }
}

function listLogs() {
  return catalogEntries().map(entry=>entry.name);
}

// Lecture incrémentale bornée : ancre les derniers octets du curseur pour détecter
// réécriture/troncature, y compris sur le même inode. Aucun log hors confinement.
const CHUNK_BYTES = 64 * 1024;
const MAX_DOWNLOAD_BYTES = operationalLimit("log_viewer.max_download_bytes", 64 * 1024 * 1024);
let activeDownloads = 0;
const MAX_RECORD_BYTES = 1024 * 1024;
const failuresByPeer = new Map();
const AUTH_WINDOW_MS = 60000;
const AUTH_MAX_FAILURES = Number(process.env.LOG_VIEWER_AUTH_MAX_FAILURES || 10);

function rateCheck(req) {
  const peer = req.socket.remoteAddress || 'unknown'; // ne fait PAS confiance à X-Forwarded-For
  const now = Date.now();
  for (const [key,value] of failuresByPeer) if (now-value.started>=AUTH_WINDOW_MS) failuresByPeer.delete(key);
  let item = failuresByPeer.get(peer);
  if (item && now - item.started >= AUTH_WINDOW_MS) { failuresByPeer.delete(peer); item = null; }
  if (item && item.count >= AUTH_MAX_FAILURES) throw new HttpError(429, 'trop de tentatives ; réessayer dans une minute');
  return peer;
}
function failedAuth(peer) {
  if (failuresByPeer.size >= 1024 && !failuresByPeer.has(peer)) {
    // Ne pas permettre un contournement par éviction ciblée.
    throw new HttpError(429, 'limite de tentatives atteinte');
  }
  const item = failuresByPeer.get(peer) || { started: Date.now(), count: 0 };
  item.count++;
  failuresByPeer.set(peer, item);
}
function nonnegativeParam(url, name, fallback, max = Number.MAX_SAFE_INTEGER) {
  const values = url.searchParams.getAll(name);
  if (!values.length) return fallback;
  if (values.length !== 1 || !/^(0|[1-9][0-9]*)$/.test(values[0])) throw new HttpError(400, 'paramètre invalide : ' + name);
  const value = Number(values[0]);
  if (!Number.isSafeInteger(value) || value > max) throw new HttpError(400, 'paramètre hors limites : ' + name);
  return value;
}
function singleton(url, name, max = 200) {
  const values = url.searchParams.getAll(name);
  if (!values.length) return '';
  if (values.length !== 1 || values[0].length > max || /[\r\n\0]/.test(values[0])) {
    throw new HttpError(400, 'filtre invalide : ' + name);
  }
  return values[0];
}
// Lot 45 : filtre de période — date (YYYY-MM-DD, interprétée en UTC) ou instant ISO.
// Lot 80 : la FORME ne suffit plus — le moteur JS ROULE les jours hors bornes au
// lieu d'échouer (Date.parse('2026-02-30T00:00:00Z') = le 2 mars), donc une date
// impossible était acceptée et la période glissait en silence d'un mois. Chaque
// champ est vérifié dans ses bornes réelles (mois, jour du mois réel, heures,
// minutes, secondes, décalage horaire) AVANT tout Date.parse.
function periodeValide(value) {
  const m = /^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?(Z|[+-](\d{2}):?(\d{2}))?)?$/.exec(value);
  if (!m) return false;
  const n = v => Number(v);
  const [, y, mo, d, hh, mm, ss, , offH, offM] = m;
  if (n(mo) < 1 || n(mo) > 12) return false;
  // Dernier jour RÉEL du mois demandé (années bissextiles comprises) : 2026-02-30
  // est refusé, 2024-02-29 accepté.
  if (n(d) < 1 || n(d) > new Date(Date.UTC(n(y), n(mo), 0)).getUTCDate()) return false;
  if (hh !== undefined && (n(hh) > 23 || n(mm) > 59 || (ss !== undefined && n(ss) > 59))) return false;
  if (offH !== undefined && (n(offH) > 23 || n(offM) > 59)) return false;
  return true;
}
function periodParam(url, name) {
  const value = singleton(url, name, 40);
  if (value) {
    // La forme suffit-elle ? Non : une date impossible (2026-13-45, 2026-02-30)
    // est rejetée plutôt qu'ignorée silencieusement — un filtre ignoré ou décalé
    // donne des résultats trompeurs.
    if (!periodeValide(value)) throw new HttpError(400, 'filtre invalide : ' + name);
    if (!Number.isFinite(Date.parse(value.length === 10 ? value + 'T00:00:00Z' : value)))
      throw new HttpError(400, 'filtre invalide : ' + name);
  }
  return value;
}
function identity(info) { return info.dev + ':' + info.ino + ':' + info.birthtimeMs; }
function boundaryHash(fd, offset) {
  const length = Math.min(64, offset);
  const buf = Buffer.alloc(length);
  const n = fs.readSync(fd, buf, 0, length, offset - length);
  return crypto.createHash('sha256').update(buf.subarray(0,n)).digest('hex');
}
function logChunk(id, url) {
  const {fd, info} = openLog(id);
  try {
    const generation = identity(info);
    const requested = nonnegativeParam(url, 'offset', null);
    const previousGeneration = singleton(url, 'generation', 100);
    const anchor = singleton(url, 'anchor', 64);
    let reset = requested === null || previousGeneration !== generation || requested > info.size;
    if (!reset && (anchor.length !== 64 || boundaryHash(fd, requested) !== anchor)) reset = true;
    const offset = reset ? Math.max(0, info.size - CHUNK_BYTES) : requested;
    const length = Math.min(CHUNK_BYTES, Math.max(0, info.size - offset));
    const buffer = Buffer.alloc(length);
    const count = fs.readSync(fd, buffer, 0, length, offset);
    const next = offset + count;
    return {generation, offset, next_offset: next, size: info.size, reset,
      truncated: reset && offset > 0, more: next < info.size,
      anchor: boundaryHash(fd, next), data: buffer.subarray(0,count).toString('base64')};
  } finally { fs.closeSync(fd); }
}
function downloadLog(id, res) {
  if(activeDownloads>=4) throw new HttpError(429,'trop de téléchargements simultanés (4 maximum)');
  const {fd, info} = openLog(id);
  if (info.size > MAX_DOWNLOAD_BYTES) { fs.closeSync(fd); throw new HttpError(413, 'log trop volumineux pour téléchargement (64 MiB)'); }
  res.writeHead(200, {'Content-Type':'text/plain; charset=utf-8',
    'Content-Disposition':'attachment; filename="' + id + '"', 'Content-Length':info.size});
  if (!info.size) { fs.closeSync(fd); res.end(); return; }
  // Taille figée à l'ouverture ; autoClose et interruption du client ferment le fd.
  activeDownloads++;
  let released=false;
  const release=()=>{if(!released){released=true;activeDownloads--;}};
  const stream = fs.createReadStream('', {fd, autoClose:true, start:0, end:info.size-1});
  stream.on('close',release);
  stream.on('error',()=>res.destroy());
  res.on('close',()=>stream.destroy());
  stream.pipe(res);
}
function logCatalog() { return catalogEntries(); }

// Associe à chaque fichier de log la date de démarrage de son run (historique
// déjà indexé et caché par signature ; un nom de log est unique et n'appartient
// qu'à un seul run). Aucune lecture supplémentaire après le premier appel.
// Historique au-delà des bornes de l'index (overflow) : aucune date renvoyée,
// le catalogue et les filtres restent utilisables.
function logRunStarts() {
  const map=new Map();
  const opened=openHistory();
  if(opened) {
    try {
      for(const record of (metadataIndex(opened) || [])) {
        if(typeof record.started_at!=='string' || !record.started_at) continue;
        for(const e of (Array.isArray(record.logs)?record.logs:[]))
          if(e&&typeof e.name==='string'&&!map.has(e.name)) map.set(e.name,record.started_at);
      }
    } finally {fs.closeSync(opened.fd);}
  }
  return map;
}

// Générateur inverse par blocs : pas de fichier complet en RAM, limite par ligne.
// Le lecteur garde le fd de l'instantané ; un replace Python n'interrompt pas la lecture.
function filteredCatalog(url) {
  const filters=historyFilters(url);
  const starts=logRunStarts();
  const entries=logCatalog().map(e=>starts.has(e.name)?Object.assign({},e,{started_at:starts.get(e.name)}):e);
  if(!Object.values(filters).some(Boolean)) return entries;
  const names=new Set();
  const opened=openHistory();
  if(opened) {
    try {
      for(const record of selectedRecords(opened,filters)) {
        for(const e of (Array.isArray(record.logs)?record.logs:[])) if(e&&typeof e.name==='string') names.add(e.name);
      }
    } finally {fs.closeSync(opened.fd);}
  }
  return entries.filter(e=>names.has(e.name));
}
function openHistory() {
  let fd;
  try {
    fd=fs.openSync(HISTORY_FILE, fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW|fs.constants.O_NONBLOCK);
    const info=fs.fstatSync(fd);
    if (!info.isFile() || info.nlink!==1) throw new HttpError(404,'introuvable');
    if (info.size > MAX_HISTORY_BYTES) throw new HttpError(413,'historique au-delà de la limite de sécurité (64 MiB)');
    return {fd,info};
  } catch(error) {
    if (fd!==undefined) fs.closeSync(fd);
    if (error.code==='ENOENT') return null;
    throw fileError(error);
  }
}
function* reverseRecords(fd, size) {
  let position=size;
  let pending=Buffer.alloc(0);
  while (position>0) {
    const length=Math.min(64*1024,position);
    position-=length;
    const block=Buffer.alloc(length);
    const n=fs.readSync(fd,block,0,length,position);
    const combined=Buffer.concat([block.subarray(0,n),pending]);
    let end=combined.length;
    for (let i=combined.length-1;i>=0;i--) {
      if (combined[i]!==10) continue;
      const line=combined.subarray(i+1,end);
      if (line.length>MAX_RECORD_BYTES) throw new HttpError(413,'enregistrement historique trop volumineux (1 MiB)');
      {
        const parsed=parseHistoryLine(line);
        if (parsed) yield parsed;
      }
      end=i;
    }
    pending=combined.subarray(0,end);
    if (pending.length>MAX_RECORD_BYTES) throw new HttpError(413,'enregistrement historique trop volumineux (1 MiB)');
  }
  if (pending.length) {const parsed=parseHistoryLine(pending); if(parsed) yield parsed;}
}
function parseHistoryLine(buffer) {
  try {
    const record=JSON.parse(buffer.toString('utf8'));
    return record && typeof record==='object' && !Array.isArray(record) &&
      (!record.repo_results || (Array.isArray(record.repo_results) &&
        record.repo_results.every(r=>r && typeof r==='object' && !Array.isArray(r)))) ? record : null;
  } catch {return null;}
}
function snapshotId(info) {
  return crypto.createHash('sha256').update(identity(info)+':'+info.size+':'+info.mtimeMs).digest('hex');
}
function historyFilters(url) {
  return {issue:singleton(url,'issue',20),repo:singleton(url,'repo'),run:singleton(url,'run',64),
    result:singleton(url,'result',50),q:singleton(url,'q',200),
    from:periodParam(url,'from'),to:periodParam(url,'to'),
    stage:singleton(url,'stage',60),model:singleton(url,'model',120)};
}
// ---- Lot 45 : période, étapes atteintes, modèles IA ----
// Familles de statuts repo_results : « échec de test » vs « blocage de sécurité ».
const TEST_FAMILY_STATUSES = new Set(['tests_failed','tests_env_failed','tests_oom','task_e2e_failed']);
const SECURITY_STATUSES = new Set(['secret_detected','publication_blocked','review_blocked','publication_invalidated']);
const STAGES_REQUIRING_TESTS = new Set(['no_changes','git_error','push_failed','mr_created','mr_failed']);
function periodBounds(f) {
  // Bornes [min,max] de la période (ms) ; mémorisées hors énumération pour ne
  // pas polluer la clé de cache des statistiques (JSON.stringify des filtres).
  if (f.__bounds) return f.__bounds;
  const bounds = {min:null,max:null};
  if (f.from) bounds.min = Date.parse(/^\d{4}-\d{2}-\d{2}$/.test(f.from) ? f.from+'T00:00:00Z' : f.from);
  if (f.to) bounds.max = Date.parse(/^\d{4}-\d{2}-\d{2}$/.test(f.to) ? f.to+'T23:59:59.999Z' : f.to);
  if (!Number.isFinite(bounds.min)) bounds.min = null;
  if (!Number.isFinite(bounds.max)) bounds.max = null;
  Object.defineProperty(f, '__bounds', {value:bounds, enumerable:false, configurable:true});
  return bounds;
}
// Étapes atteintes par un run : phases horodatées (lots 41/45), dernière étape
// confirmée d'un run interrompu, sinon déduction honnête à partir des statuts
// (les enregistrements antérieurs au lot 45 n'ont pas de phases).
function reachedStages(r) {
  if (Array.isArray(r.stages)) return r.stages;   // enregistrement d'index pré-calculé
  const stages = new Set();
  for (const p of (Array.isArray(r.phases)?r.phases:[]))
    if (p && typeof p.phase==='string' && p.phase && p.phase!=='interrupted') stages.add(p.phase);
  const interrupted = (r.interrupted && typeof r.interrupted==='object' && !Array.isArray(r.interrupted)) ? r.interrupted : null;
  if (interrupted && typeof interrupted.last_confirmed_phase==='string' && interrupted.last_confirmed_phase)
    stages.add(interrupted.last_confirmed_phase);
  for (const rr of (Array.isArray(r.repo_results)?r.repo_results:[])) {
    const s = rr && typeof rr.status==='string' ? rr.status : '';
    if (TEST_FAMILY_STATUSES.has(s) || SECURITY_STATUSES.has(s) || STAGES_REQUIRING_TESTS.has(s)) {
      stages.add('tests_attempted');
      if (STAGES_REQUIRING_TESTS.has(s) && s!=='no_changes') stages.add('push_attempted');
      // Lot 80 : une création de MR ÉCHOUÉE (mr_failed) n'est plus comptée comme
      // ayant atteint l'étape mr_created — stage=mr_created ne retient que les MR
      // réellement créées ; l'échec reste vu par result=mr_failed et par
      // stage=push_attempted (le push, lui, a réussi).
      if (s==='mr_created') stages.add('mr_created');
    }
  }
  return [...stages];
}
function collectModels(ai) {
  const models = new Set();
  const byAction = ai && typeof ai==='object' && ai.by_action && typeof ai.by_action==='object' ? ai.by_action : null;
  for (const entry of (byAction?Object.values(byAction):[]))
    if (entry && Array.isArray(entry.models)) for (const m of entry.models) if (typeof m==='string' && m) models.add(m);
  return [...models].sort();
}
function hasModel(r, wanted) {
  if (r.ai && Array.isArray(r.ai.models)) return r.ai.models.some(m=>m.toLocaleLowerCase()===wanted.toLocaleLowerCase());
  const wantedLower = String(wanted).toLocaleLowerCase();
  return collectModels(r.ai).some(m=>m.toLocaleLowerCase()===wantedLower);
}
function matchesRecord(r,f) {
  if (f.run && r.run_id!==f.run) return false;
  if (f.result && r.outcome!==f.result && !(r.repo_results||[]).some(rr=>rr.status===f.result)) return false;
  if (f.repo && !(r.repo_results||[]).some(rr=>rr.repo_name===f.repo) &&
      !(Array.isArray(r.logs)?r.logs:[]).some(e=>e && e.repo===f.repo)) return false;
  if (f.issue && String(r.target_issue)!==f.issue &&
      !(Array.isArray(r.issues)?r.issues:[]).some(i=>String(i)===f.issue) &&
      !(Array.isArray(r.logs)?r.logs:[]).some(e=>e && String(e.issue)===f.issue)) return false;
  if ((f.from || f.to)) {
    const started = r.started_at ? Date.parse(r.started_at) : NaN;
    if (!Number.isFinite(started)) return false;
    const bounds = periodBounds(f);
    if (bounds.min!==null && started<bounds.min) return false;
    if (bounds.max!==null && started>bounds.max) return false;
  }
  if (f.stage && !reachedStages(r).includes(f.stage)) return false;
  if (f.model && !hasModel(r,f.model)) return false;
  if (f.q && !JSON.stringify(r).toLocaleLowerCase().includes(f.q.toLocaleLowerCase())) return false;
  return true;
}
function historyPage(url) {
  const limit=integerParam(url,'limit',50,500);
  const offset=nonnegativeParam(url,'offset',0,1000000);
  const filters=historyFilters(url);
  const expected=singleton(url,'snapshot',64);
  const opened=openHistory();
  if (!opened) return {records:[],next_offset:null,snapshot:'empty'};
  const {fd,info}=opened;
  try {
    const snapshot=snapshotId(info);
    if (expected && expected!==snapshot) throw new HttpError(409,'historique modifié ; recommencer à la première page');
    const rows=[];let seen=0;let more=false;let bytes=0;
    for (const record of reverseRecords(fd,info.size)) {
      if (!matchesRecord(record,filters)) continue;
      if (seen++<offset) continue;
      const recordBytes=Buffer.byteLength(JSON.stringify(record));
      if (rows.length===limit || (rows.length && bytes+recordBytes>4*1024*1024)) {more=true;break;}
      rows.push(record);bytes+=recordBytes;
    }
    return {records:rows,next_offset:more?offset+rows.length:null,snapshot};
  } finally {fs.closeSync(fd);}
}
function computeStats(records) {
  let total=0,completed=0,success=0,durationSum=0,durationCount=0,tasksOk=0,tasksKo=0,mr=0;
  let maxPeak=null,peakSum=0,peakCount=0,oom=0,shieldRuns=0,critical=0,high=0,blocked=0;
  let aiRuns=0,aiCalls=0,aiFailed=0,aiTimeouts=0,aiSec=0;
  let secRuns=0,secScans=0,secMs=0;
  let costRecords=0,costSum=0,costEstimated=false;
  for(const r of records) {
    total++;
    const repos=r.repo_results||[];
    if(r.outcome==='completed') {
      completed++;
      if(!(r.tasks_ko||0) && repos.every(rr=>['mr_created','no_changes'].includes(rr.status))) success++;
    }
    if(r.duration_sec!==null && r.duration_sec!==undefined) {durationSum+=Number(r.duration_sec);durationCount++;}
    tasksOk+=Number(r.tasks_ok||0);tasksKo+=Number(r.tasks_ko||0);
    mr+=repos.filter(rr=>rr.status==='mr_created').length;
    oom+=repos.filter(rr=>rr.status==='tests_oom').length;
    const peak=r.memory_peak_bytes;
    if(Number.isInteger(peak)&&peak>0){maxPeak=Math.max(maxPeak||0,peak);peakSum+=peak;peakCount++;}
    const sh=r.agentshield;
    if(sh&&typeof sh==='object'&&!Array.isArray(sh)){
      shieldRuns++;critical+=Number(sh.critical||0);high+=Number(sh.high||0);blocked+=Number(sh.blocked||0);
    }
    // Lot 45 : consommation IA observable et coûts HONNÊTES — un coût n'est
    // agrégé que s'il est réellement présent dans les données, jamais estimé.
    const ai=r.ai;
    if(ai&&typeof ai==='object'&&!Array.isArray(ai)){
      aiRuns++;aiCalls+=Number(ai.calls||0);aiFailed+=Number(ai.failed||0);
      aiTimeouts+=Number(ai.timeouts||0);aiSec+=Number(ai.total_sec||0);
    }
    // Lot 48 : durée des contrôles de sécurité MESURÉE (champ sec, lot 46) —
    // agrégée comme l'est l'IA : rien n'est inventé, un run sans sec ne compte pas.
    const sec=r.sec;
    if(sec&&typeof sec==='object'&&!Array.isArray(sec)){
      secRuns++;secScans+=Number(sec.count||0);secMs+=Number(sec.total_ms||0);
    }
    if(typeof r.cost==='number'&&Number.isFinite(r.cost)){
      costRecords++;costSum+=r.cost;if(r.cost_estimated===true)costEstimated=true;
    }
  }
  return {total_runs:total,completed_runs:completed,success_rate:completed?success/completed*100:null,
    avg_duration_sec:durationCount?durationSum/durationCount:null,total_tasks_ok:tasksOk,
    total_tasks_ko:tasksKo,total_mr_created:mr,max_memory_peak_bytes:maxPeak,
    avg_memory_peak_bytes:peakCount?Math.trunc(peakSum/peakCount):null,total_tests_oom:oom,
    shield_runs:shieldRuns,total_shield_critical:critical,total_shield_high:high,total_shield_blocked:blocked,
    ai_runs:aiRuns,total_ai_calls:aiCalls,total_ai_failed:aiFailed,total_ai_timeouts:aiTimeouts,
    total_ai_sec:Math.round(aiSec*10)/10,
    sec_runs:secRuns,total_sec_scans:secScans,total_sec_ms:Math.round(secMs),
    cost_records:costRecords,total_cost:costRecords?costSum:null,total_cost_estimated:costEstimated};
}

// Cache local au processus, borné, jamais sur les octets des logs.
const CATALOG_TTL_MS = 1000;
const INDEX_MAX_BYTES = 8 * 1024 * 1024;
const INDEX_MAX_RECORDS = 10000;
let catalogCache = null;
let metadataCache = null;
const statsCache = new Map();
function fileSignature(info) {
  return [info.dev, info.ino, info.size, info.mtimeMs, info.ctimeMs].join(':');
}
function directorySignature() {
  try {
    const real=fs.realpathSync(LOG_DIR), info=fs.statSync(real);
    return real + ':' + fileSignature(info);
  } catch(error) {
    if(error.code==='ENOENT') return 'missing';
    throw error;
  }
}
function catalogEntries() {
  const signature=directorySignature(),now=Date.now();
  if(catalogCache && catalogCache.signature===signature && now-catalogCache.time<CATALOG_TTL_MS) {
    return catalogCache.entries;
  }
  let names;
  try{names=fs.readdirSync(LOG_DIR);}catch(error){if(error.code==='ENOENT') names=[];else throw error;}
  if(names.length>20000) throw new HttpError(413,'trop de fichiers de logs (20000 maximum)');
  const entries=[];
  for(const name of names.filter(n=>LOG_NAME.test(n))) {
    try {
      const {fd,info}=openLog(name);fs.closeSync(fd);
      entries.push({name,size:info.size,modified:info.mtimeMs});
    }catch(error){if(!(error instanceof HttpError)||error.status!==404) throw error;}
  }
  entries.sort((a,b)=>b.modified-a.modified);
  catalogCache={signature,time:now,entries};
  return entries;
}
function metadataIndex(opened) {
  const signature=opened?fileSignature(opened.info):'missing';
  if(metadataCache && metadataCache.signature===signature) return metadataCache.records;
  const records=[];let bytes=0,overflow=false;
  if(opened) {
    for(const r of reverseRecords(opened.fd,opened.info.size)) {
      // Conserver seulement les champs utilisés par filtres/statistiques,
      // jamais prompts, notes ou sorties volumineuses. Lot 45 : étapes
      // pré-calculées, modèles IA et tentatives pour les nouveaux filtres.
      const ai=(r.ai && typeof r.ai==='object' && !Array.isArray(r.ai)) ?
        {calls:Number(r.ai.calls||0),failed:Number(r.ai.failed||0),timeouts:Number(r.ai.timeouts||0),
         total_sec:Number(r.ai.total_sec||0),models:collectModels(r.ai)} : undefined;
      // Lot 48 : sec borné (compteurs uniquement) pour les statistiques.
      const sec=(r.sec && typeof r.sec==='object' && !Array.isArray(r.sec)) ?
        {count:Number(r.sec.count||0),total_ms:Number(r.sec.total_ms||0)} : undefined;
      // Lot 80 : le coût voyage avec le résumé — sans lui, les statistiques SANS
      // filtre de recherche (chemin index) ne voyaient jamais r.cost alors que le
      // chemin streaming (recherche q) le voyait : « pas de coût » d'un côté, un
      // total de l'autre. Même convention que ai/sec : absent si non mesuré.
      const record={run_id:r.run_id,target_issue:r.target_issue,
        cost:(typeof r.cost==='number'&&Number.isFinite(r.cost))?r.cost:undefined,
        cost_estimated:r.cost_estimated===true?true:undefined,
        issues:Array.isArray(r.issues)?r.issues.filter(i=>Number.isInteger(i)):[],
        attempt_no:r.attempt_no,outcome:r.outcome,started_at:r.started_at,
        duration_sec:r.duration_sec,tasks_ok:r.tasks_ok,tasks_ko:r.tasks_ko,
        memory_peak_bytes:r.memory_peak_bytes,agentshield:r.agentshield,
        error:typeof r.error==='string'?r.error.slice(0,300):r.error,
        stopped_reason:typeof r.stopped_reason==='string'?r.stopped_reason.slice(0,60):r.stopped_reason,
        stages:reachedStages(r),ai,sec,
        repo_results:(r.repo_results||[]).map(rr=>({repo_name:rr.repo_name,status:rr.status})),
        logs:(Array.isArray(r.logs)?r.logs:[]).filter(e=>e&&typeof e.name==='string'&&LOG_NAME.test(e.name))
          .map(e=>({name:e.name,repo:e.repo,issue:e.issue}))};
      bytes+=Buffer.byteLength(JSON.stringify(record));
      if(bytes>INDEX_MAX_BYTES || records.length>=INDEX_MAX_RECORDS){overflow=true;break;}
      records.push(record);
    }
  }
  // Gros historique : laisser le traitement borné en streaming prendre le relais.
  metadataCache={signature,records:overflow?null:records};
  statsCache.clear();
  return metadataCache.records;
}
function* selectedRecords(opened,filters) {
  // q est une recherche dans le JSON entier : ne pas la restreindre au résumé.
  const index=filters.q?null:metadataIndex(opened);
  const records=index!==null?index:(opened?reverseRecords(opened.fd,opened.info.size):[]);
  for(const record of records) if(matchesRecord(record,filters)) yield record;
}
function cachedStats(url,days) {
  const filters=historyFilters(url),opened=openHistory();
  try {
    const signature=opened?fileSignature(opened.info):'missing';
    const key=JSON.stringify([signature,days,filters]);
    const now=Date.now(),cached=statsCache.get(key);
    if(cached && now-cached.time<1000){
      statsCache.delete(key);statsCache.set(key,cached);
      return cached.value;
    }
    const cutoff=now-days*86400*1000;
    const bounds=periodBounds(filters);
    function* selected() {
      for(const r of selectedRecords(opened,filters)) {
        if(!r.started_at) continue;
        const started=Date.parse(r.started_at);
        if(!Number.isFinite(started) || started<cutoff) continue;
        if(bounds.min!==null && started<bounds.min) continue;
        if(bounds.max!==null && started>bounds.max) continue;
        yield r;
      }
    }
    const value=computeStats(selected());
    statsCache.set(key,{time:now,value});
    while(statsCache.size>32) statsCache.delete(statsCache.keys().next().value);
    return value;
  }finally{if(opened) fs.closeSync(opened.fd);}
}

function handleRequest(req, res) {
  // Health minimal sans contenu/chemins/secrets : checker Docker sans tokens en argv.
  if (req.method === 'GET' && req.url === '/healthz') {
    res.writeHead(200, {'Content-Type':'application/json'});res.end('{"status":"ok"}');return;
  }
  const peer = rateCheck(req);
  if (!authorized(req)) {
    failedAuth(peer);
    res.setHeader('WWW-Authenticate', 'Basic realm="OpenCode logs", charset="UTF-8"');
    throw new HttpError(401, 'authentification requise');
  }
  if (req.method !== 'GET') {
    res.setHeader('Allow', 'GET');
    throw new HttpError(405, 'méthode refusée');
  }
  // N'utilise jamais l'en-tête Host comme base de parsing.
  let url;
  try { url = new URL(req.url, 'http://localhost'); }
  catch { throw new HttpError(400, 'URL invalide'); }

  if (url.pathname === '/api/log-catalog') {
    res.writeHead(200, {'Content-Type':'application/json'});res.end(JSON.stringify(filteredCatalog(url)));return;
  }
  if (url.pathname.startsWith('/api/chunk/')) {
    let id;try{id=decodeURIComponent(url.pathname.slice('/api/chunk/'.length));}catch{throw new HttpError(400,'encodage invalide');}
    const content=logChunk(id,url);
    res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify(content));return;
  }
  if (url.pathname.startsWith('/api/download/')) {
    let id;try{id=decodeURIComponent(url.pathname.slice('/api/download/'.length));}catch{throw new HttpError(400,'encodage invalide');}
    downloadLog(id,res);return;
  }
  if (url.pathname === '/api/history-page') {
    const page=historyPage(url);
    res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify(page));return;
  }

  if (url.pathname === '/api/logs') {
    const content = JSON.stringify(listLogs());
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(content);
    return;
  }

  if (url.pathname.startsWith('/api/log/')) {
    let id;
    try { id = decodeURIComponent(url.pathname.slice('/api/log/'.length)); }
    catch { throw new HttpError(400, 'encodage invalide'); }
    const content = readLog(id); // lit AVANT d'envoyer 200
    res.writeHead(200, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end(content);
    return;
  }

  if (url.pathname === '/api/history') {
    const limit = integerParam(url, 'limit', 50, 500);
    const recent = historyPage(url).records;
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(recent));
    return;
  }

  if (url.pathname === '/api/stats') {
    const days = integerParam(url, 'days', 7, 3650);
    const stats=cachedStats(url,days);
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ days, ...stats }));
    return;
  }

  if (url.pathname !== '/') throw new HttpError(404, 'introuvable');
  // Lot 82 (audit VIE-08) : Content-Security-Policy avec un nonce UNIQUE par page
  // (généré ici, Cache-Control: no-store déjà posé sur toutes les réponses). Le
  // client est un script inline : sans nonce, il faudrait script-src 'unsafe-inline'
  // qui n'apporterait aucune protection. Les styles restent inline (bloc <style>
  // et attributs générés par le client, ex. barres d'étapes) : style-src
  // 'unsafe-inline' est la limite assumée, documentée au README « Garanties et
  // limites » du viewer. Pas d'images, pas de formulaires, pas de WebSocket dans
  // le client : tout le reste est fermé (default-src 'none').
  const nonce = crypto.randomBytes(16).toString('base64');
  res.setHeader('Content-Security-Policy',
    "default-src 'none'; script-src 'nonce-" + nonce + "'; style-src 'unsafe-inline'; "
    + "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'");
  res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
  res.end(`<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<title>OpenCode — logs en direct</title>
<style>
  body { font-family: -apple-system, sans-serif; margin: 0; height: 100vh; background: #0d1117; color: #c9d1d9; display: flex; flex-direction: column; }
  nav { display: flex; gap: 4px; padding: 8px 12px; border-bottom: 1px solid #30363d; flex-shrink: 0; }
  nav button { background: none; border: none; color: #8b949e; padding: 8px 14px; cursor: pointer;
               border-radius: 6px; font-size: 13px; font-weight: 600; }
  nav button:hover { background: #21262d; }
  nav button.active { background: #1f6feb; color: #fff; }
  .view { flex: 1; display: none; overflow: hidden; min-height: 0; }
  .view.active { display: flex; }

  /* --- Vue Logs --- */
  #view-logs aside { width: 280px; overflow-y: auto; border-right: 1px solid #30363d; padding: 8px; flex-shrink: 0; }
  #view-logs aside button { display: block; width: 100%; text-align: left; background: none; border: none;
                 color: #c9d1d9; padding: 8px; cursor: pointer; border-radius: 4px; font-size: 13px; }
  #view-logs aside button:hover, #view-logs aside button.active { background: #21262d; }
  #view-logs main { flex: 1; padding: 12px; overflow: hidden; display: flex; flex-direction: column; min-width: 0; }
  #log-meta { color: #8b949e; font-size: 12px; padding: 2px 0 6px; flex-shrink: 0; }
  #list button .log-when { display: block; color: #8b949e; font-size: 11px; margin-top: 2px; }
  pre { flex: 1; overflow-y: auto; white-space: pre-wrap; word-break: break-word;
        font-family: ui-monospace, SFMono-Regular, monospace; font-size: 13px; margin: 0; }
  h2 { margin: 4px 0 12px; font-size: 14px; color: #8b949e; font-weight: 600; }

  /* --- Vue Historique --- */
  #view-history { flex-direction: column; overflow-y: auto; padding: 16px; }
  .stats-bar { display: flex; gap: 8px; margin-bottom: 16px; flex-wrap: wrap; }
  .stats-bar button { background: #21262d; border: 1px solid #30363d; color: #c9d1d9; padding: 6px 12px;
                       border-radius: 6px; cursor: pointer; font-size: 12px; }
  .stats-bar button.active { background: #1f6feb; border-color: #1f6feb; color: #fff; }
  .stats-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; margin-bottom: 20px; }
  .card { background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 12px; }
  .card .label { font-size: 11px; color: #8b949e; text-transform: uppercase; letter-spacing: 0.04em; }
  .card .value { font-size: 22px; font-weight: 700; margin-top: 4px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th { text-align: left; color: #8b949e; font-weight: 600; padding: 8px; border-bottom: 1px solid #30363d; font-size: 11px; text-transform: uppercase; }
  td { padding: 8px; border-bottom: 1px solid #21262d; vertical-align: top; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 600; }
  .badge-success { background: #1a7f37; color: #fff; }
  .badge-partial { background: #9a6700; color: #fff; }
  .badge-error { background: #cf222e; color: #fff; }
  .badge-neutral { background: #30363d; color: #c9d1d9; }
  .mr-link { color: #58a6ff; text-decoration: none; font-size: 12px; }
  .mr-link:hover { text-decoration: underline; }
  .tools { display:flex; gap:10px; flex-wrap:wrap; align-items:center; margin:8px 0; }
  .tools input { max-width:180px; background:#161b22; color:#c9d1d9; border:1px solid #30363d; padding:4px; }
  .tools a { color:#58a6ff; }
  mark { background:#9a6700; color:white; }
  .request-error { background: #3a1820; color: #ffb4b4; padding: 10px; margin: 8px 0; border-radius: 6px; }
  .request-error button { margin-left: 10px; cursor: pointer; }
  .run-link { display: block; margin-top: 5px; color: #58a6ff; }
  .empty { color: #8b949e; padding: 20px; text-align: center; }

  /* --- Lot 45 : détail d'un run, événements corrélés, causes --- */
  .detail-toggle { background: #21262d; border: 1px solid #30363d; color: #c9d1d9; padding: 3px 10px;
                   border-radius: 6px; cursor: pointer; font-size: 12px; }
  .detail-toggle:hover { background: #1f6feb; color: #fff; }
  tr.detail-row > td { background: #161b22; border-bottom: 2px solid #30363d; padding: 12px 16px; }
  .detail-section { margin: 0 0 14px; }
  .detail-section:last-child { margin-bottom: 0; }
  .detail-section h3 { margin: 0 0 6px; font-size: 11px; color: #8b949e; text-transform: uppercase; letter-spacing: 0.04em; }
  .kv { font-size: 12px; color: #c9d1d9; }
  .kv code { background: #0d1117; padding: 1px 5px; border-radius: 4px; }
  .events { list-style: none; margin: 0; padding: 0; font-size: 12px; }
  .events li { padding: 3px 0; border-bottom: 1px dashed #21262d; }
  .events li:last-child { border-bottom: none; }
  .ev-time { color: #8b949e; margin-right: 8px; }
  .ev-badge { display: inline-block; padding: 1px 7px; border-radius: 8px; font-size: 10px; font-weight: 600; margin-right: 8px; }
  .ev-start { background: #1f6feb; color: #fff; }
  .ev-stage { background: #30363d; color: #c9d1d9; }
  .ev-success { background: #1a7f37; color: #fff; }
  .ev-tech { background: #9a6700; color: #fff; }
  .ev-security { background: #cf222e; color: #fff; }
  .ev-timeout { background: #6e40c9; color: #fff; }
  .ev-neutral { background: #30363d; color: #c9d1d9; }
  .durations { font-size: 12px; }
  .durations li { list-style: none; padding: 2px 0; }
  .stage-bar { display: inline-block; height: 8px; background: #1f6feb; border-radius: 4px; vertical-align: middle; margin-left: 8px; }
  .cause-securite { color: #ff7b72; font-weight: 600; }
  .cause-technique { color: #d29922; font-weight: 600; }
  .cause-succes { color: #3fb950; font-weight: 600; }
  .cost-note { color: #8b949e; font-size: 12px; }
  .attempts { font-size: 12px; }
  .attempts li { list-style: none; padding: 2px 0; }
</style>
</head>
<body>
<nav>
  <button id="tab-logs" class="active">📄 Logs</button>
  <button id="tab-history">📊 Historique</button>
</nav>

<div id="view-logs" class="view active">
  <aside><div id="run-filter"></div><div id="list-error" class="request-error" role="alert" hidden></div><div id="list"></div></aside>
  <main>
    <h2 id="current">Sélectionne une tâche à gauche</h2>
    <div class="tools">
      <button id="pause">Pause</button>
      <a id="download" href="#" download hidden>Télécharger (64 MiB max)</a>
      <label>Recherche <input id="log-search" maxlength="200" placeholder="Texte dans la fenêtre affichée"></label>
      <span id="search-count"></span>
      <span id="live-status"></span>
    </div>
    <div id="log-meta" hidden></div>
    <div id="content-error" class="request-error" role="alert" hidden></div><pre id="content"></pre>
  </main>
</div>

<div id="view-history" class="view">
  <p>Historique paginé des runs conservés. Les filtres portent sur les métadonnées, pas sur le contenu des fichiers.</p>
  <div class="tools">
    <label>Issue <input id="filter-issue" maxlength="20"></label>
    <label>Repo <input id="filter-repo" maxlength="200"></label>
    <label>Run <input id="filter-run" maxlength="64"></label>
    <label>Résultat <input id="filter-result" maxlength="50" placeholder="tests_oom, completed…"></label>
    <label>Début <input id="filter-from" maxlength="40" placeholder="2026-10-01"></label>
    <label>Fin <input id="filter-to" maxlength="40" placeholder="2026-10-31"></label>
    <label>Étape <input id="filter-stage" maxlength="60" placeholder="pushed, mr_created…"></label>
    <label>Modèle <input id="filter-model" maxlength="120" placeholder="glm-flash/…"></label>
    <button id="filter-apply">Filtrer</button><button id="filter-clear">Effacer</button>
  </div>
  <div class="tools"><button id="page-first">Première page</button><button id="page-next">Suivante</button><span id="page-status"></span></div>
  <div class="stats-bar">
    <button data-days="7" class="active">7 jours</button>
    <button data-days="30">30 jours</button>
    <button data-days="90">90 jours</button>
  </div>
  <div id="stats-error" class="request-error" role="alert" hidden></div>
  <div class="stats-cards" id="stats-cards"></div>
  <div id="history-error" class="request-error" role="alert" hidden></div>
  <table>
    <thead>
      <tr><th>Démarré</th><th>Statut</th><th>Branche</th><th>Tâches</th><th>Durée</th><th>Repos / MR</th><th>Logs du run</th><th>Détail</th></tr>
    </thead>
    <tbody id="history-rows"></tbody>
  </table>
</div>

<script nonce="${nonce}">
// ============ Navigation entre les deux vues ============
let activeView = 'logs';
function switchView(name) {
  activeView = name;
  if (name === 'logs') {cancelScope('stats');cancelScope('history');}
  else {cancelScope('list');cancelScope('content');}
  document.getElementById('tab-logs').className = name === 'logs' ? 'active' : '';
  document.getElementById('tab-history').className = name === 'history' ? 'active' : '';
  document.getElementById('view-logs').className = 'view' + (name === 'logs' ? ' active' : '');
  document.getElementById('view-history').className = 'view' + (name === 'history' ? ' active' : '');
  if (name === 'history') refreshHistory();
  else {refreshList();refreshContent();}
}
document.getElementById('tab-logs').onclick = () => switchView('logs');
document.getElementById('tab-history').onclick = () => switchView('history');

// Erreurs contextualisées : ne pas afficher du HTML/une page de proxy en guise de log.
const busy = new Set();
const failures = new Map();
// Un seul ticket par panneau ; seul son propriétaire peut libérer le verrou.
const activeRequests = new Map();
const retryStates = new Map();
let pageSuspended = false;
const REQUEST_TIMEOUT_MS = ${operationalLimit("log_viewer.request_timeout_ms", 10000)};
const BACKOFF_BASE_MS = 2000;
const BACKOFF_MAX_MS = 30000;
const RETRY_AFTER_MAX_MS = 300000;
class RequestCancelled extends Error {}
function cancelScope(scope) {
  const ticket = activeRequests.get(scope);
  if (!ticket) return;
  activeRequests.delete(scope);
  busy.delete(scope);
  ticket.cancelled = true;
  if (ticket.cancelReject) ticket.cancelReject(new RequestCancelled());
  ticket.controller.abort();
}
function beginRefresh(scope, key, force) {
  if (document.hidden || pageSuspended) return null;
  const previous = activeRequests.get(scope);
  if (previous && previous.key === key) return null;
  if (previous) cancelScope(scope);
  const retry = retryStates.get(scope);
  const now = Date.now();
  if (retry && (now < retry.serverUntil || (!force && now < retry.until))) return null;
  const ticket = {scope, key, controller:new AbortController(), cancelled:false, cancelReject:null, timedOut:false};
  activeRequests.set(scope, ticket);
  busy.add(scope);
  return ticket;
}
function isCurrent(ticket) {
  return !document.hidden && !pageSuspended && !ticket.cancelled && activeRequests.get(ticket.scope) === ticket;
}
function endRefresh(ticket) {
  if (activeRequests.get(ticket.scope) !== ticket) return;
  activeRequests.delete(ticket.scope);
  busy.delete(ticket.scope);
}
function succeeded(ticket) {
  if (isCurrent(ticket)) retryStates.delete(ticket.scope);
}
function failed(ticket, error, retry) {
  if (!isCurrent(ticket) || error instanceof RequestCancelled) return;
  const previous = retryStates.get(ticket.scope);
  const count = Math.min(5, (previous ? previous.count : 0) + 1);
  const now = Date.now();
  const wait = Math.min(BACKOFF_MAX_MS, BACKOFF_BASE_MS * Math.pow(2, count - 1));
  const serverWait = error.retryAfterMs || 0;
  retryStates.set(ticket.scope, {count, until:now + Math.max(wait, serverWait), serverUntil:now + serverWait});
  const hint = serverWait ? ' Réessai autorisé dans ' + Math.ceil(serverWait/1000) + ' s.'
    : ' Rafraîchissement automatique ralenti (' + Math.ceil(wait/1000) + ' s).';
  showFailure(ticket.scope, error.message + hint, () => retry(true));
}
function retryAfterMs(res) {
  const value = res.headers && res.headers.get ? res.headers.get('Retry-After') : null;
  if (!value) return 0;
  let delay;
  if (/^[0-9]+$/.test(value.trim())) delay = Number(value.trim()) * 1000;
  else delay = Date.parse(value) - Date.now();
  return Number.isFinite(delay) ? Math.min(RETRY_AFTER_MAX_MS, Math.max(0, delay)) : 0;
}
function showFailure(scope, message, retry) {
  failures.set(scope, message);
  const el = document.getElementById(scope + '-error');
  el.hidden = false;
  el.textContent = message + ' ';
  const button = document.createElement('button');
  button.textContent = 'Réessayer';
  button.onclick = retry;
  el.appendChild(button);
}
function clearFailure(scope) {
  failures.delete(scope);
  const el = document.getElementById(scope + '-error');
  el.hidden = true;
  el.textContent = '';
}
function responseMessage(status, scope) {
  if (status === 401 || status === 403) return 'Accès refusé : vérifier les identifiants et les permissions.';
  if (status === 404) return scope === 'content'
    ? 'Fichier absent ou supprimé (purge/rotation), ou lecture refusée.'
    : 'Ressource introuvable : vérifier le chemin du viewer.';
  if (status === 409) return 'Historique modifié : revenir à la première page.';
  if (status === 429) return 'Trop de tentatives : attendre une minute puis Réessayer.';
  if (status === 413) return 'Enregistrement historique trop volumineux (1 MiB) ou fichier au-delà de 64 MiB.';
  if (status >= 500) return 'Serveur indisponible ou erreur interne. Réessayer.';
  return 'Requête refusée (HTTP ' + status + ').';
}
async function apiRequest(endpoint, scope, json = true, ticket) {
  // Le délai couvre fetch ET le corps. La course libère le ticket même si
  // un transport de test/extensions ne termine pas sa promesse après abort.
  const interrupted = new Promise((resolve, reject) => {ticket.cancelReject = reject;});
  const timer = setTimeout(() => {
    ticket.timedOut = true;
    ticket.cancelReject(new Error('Délai dépassé (10 s) : Réessayer.'));
    ticket.controller.abort();
  }, REQUEST_TIMEOUT_MS);
  const operation = async () => {
    let res;
    try {
      res = await fetch((endpoint.startsWith('/') ? endpoint.slice(1) : endpoint),
        {cache:'no-store', signal:ticket.controller.signal});
    } catch {
      if (ticket.cancelled || ticket.timedOut) throw new RequestCancelled();
      throw new Error('Serveur indisponible : connexion interrompue ou problème réseau.');
    }
    if (!res.ok) {
      const error = new Error(responseMessage(res.status, scope));
      if (res.status === 429 || res.status === 503) error.retryAfterMs = retryAfterMs(res);
      throw error;
    }
    try {return json ? await res.json() : await res.text();}
    catch {
      if (ticket.cancelled || ticket.timedOut) throw new RequestCancelled();
      throw new Error('Réponse invalide du serveur. Réessayer.');
    }
  };
  try {return await Promise.race([operation(), interrupted]);}
  finally {clearTimeout(timer);ticket.cancelReject = null;}
}

// Vue Logs : les anciens noms restent lisibles ; un run filtré n'ouvre pas un autre run.
const initialParams = new URLSearchParams(location.search);
let current = initialParams.get('log');
let runFilter = initialParams.get('run');
if (runFilter && !/^[a-f0-9]{32}$/.test(runFilter)) runFilter = null;
let userPickedManually = !!current;
let paused = false;
let logCursor = null;
let logText = '';
let logDecoder = new TextDecoder();
const DISPLAY_LIMIT = 1024 * 1024;
let filterValues = {issue:'', repo:'', run:'', result:'', from:'', to:'', stage:'', model:''};
let catalogByName = new Map();
function renderLogMeta() {
  const el = document.getElementById('log-meta');
  const entry = current ? catalogByName.get(current) : null;
  if (!entry) { el.hidden = true; el.textContent = ''; return; }
  const bits = ['Dernière écriture : ' + fmtDateFull(entry.modified), fmtSize(entry.size)];
  if (entry.started_at) bits.push('Run démarré : ' + fmtDateFull(entry.started_at));
  el.textContent = bits.join(' · ');
  el.hidden = false;
}
let historyOffset = 0;
let historySnapshot = '';
let historyNext = null;
function resetLog(cancel = true) {
  if (cancel) cancelScope('content');
  logCursor = null; logText = ''; logDecoder = new TextDecoder();
  document.getElementById('content').textContent = '';
}
function renderLogText() {
  const query = document.getElementById('log-search').value || '';
  const pre = document.getElementById('content');
  const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
  // Lot 45 : le texte affiché est TOUJOURS passé par maskSecrets — la recherche
  // s'opère sur le texte masqué (décalages cohérents avec ce qui est montré).
  const shown = maskSecrets(logText);
  let hits = 0;
  if (!query) pre.textContent = shown;
  else {
    const lower = shown.toLocaleLowerCase(), needle = query.toLocaleLowerCase();
    const parts = []; let start = 0, index;
    while ((index = lower.indexOf(needle, start)) !== -1) {
      parts.push(escapeHtml(shown.slice(start,index)));
      parts.push('<mark>' + escapeHtml(shown.slice(index,index+query.length)) + '</mark>');
      start = index+query.length; hits++;
      if (hits>=10000) break;
    }
    parts.push(escapeHtml(shown.slice(start)));
    pre.innerHTML = parts.join('');
  }
  document.getElementById('search-count').textContent = query ? hits + ' occurrence(s) dans la fenêtre' : '';
  if (atBottom) pre.scrollTop = pre.scrollHeight;
}
document.getElementById('log-search').oninput = renderLogText;
document.getElementById('pause').onclick = () => {
  paused = !paused;
  if (paused) cancelScope('content');
  document.getElementById('pause').textContent = paused ? 'Reprendre' : 'Pause';
  document.getElementById('live-status').textContent = paused ? 'Suivi en pause' : 'Suivi actif';
  if (!paused) refreshContent();
};
function filtersQuery() {
  const params = new URLSearchParams();
  for (const [key,value] of Object.entries(filterValues)) if (value) params.set(key,value);
  return params;
}
function resetPage() {cancelScope('history');historyOffset=0;historySnapshot='';historyNext=null;}
document.getElementById('filter-apply').onclick = () => {
  for (const scope of ['list','content','stats','history']) cancelScope(scope);
  for (const key of Object.keys(filterValues)) filterValues[key] = (document.getElementById('filter-'+key).value || '').trim();
  resetPage(); refreshList(); refreshHistory();
};
document.getElementById('filter-clear').onclick = () => {
  for (const scope of ['list','content','stats','history']) cancelScope(scope);
  for (const key of Object.keys(filterValues)) {filterValues[key]='';document.getElementById('filter-'+key).value='';}
  resetPage();refreshList();refreshHistory();
};
document.getElementById('page-first').onclick = () => {resetPage();refreshHistory();};
document.getElementById('page-next').onclick = () => {
  if (historyNext!==null) {cancelScope('history');historyOffset=historyNext;refreshHistory();}
};

const logNamePattern = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}\\.log$/;
function matchingRun(name) { return !runFilter || name.startsWith('run-' + runFilter + '-'); }
function selectLog(name) {
  if (!logNamePattern.test(name)) return;
  if (name !== current) resetLog();
  current = name;
  userPickedManually = true;
  const params = new URLSearchParams();
  params.set('log', name);
  if (runFilter) params.set('run', runFilter);
  history.replaceState(null, '', '?' + params);
  switchView('logs');
  refreshContent();
  refreshList();
}
function openRun(id) {
  if (!/^[a-f0-9]{32}$/.test(id)) return;
  cancelScope('list');
  runFilter = id;
  renderRunFilter();
  current = null;
  resetLog();
  userPickedManually = false;
  history.replaceState(null, '', '?run=' + id);
  document.getElementById('content').textContent = '';
  switchView('logs');
  refreshList();
}
function renderRunFilter() {
  const hint = document.getElementById('run-filter');
  hint.textContent = '';
  if (!runFilter) return;
  hint.textContent = 'Run sélectionné : ' + runFilter + ' ';
  const reset = document.createElement('button');
  reset.textContent = 'Tous les runs';
  reset.onclick = () => {
    cancelScope('list');
    runFilter = null;
    renderRunFilter();
    history.replaceState(null, '', current ? '?log=' + encodeURIComponent(current) : location.pathname);
    refreshList();
  };
  hint.appendChild(reset);
}
renderRunFilter();
async function refreshList(force = true) {
  const requestedFilters=filtersQuery().toString();
  const requestedRun=runFilter;
  const ticket=beginRefresh('list', requestedFilters + ':' + requestedRun, force);
  if (!ticket) return;
  try {
    const catalog = await apiRequest('/api/log-catalog?' + requestedFilters, 'list', true, ticket);
    if (!isCurrent(ticket)) return;
    if(requestedFilters!==filtersQuery().toString() || requestedRun!==runFilter) return;
    if (!Array.isArray(catalog) || catalog.some(e => !e || typeof e.name !== 'string')) throw new Error('Liste de logs invalide.');
    catalogByName = new Map(catalog.filter(e=>e&&typeof e.name==='string').map(e=>[e.name,e]));
    renderLogMeta();
    const logs = catalog.map(e=>e.name);
    const el = document.getElementById('list');
    el.innerHTML = '';
    logs.filter(n => logNamePattern.test(n) && matchingRun(n)).forEach(name => {
      const entry = catalogByName.get(name) || {};
      const btn = document.createElement('button');
      btn.innerHTML = '<span class="log-name">' + escapeHtml(name) + '</span>'
        + '<span class="log-when">' + escapeHtml(fmtDate(entry.modified)) + ' · ' + escapeHtml(fmtSize(entry.size)) + '</span>';
      btn.className = name === current ? 'active' : '';
      btn.onclick = () => selectLog(name);
      el.appendChild(btn);
    });
    succeeded(ticket);clearFailure('list');
    const available = logs.filter(matchingRun);
    if (current && !logs.includes(current)) {
      if(Object.values(filterValues).some(Boolean)) {
        current=null;userPickedManually=false;resetLog();
        document.getElementById('current').textContent='Aucun log sélectionné pour ces filtres.';
        document.getElementById('download').hidden=true;
        clearFailure('content');
        return;
      }
      resetLog();
      document.getElementById('download').hidden=true;
      document.getElementById('current').textContent = current;
      showFailure('content', 'Fichier absent ou supprimé ; aucun contenu disponible.', refreshContent);
    } else if (current) {
      if (activeView === 'logs') refreshContent(force);
    } else if (!userPickedManually && available.length) {
      resetLog();
      current = available[0];
      if (activeView === 'logs') refreshContent(force);
    } else {
      document.getElementById('current').textContent = runFilter
        ? 'Aucun log disponible pour ce run (non produit ou purgé).' : 'Aucun log disponible.';
    }
  } catch (error) {
    failed(ticket, error, refreshList);
  } finally {endRefresh(ticket);}
}
async function refreshContent(force = true) {
  if (!current || paused) return;
  const selected = current;
  const ticket=beginRefresh('content', selected, force);
  if (!ticket) return;
  document.getElementById('current').textContent = selected;
  renderLogMeta();
  const download = document.getElementById('download');
  download.href = 'api/download/' + encodeURIComponent(selected);
  download.hidden = false;
  try {
    const params = new URLSearchParams();
    if (logCursor) {
      params.set('offset',logCursor.next_offset);params.set('generation',logCursor.generation);params.set('anchor',logCursor.anchor);
    }
    const part = await apiRequest('/api/chunk/' + encodeURIComponent(selected) + '?' + params, 'content', true, ticket);
    if (!isCurrent(ticket) || selected !== current || paused) return;
    if (!part || typeof part.data!=='string' || typeof part.generation!=='string' ||
        !Number.isSafeInteger(part.next_offset) || part.next_offset<0 || typeof part.anchor!=='string') throw new Error('Réponse de log invalide.');
    if (part.reset) {logText = part.truncated ? '[fenêtre initiale : derniers 64 KiB]\\n' : '';logDecoder=new TextDecoder();}
    const bytes = Uint8Array.from(atob(part.data),c=>c.charCodeAt(0));
    logText += logDecoder.decode(bytes,{stream:true});
    logCursor = part;
    if (logText.length>DISPLAY_LIMIT) logText='[affichage tronqué : dernier million de caractères]\\n'+logText.slice(-DISPLAY_LIMIT);
    renderLogText();
    document.getElementById('live-status').textContent = part.more ? 'Rattrapage : nouvelles données disponibles' : 'À jour';
    succeeded(ticket);clearFailure('content');
  } catch (error) {
    if (!isCurrent(ticket) || selected !== current || paused) return;
    resetLog(false);
    document.getElementById('download').hidden=true;
    failed(ticket, error, refreshContent);
  } finally {
    endRefresh(ticket);
    if (selected !== current && current && !paused && activeView === 'logs') refreshContent(force);
  }
}
refreshList();
setInterval(() => {if (activeView === 'logs') refreshList(false);}, 3000);
setInterval(() => {if (!paused && activeView === 'logs') refreshContent(false);}, 1500);

// ============ Vue Historique (nouveau) ============
let statsDays = 7;
document.querySelectorAll('.stats-bar button').forEach(btn => {
  btn.onclick = () => {
    cancelScope('stats');
    statsDays = parseInt(btn.getAttribute('data-days'), 10);
    document.querySelectorAll('.stats-bar button').forEach(b => b.className = '');
    btn.className = 'active';
    refreshStats();
  };
});

function fmtBytes(bytes) {
  return bytes===null || bytes===undefined ? '—' : (Number(bytes)/1048576).toFixed(2)+' MiB';
}
function fmtDuration(sec) {
  if (sec === null || sec === undefined) return '—';
  if (sec < 60) return Math.round(sec) + 's';
  return Math.floor(sec / 60) + 'min ' + Math.round(sec % 60) + 's';
}
function fmtDate(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  // Lot 80 : une date illisible s'affiche « — » (comme fmtDateFull), jamais
  // « Invalid Date » — l'anglais brut n'a rien à faire dans l'interface.
  if (isNaN(d.getTime())) return '—';
  return d.toLocaleString('fr-FR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
}
function fmtDateFull(value) {
  if (value === null || value === undefined || value === '') return '—';
  const d = new Date(value);
  if (isNaN(d.getTime())) return '—';
  return d.toLocaleString('fr-FR', { day: '2-digit', month: '2-digit', year: 'numeric',
    hour: '2-digit', minute: '2-digit', second: '2-digit' });
}
function fmtSize(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return '?';
  if (n < 1024) return n + ' o';
  if (n < 1024 * 1024) return (n / 1024).toLocaleString('fr-FR', { maximumFractionDigits: 1 }) + ' ko';
  return (n / (1024 * 1024)).toLocaleString('fr-FR', { maximumFractionDigits: 1 }) + ' Mo';
}
function escapeHtml(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}
function safeMrUrl(value) {
  if (typeof value !== 'string') return null;
  try {
    const u = new URL(value);
    return (u.protocol === 'https:' || u.protocol === 'http:') ? u.href : null;
  } catch { return null; }
}
// ---- Lot 45 : défense en profondeur — aucun secret ne doit s'afficher ----
// Le pipeline masque déjà les VALEURS connues de son environnement à la source
// (output_redaction). Ici, on masque en plus les FORMES reconnaissables de
// jetons/en-têtes/variables sensibles, y compris dans des fichiers anciens ou
// des messages qui n'auraient pas traversé le filtre à la source. Le préfixe
// reste lisible pour le diagnostic, la valeur est remplacée par ***.
const SECRET_PATTERNS = [
  [/\\b(glpat-)[A-Za-z0-9_-]{8,}/g, '$1***'],
  [/\\b(gh[pousr]_)[A-Za-z0-9]{16,}/g, '$1***'],
  [/\\b(github_pat_)[A-Za-z0-9_]{16,}/g, '$1***'],
  [/\\b(sk-)[A-Za-z0-9_-]{16,}/g, '$1***'],
  [/\\b(AKIA)[0-9A-Z]{16}\\b/g, '$1***'],
  [/\\b(xox[baprs]-)[A-Za-z0-9-]{10,}/g, '$1***'],
  [/\\b(Bearer\\s+)[A-Za-z0-9._~+/=-]{16,}/gi, '$1***'],
  [/\\b(Authorization\\s*:\\s*)\\S+/gi, '$1***'],
  [/\\b([A-Z][A-Z0-9_]{2,}(?:TOKEN|PASSWORD|SECRET|API_KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL)S?\\s*[=:]\\s*)\\S+/g, '$1***'],
];
function maskSecrets(text) {
  let out = String(text == null ? '' : text);
  for (const [pattern, replacement] of SECRET_PATTERNS) out = out.replace(pattern, replacement);
  return out;
}
function outcomeBadge(record) {
  const outcome = record.outcome;
  if (outcome === 'completed') {
    const tasksKo = record.tasks_ko || 0;
    const repoResults = record.repo_results || [];
    const allOk = tasksKo === 0 && repoResults.every(r => r.status === 'mr_created' || r.status === 'no_changes');
    if (allOk) return '<span class="badge badge-success">succès</span>';
    const anyOk = (record.tasks_ok || 0) > 0 || repoResults.some(r => r.status === 'mr_created');
    return anyOk
      ? '<span class="badge badge-partial">partiel</span>'
      : '<span class="badge badge-error">échec</span>';
  }
  if (outcome === 'error') return '<span class="badge badge-error">erreur</span>';
  if (outcome === 'locked') return '<span class="badge badge-neutral">verrou pris</span>';
  if (outcome === 'no_tasks') return '<span class="badge badge-neutral">rien à faire</span>';
  if (outcome === 'interrupted') return '<span class="badge badge-partial">interrompu</span>';
  if (outcome === 'missing_repos') return '<span class="badge badge-error">repos manquants</span>';
  if (outcome === 'invalid_repos') return '<span class="badge badge-error">repos refusés</span>';
  if (outcome === 'no_repos_to_test') return '<span class="badge badge-error">aucun repo à tester</span>';
  if (outcome === 'no_valid_branches') return '<span class="badge badge-error">branches KO</span>';
  if (outcome === 'target_not_found') return '<span class="badge badge-error">cible introuvable</span>';
  return '<span class="badge badge-neutral">' + escapeHtml(outcome || '?') + '</span>';
}
function attemptBadge(record) {
  const n = Number(record.attempt_no || 0);
  return n > 1 ? ' <span class="badge badge-neutral">tentative n°' + n + '</span>' : '';
}

async function refreshStats(force = true) {
  const requestedDays = statsDays;
  const requestedFilters = filtersQuery().toString();
  const ticket=beginRefresh('stats', requestedDays + ':' + requestedFilters, force);
  if (!ticket) return;
  try {
    const stats = await apiRequest('/api/stats?days=' + requestedDays + '&' + requestedFilters, 'stats', true, ticket);
    if (!isCurrent(ticket)) return;
    if (!stats || typeof stats !== 'object' || Array.isArray(stats)) throw new Error('Statistiques invalides.');
    if (requestedDays !== statsDays || requestedFilters !== filtersQuery().toString()) return;
    const successTxt = stats.success_rate === null ? '—' : Math.round(stats.success_rate) + '%';
    const cards = [
      ['Runs (' + requestedDays + 'j)', stats.total_runs],
      ['Runs traités', stats.completed_runs],
      ['Succès', successTxt],
      ['Durée moyenne', fmtDuration(stats.avg_duration_sec)],
      ['Tâches réussies', stats.total_tasks_ok],
      ['Tâches échouées', stats.total_tasks_ko],
      ['MR créées', stats.total_mr_created],
      ['Pic mémoire max', fmtBytes(stats.max_memory_peak_bytes)],
      ['Pic mémoire moyen', fmtBytes(stats.avg_memory_peak_bytes)],
      ['Tests OOM', stats.total_tests_oom],
      ['Runs AgentShield', stats.shield_runs],
      ['Shield critiques', stats.total_shield_critical],
      ['Shield élevés', stats.total_shield_high],
      ['Shield bloqués', stats.total_shield_blocked],
      ['Appels IA', stats.total_ai_calls === undefined ? '—' : stats.total_ai_calls],
      ['Timeouts IA', stats.total_ai_timeouts === undefined ? '—' : stats.total_ai_timeouts],
      ['Coût IA', costStatsText(stats)],
      ['Contrôles sécurité', secStatsText(stats)],
    ];
    document.getElementById('stats-cards').innerHTML = cards.map(([label, value]) =>
      '<div class="card"><div class="label">' + escapeHtml(label) + '</div><div class="value">' + escapeHtml(value) + '</div></div>'
    ).join('');
    succeeded(ticket);clearFailure('stats');
  } catch (error) {
    if (requestedDays === statsDays && requestedFilters === filtersQuery().toString()) failed(ticket, error, refreshStats);
  } finally {endRefresh(ticket);}
}

function recordLogsHtml(record) {
  const entries = Array.isArray(record.logs) ? record.logs : [];
  const links = entries.filter(e => e && typeof e.name === 'string' && logNamePattern.test(e.name)).map(e => {
    const url = '?log=' + encodeURIComponent(e.name);
    return '<a class="run-link" href="' + escapeHtml(url) + '">' +
      escapeHtml((e.repo || e.phase || 'Log') + ' : ' + e.name) + '</a>';
  });
  if (links.length) return links.join('');
  return '<span class="empty">Aucun log associé (ancien run ou aucune sortie).</span>';
}

// ============ Lot 45 : observabilité d'un run (détail, événements, durées) ============
const STAGE_LABELS = {
  started:'Lancement', tasks_selected:'Tâches sélectionnées', branches_ready:'Branches prêtes',
  agent_started:'IA démarrée', agent_finished:'IA terminée', status_to_test_confirmed:'Statut to_test confirmé',
  tests_attempted:'Tests lancés', tests_validated:'Tests validés', tests_finished:'Tests terminés',
  push_attempted:'Push tenté', pushed:'Poussé', mr_created:'MR créée', interrupted:'Interruption',
};
const ACTION_LABELS = {dev:'Génération', fix:'Correction', security:'Revue sécurité', review:'Revue de code', commit_msg:'Message de commit'};
const STATUS_LABELS = {
  branch_failed:'branche impossible', tests_failed:'tests en échec', tests_env_failed:'environnement de tests en échec',
  tests_oom:'tests tués faute de mémoire', task_e2e_failed:'tests E2E en échec', task_e2e_unavailable:'tests E2E impossibles',
  git_error:'erreur git', push_failed:'push en échec', mr_failed:'création de MR en échec', no_changes:'aucun changement',
  mr_created:'MR créée', secret_detected:'secret détecté', publication_blocked:'publication bloquée', review_blocked:'revue bloquée',
  review_dirty:'revue : arbre sali', publication_invalidated:'publication invalidée', run_budget_exhausted:'budget du run épuisé',
};
const EVENT_KINDS = {
  run_started:{label:'début', cls:'ev-start'},
  stage:{label:'étape', cls:'ev-stage'},
  timeout:{label:'timeout', cls:'ev-timeout'},
  resumed:{label:'reprise', cls:'ev-neutral'},
  test_failed:{label:'échec de test', cls:'ev-tech'},
  security_blocked:{label:'blocage sécurité', cls:'ev-security'},
  push:{label:'push', cls:'ev-tech'},
  mr_created:{label:'MR créée', cls:'ev-success'},
  interrupted:{label:'interruption', cls:'ev-tech'},
  run_finished:{label:'fin', cls:'ev-neutral'},
};
function classifyStatus(status) {
  // Distinction demandée par le lot 45 : blocage de SÉCURITÉ (jamais relancé,
  // jamais contourné) vs ERREUR TECHNIQUE. Un statut inconnu reste « autre » :
  // on ne classifie pas sans certitude.
  if (SECURITY_STATUSES.has(status)) return 'securite';
  if (TEST_FAMILY_STATUSES.has(status)
      || ['branch_failed','git_error','push_failed','mr_failed','run_budget_exhausted','review_dirty','task_e2e_unavailable'].includes(status))
    return 'technique';
  if (status === 'mr_created' || status === 'no_changes') return 'succes';
  return 'autre';
}
const MAX_EVENTS = ${operationalLimit("log_viewer.max_events", 240)};
// Familles de statuts (copie client, même vocabulaire que le serveur) :
// « échec de test » vs « blocage de sécurité ».
const TEST_FAMILY_STATUSES = new Set(['tests_failed','tests_env_failed','tests_oom','task_e2e_failed']);
const SECURITY_STATUSES = new Set(['secret_detected','publication_blocked','review_blocked','publication_invalidated']);
function lastStageAt(r, repo) {
  // Horodatage RÉEL de la dernière phase du repo (tests_finished, pushed…) ;
  // null = inconnu : l'événement s'affiche sans heure plutôt qu'avec une heure inventée.
  let at = null;
  for (const p of (Array.isArray(r.phases)?r.phases:[]))
    if (p && typeof p.phase==='string' && p.phase!=='interrupted' && p.repo===repo && typeof p.at==='string') at = p.at;
  return at;
}
function eventsFromRecord(r) {
  // Normalisation des événements d'un run (schéma documenté dans le README) :
  // {type, at, issue, repo, status, detail} — corrélés par run_id/attempt_id au
  // niveau de la ligne. Fonctionne sur les enregistrements anciens (dérivation
  // honnête à partir des statuts) comme sur les récents (phases horodatées).
  const events = [];
  const push = (type, at, fields) => { if (events.length < MAX_EVENTS) events.push({type, at, ...fields}); };
  if (r.started_at) push('run_started', r.started_at, {});
  const attemptNo = Number(r.attempt_no || 0);
  if (attemptNo > 1)
    push('resumed', r.started_at || null, {detail:'tentative n°' + attemptNo + ' (reprise après interruption)'});
  for (const p of (Array.isArray(r.phases)?r.phases:[])) {
    if (!p || typeof p.phase !== 'string' || !p.phase) continue;
    if (p.phase === 'interrupted') { push('interrupted', p.at || null, {detail:typeof p.detail==='string'?p.detail:''}); continue; }
    if (p.phase === 'mr_created') continue;   // événement typé issu de repo_results (avec horodatage de phase)
    push('stage', p.at || null, {status:p.phase, issue:p.issue, repo:p.repo,
      detail:typeof p.detail==='string' ? p.detail : ''});
  }
  const ai = (r.ai && typeof r.ai === 'object' && !Array.isArray(r.ai)) ? r.ai : null;
  if (ai && Number(ai.timeouts || 0) > 0 && ai.by_action && typeof ai.by_action === 'object') {
    for (const [action, entry] of Object.entries(ai.by_action)) {
      const n = Number((entry && entry.timeouts) || 0);
      if (n > 0) push('timeout', r.finished_at || null, {detail:n + ' timeout(s) IA cumulés sur « ' + action + ' »'});
    }
  }
  for (const rr of (Array.isArray(r.repo_results)?r.repo_results:[])) {
    const s = rr && typeof rr.status === 'string' ? rr.status : '';
    if (!s) continue;
    if (TEST_FAMILY_STATUSES.has(s))
      push('test_failed', lastStageAt(r, rr.repo_name), {repo:rr.repo_name, status:s,
        detail:Number(rr.fix_attempts||0) > 0 ? Number(rr.fix_attempts) + ' tentative(s) de correction' : ''});
    else if (SECURITY_STATUSES.has(s))
      push('security_blocked', lastStageAt(r, rr.repo_name), {repo:rr.repo_name, status:s});
    else if (s === 'push_failed')
      push('push', lastStageAt(r, rr.repo_name), {repo:rr.repo_name, status:s, detail:'push en échec'});
    else if (s === 'mr_created')
      push('mr_created', lastStageAt(r, rr.repo_name), {repo:rr.repo_name, status:s});
  }
  const interrupted = (r.interrupted && typeof r.interrupted === 'object' && !Array.isArray(r.interrupted)) ? r.interrupted : null;
  if (interrupted) {
    const pending = (interrupted.pending && typeof interrupted.pending === 'object') ? interrupted.pending : {};
    const parts = ['dernière étape confirmée : ' + (interrupted.last_confirmed_phase || '(aucune)')];
    if (Array.isArray(pending.push_attempted) && pending.push_attempted.length)
      parts.push('push en suspens : ' + pending.push_attempted.join(', '));
    if (Array.isArray(pending.agent_started) && pending.agent_started.length)
      parts.push('IA en cours : issue(s) ' + pending.agent_started.join(', '));
    push('interrupted', r.finished_at || null, {detail:parts.join(' — ')});
  }
  if (r.finished_at)
    push('run_finished', r.finished_at, {status:r.outcome,
      detail:typeof r.stopped_reason==='string' && r.stopped_reason ? 'arrêt anticipé : ' + r.stopped_reason : ''});
  // Ordre chronologique stable (lot 82, audit VIE-07) : la clé de tri est
  // TOUJOURS un nombre fini ou Infinity — un horodatage illisible (Date.parse
  // → NaN) est traité comme absent (fin de liste, ordre d'émission conservé
  // par sort stable). Le comparateur ne peut plus produire NaN (Infinity -
  // Infinity remplacé par 0 explicite) : l'ordre est garanti dans tous les cas.
  const heureEvenement = e => {
    if (!e || !e.at) return Infinity;
    const t = Date.parse(e.at);
    return Number.isFinite(t) ? t : Infinity;
  };
  return events.sort((a, b) => { const ka = heureEvenement(a), kb = heureEvenement(b); return ka === kb ? 0 : ka - kb; });
}
function stageDurations(r) {
  // Durées par étape à partir des horodatages RÉELS : chaque phase s'exécute
  // jusqu'à la phase suivante, la dernière jusqu'à finished_at si connu.
  // Pas de données → pas de durée : rien n'est jamais inventé.
  const totals = new Map();
  const phases = (Array.isArray(r.phases)?r.phases:[]).filter(p => p && typeof p.at === 'string' && typeof p.phase === 'string');
  const times = phases.map(p => { const t = Date.parse(p.at); return Number.isFinite(t) ? t : null; });
  const finished = r.finished_at ? Date.parse(r.finished_at) : NaN;
  for (let i = 0; i < phases.length; i++) {
    if (times[i] === null) continue;
    let end = null;
    for (let j = i + 1; j < phases.length; j++) if (times[j] !== null) { end = times[j]; break; }
    if (end === null && Number.isFinite(finished) && finished > times[i]) end = finished;
    if (end === null) continue;
    const sec = (end - times[i]) / 1000;
    if (sec < 0) continue;
    totals.set(phases[i].phase, (totals.get(phases[i].phase) || 0) + sec);
  }
  return {items:[...totals.entries()].map(([stage, sec]) => ({stage, sec})), hasPhases:phases.length > 0};
}
function costText(r) {
  // Coût : affiché SEULEMENT s'il est réellement dans les données, avec le
  // drapeau d'estimation quand les données le disent. Sinon : dire qu'il n'est
  // pas mesuré — jamais de nombre estimé présenté comme exact.
  if (typeof r.cost === 'number' && Number.isFinite(r.cost)) {
    return 'Coût : ' + String(r.cost)
      + (typeof r.cost_unit === 'string' && r.cost_unit ? ' ' + r.cost_unit : '')
      + (r.cost_estimated === true ? ' (estimation)' : '');
  }
  return 'Coût : non mesuré — le fournisseur n’expose aucun coût pour ces appels (aucune estimation n’est inventée).';
}
function costStatsText(stats) {
  if (!stats || !Number(stats.cost_records)) return 'non mesuré';
  const flags = [];
  if (stats.total_cost_estimated === true) flags.push('estimation');
  if (Number(stats.cost_records) < Number(stats.total_runs || 0)) flags.push('partiel');
  return String(Math.round(Number(stats.total_cost || 0) * 100) / 100) + (flags.length ? ' (' + flags.join(', ') + ')' : '');
}
// Lot 48 : durée des contrôles de sécurité (champ sec) — '—' tant qu'aucun
// contrôle n'a été mesuré : une durée jamais inventée.
function secStatsText(stats) {
  if (!stats || !Number(stats.sec_runs)) return '—';
  const scans = Number(stats.total_sec_scans || 0);
  const txt = scans + ' scan' + (scans === 1 ? '' : 's') + ' · ' + fmtDuration(Math.round(Number(stats.total_sec_ms || 0)) / 1000);
  if (Number(stats.sec_runs) < Number(stats.total_runs || 0)) return txt + ' (partiel)';
  return txt;
}
let historyRecords = [];
const detailOpen = new Set();
// Tentatives d'une issue : chargées à la demande, TOUTES les pages (borne
// explicite), jamais gravées vides suite à une annulation ou une erreur.
// Mémoire bornée deux fois : LRU d'issues (MAX_ATTEMPTS_CACHED) et vidange
// complète quand l'historique change (un nouveau run peut apporter des
// tentatives nouvelles ; un résumé figé serait incomplet en silence).
const attemptsCache = new Map();
const attemptsLoading = new Set();
const attemptsFailed = new Map();   // issue -> {message, at} du dernier échec
const ATTEMPTS_PAGE = 50;
const ATTEMPTS_MAX_RECORDS = ${operationalLimit("log_viewer.attempts_max_records", 2000)};  // 40 pages : la borne est annoncée à l'écran
const MAX_ATTEMPTS_CACHED = ${operationalLimit("log_viewer.max_attempts_cached", 50)};     // LRU : 50 issues max en mémoire
const ATTEMPTS_RETRY_MS = 10000;    // nouvel essai au plus tôt après un échec
function rememberAttempts(issue, records) {
  attemptsCache.delete(issue);      // réinsertion en fin : l'ordre Map = ancienneté
  attemptsCache.set(issue, records);
  while (attemptsCache.size > MAX_ATTEMPTS_CACHED)
    attemptsCache.delete(attemptsCache.keys().next().value);
}
function attemptsSectionHtml(r, key) {
  const issue = r.target_issue != null ? r.target_issue
    : (Array.isArray(r.issues) && r.issues.length ? r.issues[0] : null);
  if (issue == null)
    return '<div class="detail-section"><h3>Tentatives</h3><div class="cost-note">Tâche non identifiée (run sans issue ciblée) : impossible de relier les tentatives.</div></div>';
  if (attemptsCache.has(issue))
    return '<div class="detail-section"><h3>Tentatives pour l’issue #' + escapeHtml(String(issue)) + '</h3>' + attemptsHtml(attemptsCache.get(issue)) + '</div>';
  const failure = attemptsFailed.get(Number(issue));
  if (failure && Date.now() - failure.at < ATTEMPTS_RETRY_MS)
    return '<div class="detail-section"><h3>Tentatives pour l’issue #' + escapeHtml(String(issue)) + '</h3><div class="cost-note">Tentatives momentanément indisponibles (' + escapeHtml(failure.message) + ') ; un nouvel essai accompagne le prochain rafraîchissement.</div></div>';
  loadAttempts(Number(issue), key);
  return '<div class="detail-section"><h3>Tentatives pour l’issue #' + escapeHtml(String(issue)) + '</h3><div class="cost-note">Chargement des tentatives…</div></div>';
}
async function loadAttempts(issue, key) {
  if (attemptsCache.has(issue) || attemptsLoading.has(issue)) return;
  const ticket = beginRefresh('attempts', 'issue' + issue, true);
  if (!ticket) return;
  attemptsLoading.add(issue);
  attemptsFailed.delete(issue);
  try {
    // Lot 80 : TOUTES les pages se suivent (offset + snapshot, comme la vue
    // Historique) — la première page de 50 ne disait rien du reste, sans le dire.
    const records = [];
    let offset = 0, snapshot = '';
    while (records.length < ATTEMPTS_MAX_RECORDS) {
      const page = await apiRequest('/api/history-page?issue=' + encodeURIComponent(String(issue))
        + '&limit=' + ATTEMPTS_PAGE + '&offset=' + offset
        + (snapshot ? '&snapshot=' + encodeURIComponent(snapshot) : ''), 'attempts', true, ticket);
      if (!page || !Array.isArray(page.records)) break;
      records.push(...page.records);
      if (typeof page.next_offset !== 'number' || page.next_offset === null) break;
      offset = page.next_offset;
      if (typeof page.snapshot === 'string' && page.snapshot) snapshot = page.snapshot;
    }
    rememberAttempts(issue, records);
  } catch (error) {
    // Lot 80 : une ANNULATION ou un échec ne grave plus une liste vide dans le
    // cache — c'était la liste « vide pour de bon » : ouvrir une deuxième issue
    // annulait la première, l'annulation était mémorisée comme un résultat vide
    // et le panneau ne se rechargeait plus jamais. Ici, rien n'est retenu : le
    // prochain rendu relance le chargement.
    attemptsCache.delete(issue);
    if (!(error instanceof RequestCancelled))
      attemptsFailed.set(issue, { message: error && error.message ? error.message : 'échec du chargement', at: Date.now() });
  } finally { attemptsLoading.delete(issue); endRefresh(ticket); }
  // Re-rendu SEULEMENT sur un cache rempli : en cas d'erreur persistante, un
  // re-rendu immédiat relancerait le chargement en boucle serrée. Le prochain
  // rendu naturel (rafraîchissement, ouverture) retente, une fois par fenêtre.
  if (attemptsCache.has(issue) && detailOpen.has(key)) renderHistoryRows();
}
function eventsHtml(r) {
  const events = eventsFromRecord(r);
  if (!events.length) return '<div class="cost-note">Aucun événement dérivable pour ce run.</div>';
  return '<ul class="events">' + events.map(ev => {
    const kind = EVENT_KINDS[ev.type] || {label:ev.type, cls:'ev-neutral'};
    return '<li><span class="ev-time">' + escapeHtml(ev.at ? fmtDate(ev.at) : '—') + '</span>'
      + '<span class="ev-badge ' + kind.cls + '">' + escapeHtml(kind.label) + '</span>'
      + (ev.repo ? '<strong>' + escapeHtml(ev.repo) + '</strong> ' : '')
      + (ev.issue != null ? '(issue #' + escapeHtml(String(ev.issue)) + ') ' : '')
      + (ev.status ? '<span class="badge badge-neutral">' + escapeHtml(STAGE_LABELS[ev.status] || STATUS_LABELS[ev.status] || ev.status) + '</span> ' : '')
      + (ev.detail ? '<span class="kv">' + escapeHtml(maskSecrets(ev.detail)) + '</span>' : '')
      + '</li>';
  }).join('') + '</ul>';
}
function durationsHtml(r) {
  const {items, hasPhases} = stageDurations(r);
  const ai = (r.ai && typeof r.ai === 'object' && !Array.isArray(r.ai)) ? r.ai : null;
  const actions = (ai && ai.by_action && typeof ai.by_action === 'object') ? Object.entries(ai.by_action) : [];
  const maxSec = items.length ? Math.max(0, ...items.map(i => i.sec)) : 0;
  const rows = items.map(i =>
    '<li>' + escapeHtml(STAGE_LABELS[i.stage] || i.stage) + ' : ' + fmtDuration(i.sec)
    + (maxSec > 0 ? '<span class="stage-bar" style="width:' + Math.max(2, Math.round(i.sec / maxSec * 120)) + 'px"></span>' : '')
    + '</li>').join('');
  const aiRows = actions.map(([action, entry]) =>
    '<li>IA ' + escapeHtml(ACTION_LABELS[action] || action) + ' : ' + fmtDuration(Number(entry.total_sec || 0))
    + ' (' + escapeHtml(String(entry.calls || 0)) + ' appel(s)'
    + (Number(entry.failed || 0) ? ', ' + escapeHtml(String(entry.failed)) + ' en échec' : '')
    + (Number(entry.timeouts || 0) ? ', ' + escapeHtml(String(entry.timeouts)) + ' timeout(s)' : '') + ')</li>').join('');
  let html = '<div class="detail-section"><h3>Durées par étape (horodatages réels)</h3><ul class="durations">'
    + (rows + aiRows || '<li>—</li>')
    + '<li><strong>Run complet : ' + fmtDuration(r.duration_sec) + '</strong></li></ul>';
  if (!hasPhases)
    html += '<div class="cost-note">Changements d’étape non enregistrés pour ce run (historique antérieur au lot 45) : seules les durées mesurées des appels IA et la durée totale sont disponibles.</div>';
  return html + '</div>';
}
function causesSectionHtml(r) {
  const groups = {securite:[], technique:[], succes:[], autre:[]};
  for (const rr of (Array.isArray(r.repo_results)?r.repo_results:[])) {
    const s = rr && typeof rr.status === 'string' ? rr.status : '';
    if (!s) continue;
    groups[classifyStatus(s)].push(rr);
  }
  const line = rr => {
    const s = rr.status;
    const extra = [];
    if (Number(rr.fix_attempts || 0) > 0) extra.push(Number(rr.fix_attempts) + ' correction(s)');
    if (Array.isArray(rr.modified_tests) && rr.modified_tests.length) extra.push(rr.modified_tests.length + ' test(s) modifié(s)');
    return '<li><span class="cause-' + classifyStatus(s) + '">' + escapeHtml(STATUS_LABELS[s] || s) + '</span> — '
      + escapeHtml(rr.repo_name || '?') + (extra.length ? ' (' + escapeHtml(extra.join(', ')) + ')' : '') + '</li>';
  };
  const parts = [];
  if (groups.securite.length)
    parts.push('<div class="detail-section"><h3>Blocages de sécurité</h3><ul class="events">' + groups.securite.map(line).join('') + '</ul></div>');
  if (groups.technique.length)
    parts.push('<div class="detail-section"><h3>Erreurs techniques</h3><ul class="events">' + groups.technique.map(line).join('') + '</ul></div>');
  if (groups.autre.length)
    parts.push('<div class="detail-section"><h3>Autres statuts</h3><ul class="events">' + groups.autre.map(line).join('') + '</ul></div>');
  const notes = [];
  if (typeof r.error === 'string' && r.error) notes.push(escapeHtml(maskSecrets(r.error)));
  if (typeof r.stopped_reason === 'string' && r.stopped_reason) notes.push('Arrêt anticipé : ' + escapeHtml(maskSecrets(r.stopped_reason)));
  const interrupted = (r.interrupted && typeof r.interrupted === 'object' && !Array.isArray(r.interrupted)) ? r.interrupted : null;
  if (interrupted && typeof interrupted.reason === 'string' && interrupted.reason) notes.push(escapeHtml(maskSecrets(interrupted.reason)));
  if (notes.length)
    parts.push('<div class="detail-section"><h3>Détails de l’échec</h3><div class="kv">' + notes.join('<br>') + '</div></div>');
  return parts.length ? parts.join('') : '<div class="detail-section"><h3>Causes</h3><div class="cost-note">Aucune cause d’échec enregistrée pour ce run.</div></div>';
}
function attemptsHtml(list) {
  if (!list.length) return '<div class="cost-note">Aucune tentative connue pour cette issue.</div>';
  const borne = list.length >= ATTEMPTS_MAX_RECORDS
    ? '<div class="cost-note">Affichage limité aux ' + ATTEMPTS_MAX_RECORDS + ' dernières tentatives (borne de mémoire du navigateur).</div>' : '';
  return borne + '<ul class="attempts">' + list.map(a => '<li>'
    + (Number(a.attempt_no || 0) > 0 ? 'tentative n°' + escapeHtml(String(a.attempt_no)) + ' — ' : '')
    + escapeHtml(a.started_at ? fmtDate(a.started_at) : 'date inconnue') + ' — '
    + outcomeBadge(a) + ' '
    + (typeof a.error === 'string' && a.error ? '<span class="kv">' + escapeHtml(maskSecrets(a.error).slice(0, 160)) + '</span> ' : '')
    + (a.run_id ? '<code>' + escapeHtml(String(a.run_id).slice(0, 8)) + '</code>' : '')
    + '</li>').join('') + '</ul>';
}
function detailHtml(r, key) {
  const attemptId = (typeof r.attempt_id === 'string' && r.attempt_id) ? r.attempt_id : null;
  const issues = Array.isArray(r.issues) ? r.issues.filter(Number.isInteger) : [];
  const taskTxt = issues.length ? issues.join(', ') : (r.target_issue != null ? String(r.target_issue) : 'non identifiée');
  return '<div class="detail-section"><h3>Corrélation</h3><div class="kv">run <code>' + escapeHtml(r.run_id || '?') + '</code>'
    + ' · tentative <code>' + escapeHtml(attemptId || 'non enregistrée') + '</code>'
    + (Number(r.attempt_no || 0) > 0 ? ' · n° ' + escapeHtml(String(r.attempt_no)) : '')
    + ' · tâche(s) <code>' + escapeHtml(taskTxt) + '</code></div></div>'
    + '<div class="detail-section"><h3>Chronologie des événements</h3>' + eventsHtml(r) + '</div>'
    + durationsHtml(r)
    + aiConsumptionHtml(r)
    + causesSectionHtml(r)
    + attemptsSectionHtml(r, key);
}
function aiConsumptionHtml(r) {
  const ai = (r.ai && typeof r.ai === 'object' && !Array.isArray(r.ai)) ? r.ai : null;
  if (!ai)
    return '<div class="detail-section"><h3>Consommation IA</h3><div class="cost-note">Registre IA non enregistré pour ce run. ' + escapeHtml(costText(r)) + '</div></div>';
  const actions = (ai.by_action && typeof ai.by_action === 'object') ? Object.entries(ai.by_action) : [];
  const rows = actions.map(([action, entry]) => '<li>' + escapeHtml(ACTION_LABELS[action] || action) + ' : '
    + escapeHtml(String(entry.calls || 0)) + ' appel(s), ' + fmtDuration(Number(entry.total_sec || 0))
    + (Number(entry.failed || 0) ? ', ' + escapeHtml(String(entry.failed)) + ' échec(s)' : '')
    + (Number(entry.timeouts || 0) ? ', ' + escapeHtml(String(entry.timeouts)) + ' timeout(s)' : '')
    + (Array.isArray(entry.models) && entry.models.length ? ', modèles : ' + escapeHtml(entry.models.join(', ')) : '') + '</li>').join('');
  return '<div class="detail-section"><h3>Consommation IA</h3><ul class="durations">' + (rows || '<li>—</li>')
    + '<li>Total : ' + escapeHtml(String(ai.calls || 0)) + ' appel(s), ' + fmtDuration(Number(ai.total_sec || 0))
    + (Number(ai.retries || 0) ? ', ' + escapeHtml(String(ai.retries)) + ' relance(s) technique(s)' : '')
    + (Number(ai.timeouts || 0) ? ', ' + escapeHtml(String(ai.timeouts)) + ' timeout(s)' : '') + '</li></ul>'
    + (ai.truncated ? '<div class="cost-note">Registre tronqué (borne de taille) : les totaux restent complets.</div>' : '')
    + '<div class="cost-note">' + escapeHtml(costText(r)) + '</div></div>';
}
function rowHtml(r, i) {
  const tasksTxt = (r.tasks_ok || 0) + ' ok / ' + (r.tasks_ko || 0) + ' échec';
  const repoResults = r.repo_results || [];
  const repoTxt = repoResults.length === 0 ? '—' : repoResults.map(rr => {
    const label = escapeHtml(rr.repo_name) + ' (' + escapeHtml(rr.status) + ')';
    const mrUrl = safeMrUrl(rr.mr_url);
    return mrUrl
      ? '<a class="mr-link" href="' + escapeHtml(mrUrl) + '" target="_blank" rel="noopener noreferrer">' + label + '</a>'
      : label;
  }).join('<br>');
  return '<tr data-idx="' + i + '">'
    + '<td>' + fmtDate(r.started_at) + '<br>' + escapeHtml(r.run_id || '') + '</td>'
    + '<td>' + outcomeBadge(r) + attemptBadge(r) + '</td>'
    + '<td>' + escapeHtml(r.branch_name || '—') + (r.dry_run ? ' <span class="badge badge-neutral">dry-run</span>' : '') + '</td>'
    + '<td>' + escapeHtml(tasksTxt) + '</td>'
    + '<td>' + fmtDuration(r.duration_sec) + '</td>'
    + '<td>' + repoTxt + '</td>'
    + '<td>' + recordLogsHtml(r) + '</td>'
    + '<td><button class="detail-toggle" data-idx="' + i + '">Détail</button></td>'
    + '</tr>';
}
function renderHistoryRows() {
  const tbody = document.getElementById('history-rows');
  const records = historyRecords;
  if (records.length === 0) {
    tbody.innerHTML = '<tr><td colspan="8"><div class="empty">Aucun run enregistré pour le moment.</div></td></tr>';
    return;
  }
  tbody.innerHTML = records.map((r, i) => rowHtml(r, i)
    + (detailOpen.has(r.run_id || String(i)) ? '<tr class="detail-row" data-detail-of="' + escapeHtml(r.run_id || String(i)) + '"><td colspan="8">'
      + detailHtml(r, r.run_id || String(i)) + '</td></tr>' : '')).join('');
}
function toggleRunDetail(i) {
  const r = historyRecords[i];
  if (!r) return;
  const key = r.run_id || String(i);
  if (detailOpen.has(key)) detailOpen.delete(key);
  else detailOpen.add(key);
  renderHistoryRows();
}
async function refreshHistory(force = true) {
  refreshStats(force);
  const requestedOffset=historyOffset;
  const requestedFilters=filtersQuery().toString();
  const ticket=beginRefresh('history', requestedOffset + ':' + historySnapshot + ':' + requestedFilters, force);
  if (!ticket) return;
  try {
    const params=filtersQuery();params.set('limit','50');params.set('offset',historyOffset);
    if(historyOffset>0 && historySnapshot) params.set('snapshot',historySnapshot);
    const page=await apiRequest('/api/history-page?'+params,'history', true, ticket);
    if (!isCurrent(ticket)) return;
    if(requestedOffset!==historyOffset || requestedFilters!==filtersQuery().toString()) return;
    const records=page.records;
    if(!Array.isArray(records)) throw new Error('Historique invalide.');
    // Lot 80 : un historique qui change invalide les résumés de tentatives —
    // un nouveau run peut avoir ajouté des tentatives ; les réafficher figées
    // serait incomplet en silence. Les panneaux ouverts rechargeront à la
    // demande (la mémoire n'est jamais accumulée sans limite).
    if(page.snapshot!==historySnapshot){attemptsCache.clear();attemptsFailed.clear();}
    historySnapshot=page.snapshot;historyNext=page.next_offset;
    document.getElementById('page-status').textContent = records.length ?
      'Runs '+(historyOffset+1)+' à '+(historyOffset+records.length) : 'Aucun run correspondant';
    document.getElementById('page-next').disabled = historyNext===null;
    historyRecords = records;
    renderHistoryRows();
    succeeded(ticket);clearFailure('history');
  } catch (error) {
    failed(ticket, error, refreshHistory);
  } finally {endRefresh(ticket);}
}
// Délégation de clic : un seul écouteur pour tous les boutons « Détail ».
document.getElementById('history-rows').onclick = (e) => {
  const target = e && e.target;
  if (!target || !target.dataset || target.className !== 'detail-toggle') return;
  const idx = Number(target.dataset.idx);
  if (Number.isInteger(idx)) toggleRunDetail(idx);
};
setInterval(() => {if (activeView === 'history') refreshHistory(false);}, 10000);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    for (const scope of ['list','content','stats','history','attempts']) cancelScope(scope);
    document.getElementById('live-status').textContent = 'Onglet masqué : rafraîchissement suspendu';
  } else if (activeView === 'history') refreshHistory(false);
  else {
    document.getElementById('live-status').textContent = paused ? 'Suivi en pause' : 'Reprise du suivi';
    refreshList(false);refreshContent(false);
  }
});
window.addEventListener('pagehide', () => {
  pageSuspended = true;
  for (const scope of ['list','content','stats','history','attempts']) cancelScope(scope);
});
window.addEventListener('pageshow', () => {
  if (!pageSuspended) return;
  pageSuspended = false;
  if (activeView === 'history') refreshHistory(false);
  else {refreshList(false);refreshContent(false);}
});
</script>
</body>
</html>`);
}

const server = http.createServer((req, res) => {
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.setHeader('Cache-Control', 'no-store');
  res.setHeader('X-Frame-Options', 'DENY');
  res.setHeader('Referrer-Policy', 'no-referrer');
  try {
    handleRequest(req, res);
  } catch (error) {
    const status = error instanceof HttpError ? error.status : 500;
    if(status===429) res.setHeader('Retry-After','60');
    if (status === 500) console.error('Visualiseur : erreur interne', error.code || error.name);
    if (!res.headersSent) {
      res.writeHead(status, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end(status === 500 ? 'erreur interne' : error.message);
    } else { res.destroy(); }
  }
});
server.requestTimeout = 10000;
server.headersTimeout = 10000;
server.maxHeadersCount = 50;
server.on('error', error => {
  console.error('Visualiseur : démarrage impossible', error.code || error.name);
  process.exitCode = 1;
});

// Lot 83 (VIE-09) : arrêt propre. Avant ce lot, SIGTERM/SIGINT tuaient le
// processus par défaut, au milieu d'une réponse (contenu tronqué, connexion
// keep-alive coupée sans fin propre). Désormais : plus aucune nouvelle
// connexion, les connexions inactives sont fermées tout de suite, les
// requêtes en cours ont 5 s pour finir, puis fermeture forcée des
// survivantes — le processus sort toujours avec le code 0.
let arretEnCours = false;
function arretPropre(signal) {
  if (arretEnCours) return; // un second signal est ignoré : l'arrêt est déjà engagé
  arretEnCours = true;
  console.log('Visualiseur : signal ' + signal + ' — arrêt propre (fermeture du serveur)');
  const forcer = setTimeout(() => {
    // Connexions encore ouvertes après 5 s (requête longue, en-têtes
    // incomplets) : fermées de force pour que le processus ne traîne pas.
    if (typeof server.closeAllConnections === 'function') server.closeAllConnections();
  }, 5000);
  if (typeof forcer.unref === 'function') forcer.unref(); // ne maintient pas la boucle à lui seul
  if (typeof server.closeIdleConnections === 'function') server.closeIdleConnections();
  server.close(() => { clearTimeout(forcer); process.exit(0); });
}
process.on('SIGTERM', () => arretPropre('SIGTERM'));
process.on('SIGINT', () => arretPropre('SIGINT'));

checkConfig();
server.listen(PORT, HOST, () => {
  const address = server.address();
  console.log('Visualiseur de logs : http://' + HOST + ':' + address.port);
});

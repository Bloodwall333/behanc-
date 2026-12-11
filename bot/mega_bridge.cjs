'use strict';
/* MEGA public-share adapter: bounded retries, actionable sanitized failure codes.
 * Download links supplied by the user only; no account, quota, or license bypass.
 * One job per subprocess; share link is read from stdin, never from argv/logs.
 */
const fs = require('node:fs');
const path = require('node:path');
const {pipeline} = require('node:stream/promises');
const {Transform} = require('node:stream');
const {randomBytes} = require('node:crypto');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const VIDEO = new Set(['.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi', '.ts']);
const PHOTO = new Set(['.jpg', '.jpeg', '.png', '.webp', '.gif']);
const emit = event => process.stdout.write(JSON.stringify(event) + '\n');
function positiveInteger(value, fallback, upper) {
  const n = Number(value);
  return Number.isSafeInteger(n) && n >= 1 ? Math.min(n, upper) : fallback;
}
function failure(error) {
  // No raw exception, file share URL, share key, or CDN URL reaches the bot.
  const message = String(error && error.message || error || '').slice(0, 600);
  const code = String(error && error.code || '');
  const status = Number(error && (error.status || error.statusCode));
  if (/MEGA support requires Node\.js/i.test(message)) return ['DEPENDENCY', 'Install Node.js and megajs in the bot directory.', false];
  if (/Unsupported or incomplete MEGA|Only public MEGA|Invalid URL|invalid share url|too few arguments|no hash/i.test(message)) return ['INVALID_LINK', 'MEGA public-share address or decryption key is incomplete.', false];
  if (/could not be decrypted|wrong key|decrypt|MAC mismatch|integrity|corrupt/i.test(message)) return ['INVALID_KEY', 'MEGA shared file cannot be decrypted with the supplied link key.', false];
  if (/Bandwidth limit|MEGA returned a 509|transfer quota|quota exceeded|exceeded transfer|EOVERQUOTA|\(-17\)/i.test(message) || status === 509) return ['QUOTA', 'MEGA transfer quota reached; retry after the provider resets the allowance.', false];
  if (/rate.?limit|too many requests|temporarily blocked/i.test(message) || status === 429) return ['RATE_LIMIT', 'MEGA rate-limited this transfer; retry later.', false];
  if (/ENOENT|not found|file has been removed|Node \(file or folder\) not found/i.test(message) || status === 404 || status === 410 || /\(-9\)|\(-11\)/.test(message)) return ['NOT_FOUND', 'MEGA shared file or folder entry is unavailable.', false];
  if (/ETIMEDOUT|ECONNRESET|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|network|socket hang up|timed out|timeout|EAGAIN|temporary congestion|server malfunction|fetch failed|invalid response|\(-3\)|5\d\d status|\(-18\)/i.test(message) || [500,502,503,504].includes(status) || ['ETIMEDOUT','ECONNRESET','EAI_AGAIN','ENOTFOUND','EAGAIN'].includes(code)) return ['NETWORK', 'Temporary MEGA network or server failure.', true];
  if (/incomplete|too few bytes|premature close|aborted|unexpected end/i.test(message)) return ['INCOMPLETE', 'MEGA media transfer was interrupted before completion.', true];
  if (/configured size|larger than|too large|Maximum file/i.test(message)) return ['LIMIT', 'MEGA file exceeds the configured transfer limit.', false];
  if (/unsupported/i.test(message)) return ['UNSUPPORTED', 'Unsupported MEGA share or media type.', false];
  return ['UPSTREAM', 'MEGA source returned an unclassified error; inspect local diagnostics.', false];
}
function codedError(code, message) {const e=new Error(message);e.megaCode=code;return e;}
async function input() {
  let raw='';
  for await (const chunk of process.stdin) {
    raw += chunk.toString('utf8');
    if (raw.length > 5000) throw codedError('INVALID_LINK', 'Invalid MEGA job configuration.');
  }
  let data;
  try {data=JSON.parse(raw);} catch {throw codedError('INVALID_LINK', 'Invalid MEGA job configuration.');}
  if (!data || typeof data.url !== 'string' || !/^https:\/\/(mega\.nz|mega\.co\.nz)\//i.test(data.url)) throw codedError('INVALID_LINK', 'Only public MEGA share links are allowed.');
  if (!/^https:\/\/(mega\.nz|mega\.co\.nz)\/(file|folder)\/[A-Za-z0-9_-]{6,}#[A-Za-z0-9_-]{10,}/i.test(data.url)
      && !/^https:\/\/(mega\.nz|mega\.co\.nz)\/#(!|F!)[A-Za-z0-9_-]{6,}![A-Za-z0-9_-]{10,}/i.test(data.url)) throw codedError('INVALID_LINK','Unsupported or incomplete MEGA public share URL.');
  if (data.op !== 'list' && data.op !== 'download' && data.op !== 'tree') throw codedError('UNSUPPORTED','Unsupported MEGA operation.');
  return data;
}
function flatten(node, files, depth=0) {
  if(depth > 20 || files.length > 1500) throw codedError('LIMIT','MEGA folder is too large or deeply nested.');
  if(node.directory || Array.isArray(node.children)) for(const child of (node.children || [])) flatten(child,files,depth+1);
  else files.push(node);
}
function media(node) {
  const entries=[];flatten(node,entries);
  return entries.filter(f=>VIDEO.has(path.extname(String(f.name || '')).toLowerCase()) || PHOTO.has(path.extname(String(f.name || '')).toLowerCase()));
}

// Build a hierarchy WITHOUT transferring files or exposing share keys.
// Each entry is referenced by its native MEGA node id, with deterministic
// catalogue indices as a fallback for older megajs versions.
function buildTree(root) {
  const nodes=[];
  const ids=new Map();
  const walk=(item,parent,depth)=>{
    if(depth>24 || nodes.length>=1500) throw codedError('LIMIT','MEGA folder tree exceeds safety limits.');
    const directory=!!(item.directory || Array.isArray(item.children));
    const ext=path.extname(String(item.name||'')).toLowerCase();
    if(!directory && !VIDEO.has(ext) && !PHOTO.has(ext)) return;
    const id=String(item.nodeId || ('entry:'+nodes.length));
    if(ids.has(id)) throw codedError('UPSTREAM','Duplicate MEGA entry identifiers.');
    const node={id,name:String(item.name|| (directory?'Folder':'Media')).slice(0,160),
                type:directory?'folder':'file', parent, size:Number(item.size)||0};
    nodes.push(node);ids.set(id,item);
    if(directory) for(const child of item.children||[])walk(child,id,depth+1);
  };
  if(root.directory || Array.isArray(root.children)) walk(root,null,0);
  else {
    nodes.push({id:'virtual:root',name:'MEGA',type:'folder',parent:null,size:0});
    const id=String(root.nodeId||'entry:1');
    nodes.push({id,name:String(root.name||'Media'),type:'file',parent:'virtual:root',size:Number(root.size)||0});
    ids.set(id,root);
  }
  return {nodes,ids};
}
function selectionIds(tree, selection) {
  if(!selection) return null;
  if(selection.file_id) {
    const entry=tree.nodes.find(n=>n.id===selection.file_id && n.type==='file');
    if(!entry) throw codedError('NOT_FOUND','Selected file no longer exists.');
    return new Set([entry.id]);
  }
  const folder=tree.nodes.find(n=>n.id===selection.folder_id && n.type==='folder');
  if(!folder) throw codedError('NOT_FOUND','Selected folder no longer exists.');
  const targets=new Set([folder.id]);const allowed=new Set();
  for(const entry of tree.nodes) {
    if(entry.type==='file' && targets.has(entry.parent))allowed.add(entry.id);
    if(entry.type==='folder' && targets.has(entry.parent) && selection.recursive===true) targets.add(entry.id);
  }
  return allowed;
}

async function tryLoad(root) {
  let last;
  for(let n=1;n<=3;n++) {
    try{return await root.loadAttributes();}
    catch(e){last=e;let [code,,retry]=failure(e);if(!retry || n===3) throw e;
      emit({stage:'retry', reason:'metadata', attempt:n, max_attempts:3});await sleep(n*1400);}
  }
  throw last;
}
async function streamItem(item, data, ix, folder) {
  const maxBytes=Number(data.max_bytes);
  if(!Number.isSafeInteger(maxBytes) || maxBytes<=0 || maxBytes>2048*1024*1024) throw codedError('LIMIT','Invalid MEGA download size limit.');
  const expected=Number(item.size);
  if(!Number.isSafeInteger(expected) || expected<=0 || expected>maxBytes) throw codedError('LIMIT','MEGA video exceeds the configured size limit.');
  const extension=path.extname(String(item.name || '')).toLowerCase();
  if(!VIDEO.has(extension) && !PHOTO.has(extension)) throw codedError('UNSUPPORTED','Unsupported MEGA media type.');
  const folderPath=path.resolve(String(folder || ''));
  const target=path.join(folderPath,`mega_${String(ix+1).padStart(3,'0')}_${randomBytes(4).toString('hex')}${extension}`);
  const partial=target+'.part';
  if (!fs.existsSync(folderPath) || !fs.statSync(folderPath).isDirectory()) throw codedError('INVALID_LINK','Invalid download directory.');
  const attempts=[positiveInteger(data.connections,4,4), 2, 1].filter((v,i,a)=>a.indexOf(v)===i);
  let lastError=null;
  for (let attempt=0;attempt<attempts.length;attempt++) {
    let downloaded=0;
    let lastUpdate=Date.now();
    let first=Date.now();
    const limiter=new Transform({transform(chunk,_,callback) {
      downloaded+=chunk.length;
      if(downloaded>maxBytes) return callback(codedError('LIMIT','MEGA video exceeds the configured size limit.'));
      const now=Date.now();
      if(now-lastUpdate>=1400) {
        const elapsed=Math.max(0.1,(now-first)/1000);
        const speed=downloaded/elapsed;
        emit({stage:'downloading',downloaded,total:expected,speed,eta:speed>0 ? (expected-downloaded)/speed : null,connections:attempts[attempt]});
        lastUpdate=now;
      }
      callback(null,chunk);
    }});
    // Keep parent process informed while MEGA resolves slow API/CDN requests.
    const heartbeat=setInterval(()=>emit({stage:'heartbeat'}),12000);
    heartbeat.unref();
    try {
      const download=item.download({maxConnections:attempts[attempt],forceHttps:true,
        handleRetries:(tries, err, cb) => {
          const [code,,retry]=failure(err);
          if(!retry || tries>=3) return cb(err);
          setTimeout(()=>cb(), tries*1100);
        }});
      await pipeline(download,limiter,fs.createWriteStream(partial,{flags:'wx',mode:0o600}));
      if(downloaded !== expected) throw codedError('INCOMPLETE','MEGA transfer incomplete.');
      fs.renameSync(partial,target);
      emit({stage:'result',path:target,title:String(item.name).slice(0,170),size:downloaded});
      return;
    } catch(error) {
      lastError=error;
      try {fs.unlinkSync(partial);} catch {}
      const [code,,retry]=error.megaCode ? [error.megaCode,'',error.megaCode==='INCOMPLETE'] : failure(error);
      if(!retry || attempt===attempts.length-1) break;
      emit({stage:'retry',reason:'transfer',attempt:attempt+1,max_attempts:attempts.length});
      await sleep((attempt+1)*1500);
    } finally {clearInterval(heartbeat);}
  }
  throw lastError;
}
async function main() {
  const data=await input();
  let File;
  try {({File}=require('megajs'));} catch {throw codedError('DEPENDENCY','MEGA support requires Node.js and megajs.');}
  const root=File.fromURL(data.url);
  const selected=await tryLoad(root);
  if(data.op==='tree') {
    emit({stage:'result',nodes:buildTree(selected||root).nodes});return;
  }
  const entries=media(selected || root);
  if(data.op==='list') {
    const limit=positiveInteger(data.limit,40,100);
    const maxBytes=Number(data.max_bytes);
    const tree=buildTree(selected||root);
    const allowed=selectionIds(tree,data.selection);
    const nativeByNode=new Map([...tree.ids.entries()].map(([id,obj])=>[obj,id]));
    const eligible=entries.map((f,index)=>({index,id:nativeByNode.get(f)||f.nodeId||null,
      name:String(f.name || '').slice(0,180),size:f.size}))
      .filter(f=>Number.isSafeInteger(f.size) && f.size>0 && f.size<=maxBytes &&
        (!allowed || allowed.has(f.id)));
    emit({stage:'result',items:eligible.slice(0,limit),count:eligible.length,truncated:eligible.length>limit});
    return;
  }
  const index=Number(data.index);
  if(!Number.isSafeInteger(index) || index<0) throw codedError('NOT_FOUND','Requested MEGA video is unavailable.');
  let item;
  if(data.item_id) {
    const tree=buildTree(selected||root);
    const target=tree.ids.get(String(data.item_id));
    item=entries.find(entry=>entry===target);
  } else {
    item=entries[index];
  }
  if(!item) throw codedError('NOT_FOUND','Requested MEGA video is unavailable.');
  const folder=path.resolve(String(data.folder || ''));
  await streamItem(item,data,index,folder);
}
main().catch(error=>{
  const [code,message,retryable]=error.megaCode
    ? [error.megaCode, ({DEPENDENCY:'Install Node.js and megajs in the bot directory.',INVALID_LINK:'MEGA public-share address or key is incomplete.',LIMIT:'MEGA file exceeds the configured limit.',UNSUPPORTED:'Unsupported MEGA share or media type.',NOT_FOUND:'MEGA shared item is no longer available.',INCOMPLETE:'MEGA media transfer ended prematurely.'})[error.megaCode] || 'MEGA request failed.',false]
    : failure(error);
  emit({stage:'error',code,message,retryable});process.exitCode=1;
});

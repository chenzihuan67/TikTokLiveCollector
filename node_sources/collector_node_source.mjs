import fs from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import crypto from 'node:crypto';

const VERSION = '3.24.1';

function arg(name, def='') {
  const i = process.argv.indexOf('--'+name);
  return i >= 0 && i + 1 < process.argv.length ? process.argv[i+1] : def;
}
function nowIso(){ return new Date().toISOString(); }
function ensureDir(p){ fs.mkdirSync(p,{recursive:true}); }
function safeValue(v, depth=0){
  if(depth>12) return String(v);
  if(v===null || v===undefined) return v;
  if(typeof v==='bigint') return v.toString();
  if(typeof v==='string'||typeof v==='number'||typeof v==='boolean') return v;
  if(Buffer.isBuffer(v) || v instanceof Uint8Array) return {__bytes_b64__:Buffer.from(v).toString('base64')};
  if(Array.isArray(v)) return v.map(x=>safeValue(x,depth+1));
  if(typeof v==='object'){
    // protobufjs Long objects must remain exact decimal strings; never flatten
    // their 64-bit value through a JavaScript Number.
    if(Number.isInteger(v.low) && Number.isInteger(v.high) && typeof v.toString==='function'){
      try { return v.toString(); } catch {}
    }
    const out={};
    for(const [k,x] of Object.entries(v)){
      try{ out[k]=safeValue(x,depth+1); }catch{ out[k]=String(x); }
    }
    return out;
  }
  return String(v);
}
function pick(obj, names){
  if(!obj || typeof obj!=='object') return [undefined,false];
  for(const n of names){ if(Object.prototype.hasOwnProperty.call(obj,n)) return [obj[n],true]; }
  return [undefined,false];
}
function walkObjects(v, out=[]){
  if(!v || typeof v!=='object') return out;
  out.push(v);
  if(Array.isArray(v)){ for(const x of v) walkObjects(x,out); }
  else { for(const x of Object.values(v)) walkObjects(x,out); }
  return out;
}
function findEnvelope(data){
  const objs=walkObjects(data,[]);
  for(const d of objs){
    for(const k of ['envelopeInfo','envelope_info','treasureBox','treasure_box','envelope']){
      if(d && typeof d[k]==='object' && !Array.isArray(d[k])) return [data,d[k]];
    }
  }
  for(const d of objs){
    if(['envelopeId','envelope_id','treasureBoxId','treasure_box_id'].some(k=>d && Object.prototype.hasOwnProperty.call(d,k))) return [data,d];
  }
  return [data,{}];
}

function parseCookieHeaderBundle(header){
  const values={};
  for(const part of String(header||'').split(';')){
    const i=part.indexOf('='); if(i<1) continue;
    const k=part.slice(0,i).trim().toLowerCase();
    const v=part.slice(i+1).trim();
    if(k && v) values[k]=v;
  }
  const sessionId=values['sessionid']||values['sessionid_ss']||values['sid_tt']||'';
  const ttTargetIdc=values['tt-target-idc']||'';
  if(!sessionId || !ttTargetIdc) return null;
  return {type:'cookie',value:{sessionId,ttTargetIdc}};
}
function readVarint(buf, start){
  let pos=start, shift=0n, value=0n;
  while(pos<buf.length && pos-start<10){
    const b=BigInt(buf[pos++]); value|=(b&0x7fn)<<shift;
    if((b&0x80n)===0n) return [value,pos]; shift+=7n;
  }
  throw new Error('invalid varint');
}
function wireFields(input){
  const buf=Buffer.from(input||[]), out=[]; let pos=0;
  while(pos<buf.length){
    let tag; [tag,pos]=readVarint(buf,pos); const no=Number(tag>>3n), wt=Number(tag&7n); if(!no) break;
    if(wt===0){ let v; [v,pos]=readVarint(buf,pos); out.push([no,0,v]); }
    else if(wt===1){ if(pos+8>buf.length) throw new Error('truncated fixed64'); out.push([no,1,buf.subarray(pos,pos+8)]); pos+=8; }
    else if(wt===2){ let n; [n,pos]=readVarint(buf,pos); const len=Number(n); if(!Number.isSafeInteger(len)||len<0||pos+len>buf.length) throw new Error('invalid length'); out.push([no,2,buf.subarray(pos,pos+len)]); pos+=len; }
    else if(wt===5){ if(pos+4>buf.length) throw new Error('truncated fixed32'); out.push([no,5,buf.subarray(pos,pos+4)]); pos+=4; }
    else throw new Error('unsupported wire type '+wt);
  }
  return out;
}
function wf(fields,no,wt){ const row=fields.find(x=>x[0]===no&&x[1]===wt); return row?row[2]:undefined; }
function wInt(fields,no){ const v=wf(fields,no,0); if(v===undefined) return null; return v<=BigInt(Number.MAX_SAFE_INTEGER)?Number(v):v.toString(); }
function wStr(fields,no){ const v=wf(fields,no,2); if(v===undefined) return ''; try{return Buffer.from(v).toString('utf8');}catch{return '';} }
function decodeEnvelopeWire(input){
  try{
    const top=wireFields(input), commonBlob=wf(top,1,2), envBlob=wf(top,2,2); if(!envBlob) return null;
    const common=commonBlob?wireFields(commonBlob):[], env=wireFields(envBlob);
    const eid=wStr(env,1), method=wStr(common,1)||'WebcastEnvelopeMessage';
    const business=wInt(env,2), diamond=wInt(env,5), people=wInt(env,6), display=wInt(top,3);
    if(!eid && !/EnvelopeMessage/i.test(method)) return null;
    return {display,envelopeInfo:{envelopeId:eid,businessType:business,envelopeIdc:wStr(env,3),sendUserName:wStr(env,4),diamondCount:diamond,peopleCount:people,unpackAt:wInt(env,7),sendUserId:wStr(env,8),createAt:wStr(env,10),roomId:wStr(env,11),skinId:wInt(env,13)}};
  }catch{return null;}
}

function asStr(v){ return v===undefined||v===null||v===''?'':String(v); }
function asInt(v){ if(v===undefined||v===null||v==='') return null; const n=Number(v); return Number.isFinite(n)?Math.trunc(n):null; }
function normalizeEnvelope(source,eventName,data,target,roomHint){
  const [root,info]=findEnvelope(data);
  const lower=String(eventName||'').toLowerCase();
  if((!info || !Object.keys(info).length) && !lower.includes('envelope') && !lower.includes('treasure') && !lower.includes('chest')) return null;
  if(!info || !Object.keys(info).length) return null;
  const [eidRaw,eidPresent]=pick(info,['envelopeId','envelope_id','treasureBoxId','treasure_box_id']);
  const eid=asStr(eidRaw); if(!eid) return null;
  const [diamondRaw,diamondPresent]=pick(info,['diamondCount','diamond_count','coins','coinCount','coin_count','amount']);
  const [peopleRaw,peoplePresent]=pick(info,['peopleCount','people_count','recipientCount','recipient_count']);
  const [unpackRaw,unpackPresent]=pick(info,['unpackAt','unpack_at','openAt','open_at']);
  const [businessRaw,businessPresent]=pick(info,['businessType','business_type']);
  const [idcRaw,idcPresent]=pick(info,['envelopeIdc','envelope_idc']);
  const [createRaw,createPresent]=pick(info,['createAt','create_at']);
  const [roomRaw,roomPresent]=pick(info,['roomId','room_id']);
  const [senderIdRaw,senderIdPresent]=pick(info,['sendUserId','send_user_id','senderUserId','sender_user_id']);
  const [senderNameRaw,senderNamePresent]=pick(info,['sendUserName','send_user_name','senderName','sender_name']);
  const [skinRaw,skinPresent]=pick(info,['skinId','skin_id']);
  const [displayRaw,displayPresent]=pick(root,['display','envelopeDisplay','envelope_display']);
  const display=displayPresent?asInt(displayRaw):null;
  const lifecycle=display===2?'cleanup':display===1?'create':(lower.includes('result')?'result':'observed');
  const diamond=diamondPresent?asInt(diamondRaw):null;
  const people=peoplePresent?asInt(peopleRaw):null;
  const unpack=unpackPresent?asInt(unpackRaw):null;
  const business=businessPresent?asInt(businessRaw):null;
  const room=roomPresent?asStr(roomRaw):asStr(roomHint);
  const senderId=senderIdPresent?asStr(senderIdRaw):'';
  const senderName=senderNamePresent?asStr(senderNameRaw):'';
  const complete=diamond!==null && diamond>0;
  const legacyPortalTotal=(business===4 && diamond!==null && diamond>0 && people!==null && people>0)?diamond+people:null;
  const businessKind=business===1?'user_diamond':business===4?'portal':'';
  const presence={diamond_count:!!diamondPresent,people_count:!!peoplePresent,unpack_at:!!unpackPresent,business_type:!!businessPresent,envelope_idc:!!idcPresent,create_at:!!createPresent,room_id:!!roomPresent,sender_user_id:!!senderIdPresent,sender_name:!!senderNamePresent,skin_id:!!skinPresent,display:!!displayPresent};
  const env={
    envelope_id:eid,business_type:business,business_kind:businessKind,envelope_idc:idcPresent?asStr(idcRaw):'',
    diamond_count:diamond,people_count:people,total_spend_coins:complete?diamond:null,treasure_pool_coins:complete?diamond:null,protocol_amount_coins:complete?diamond:null,promotion_coins:null,
    recipient_count:people,legacy_portal_total_coins:legacyPortalTotal,legacy_portal_pool_component:legacyPortalTotal!==null?diamond:null,legacy_portal_aux_component:legacyPortalTotal!==null?people:null,
    legacy_portal_aux_source:legacyPortalTotal!==null?'field6_people_count':null,legacy_portal_total_derived:legacyPortalTotal!==null,legacy_portal_semantics:legacyPortalTotal!==null?'v2.21-v3.10_compat':null,legacy_portal_confidence:legacyPortalTotal!==null?'compatibility_not_protocol_money_proof':null,
    unpack_at:unpack,create_at:createPresent?asStr(createRaw):'',sender_user_id:senderId,sender_name:senderName,
    room_id:room,skin_id:skinPresent?asInt(skinRaw):null,follow_show_status:null,display,
    event_class:`Node:${source}:${eventName}`,common_method:'WebcastEnvelopeMessage',lifecycle,
    lifecycle_source:displayPresent?`${source}_display`:`${source}_observation`,
    delivery_state:complete?'amount_observed':'partial_observation',complete:!!complete,source_gap:!complete,
    incomplete_reason:complete?'':`${source} observation did not contain a positive treasure amount`,field_presence:presence,
    amount_source:complete?source:'',raw_source:safeValue(info)
  };
  const user=(senderId||senderName)?{user_id:senderId,nickname:senderName,display_id:'',unique_id:''}:null;
  return {
    schema_version:'4.0',collector_version:VERSION,collector_session_id:'',source,captured_at:nowIso(),target,
    room_id:room,msg_id:'',create_time:null,kind:'treasure_box',
    structured:{type:'treasure_box',event_subtype:'envelope',user,message:business===4?'Portal':'Treasure',treasure_box:{...env},envelope:{...env}},
    raw_event_class:`Node:${source}:${eventName}`,source_transport:{library:source,mode:'node_wss'}
  };
}

function firstObjectWith(data, names){
  for(const obj of walkObjects(data,[])){
    if(obj && !Array.isArray(obj) && names.some(name=>Object.prototype.hasOwnProperty.call(obj,name))) return obj;
  }
  return {};
}
function firstImage(data){
  for(const obj of walkObjects(data,[])){
    if(!obj || Array.isArray(obj)) continue;
    for(const key of ['urlList','url_list','urls']){
      if(Array.isArray(obj[key])){ const url=obj[key].find(x=>/^https?:\/\//i.test(String(x||''))); if(url)return String(url); }
    }
    for(const key of ['url','imageUrl','image_url','iconUrl','icon_url']){
      if(/^https?:\/\//i.test(String(obj[key]||''))) return String(obj[key]);
    }
  }
  return '';
}
function normalizeGift(source,eventName,data,target,roomHint){
  if(!/gift/i.test(String(eventName||'')) || !data || typeof data!=='object') return null;
  const root=data;
  const common=(root.common&&typeof root.common==='object')?root.common:firstObjectWith(root,['msgId','msg_id','createTime','create_time']);
  const details=(root.giftDetails&&typeof root.giftDetails==='object')?root.giftDetails:{};
  const ext=(root.extendedGiftInfo&&typeof root.extendedGiftInfo==='object')?root.extendedGiftInfo:
    ((root.gift&&typeof root.gift==='object')?root.gift:(Object.keys(details).length?details:firstObjectWith(root,['giftId','gift_id','diamondCount','diamond_count'])));
  const [rootGiftId]=pick(root,['giftId','gift_id']);
  const [detailGiftId]=pick(details,['giftId','gift_id','id']);
  const [infoGiftId]=pick(ext,['giftId','gift_id','id']);
  const giftId=asStr(rootGiftId??detailGiftId??infoGiftId);
  if(!giftId) return null;
  const [giftType]=pick(root,['giftType','gift_type']);
  const [detailType]=pick(details,['giftType','gift_type','type']);
  const [infoType]=pick(ext,['type','giftType','gift_type']);
  const [repeatEnd]=pick(root,['repeatEnd','repeat_end']);
  const streakable=Number(giftType??detailType??infoType)===1;
  if(streakable && repeatEnd===false) return null;
  const [repeatCount]=pick(root,['repeatCount','repeat_count','quantity']);
  const [diamond]=pick(ext,['diamondCount','diamond_count','diamonds','coinCount','coin_count','cost']);
  const [detailDiamond]=pick(details,['diamondCount','diamond_count','diamonds','coinCount','coin_count','cost']);
  const [name]=pick(ext,['name','giftName','gift_name','displayName','display_name']);
  const [detailName]=pick(details,['name','giftName','gift_name','displayName','display_name']);
  const [roomRaw]=pick(common,['roomId','room_id']);
  const [msgRaw]=pick(common,['msgId','msg_id','messageId','message_id']);
  const [createRaw]=pick(common,['createTime','create_time']);
  const user=(root.user&&typeof root.user==='object')?root.user:firstObjectWith(root,['uniqueId','unique_id','nickname','userId','user_id']);
  const [uid]=pick(user,['userId','user_id','id']);
  const [unique]=pick(user,['uniqueId','unique_id']);
  const [nickname]=pick(user,['nickname','displayName','display_name']);
  const room=asStr(roomRaw||roomHint);
  const qty=Math.max(1,asInt(repeatCount)||1);
  const unit=asInt(diamond??detailDiamond);
  return {
    schema_version:'4.0',collector_version:VERSION,collector_session_id:'',source,captured_at:nowIso(),target,
    room_id:room,msg_id:asStr(msgRaw),create_time:asInt(createRaw),kind:'gift',
    structured:{type:'gift',user:{user_id:asStr(uid),unique_id:asStr(unique),display_id:asStr(unique),nickname:asStr(nickname)||asStr(unique)||asStr(uid)},gift:{gift_id:giftId,name:asStr(name??detailName)||'Gift',name_en:asStr(name??detailName)||'Gift',quantity:qty,repeat_count:qty,repeat_end:repeatEnd===undefined?null:!!repeatEnd,diamond_count:unit,image_url:firstImage(ext)||firstImage(details),extended_info_source:source}},
    raw_event_class:`Node:${source}:${eventName}`,source_transport:{library:source==='piratetok_js'?'piratetok-live-js':'tiktok-live-connector',mode:source==='node_connector_auth'?'authenticated_webcast':(source==='piratetok_js'?'piratetok_js':'anonymous_webcast')}
  };
}

function planEvidence(error) {
  const pattern=/business plan (?:is )?required|requires (?:a )?business plan/i;
  const response=error?.response??error?.cause?.response;
  const body=response?.data;
  const message=typeof body==='string'?body:(body?.message??body?.error?.message??body?.error??'');
  const status=Number(response?.status??response?.statusCode);
  if(status>=400 && status<500 && pattern.test(String(message)))return 'confirmed';
  return pattern.test(String(error?.message??''))?'unverified':'none';
}
if(process.argv.includes('--self-test')){
  if(planEvidence({message:'Business plan required'})!=='unverified' ||
     planEvidence({name:'SignatureMissingTokensError'})!=='none' ||
     planEvidence({response:{status:403,data:{message:'Requires a Business plan'}}})!=='confirmed')
    throw new Error('plan evidence classification failed');
  const sample={display:1,envelopeInfo:{envelopeId:'8100000000000000005',businessType:4,diamondCount:600,peopleCount:400,roomId:'8100000000000000006',sendUserId:'9007199254740993123',sendUserName:'Self Test'}};
  const rec=normalizeEnvelope('node_connector_auth','envelope',sample,'@selftest','8100000000000000006');
  if(!rec || rec.structured?.envelope?.diamond_count!==600) throw new Error('node treasure amount self-test failed');
  if(rec.structured?.envelope?.legacy_portal_total_coins!==1000) throw new Error('node legacy portal 600+400 self-test failed');
  if(rec.structured?.envelope?.envelope_id!=='8100000000000000005') throw new Error('node bigint id self-test failed');
  const gift=normalizeGift('node_connector_auth','GIFT',{giftId:'5655',repeatCount:3,repeatEnd:true,user:{userId:'123',uniqueId:'giver',nickname:'Giver'},common:{msgId:'9988',roomId:'8100000000000000006',createTime:'1789788000000'},giftDetails:{giftType:1,giftName:'Rose'},extendedGiftInfo:{giftId:'5655',name:'Rose',cost:1,image:{urlList:['https://example.invalid/rose.png']}}},'@selftest','8100000000000000006');
  if(!gift || gift.structured?.gift?.quantity!==3 || gift.structured?.gift?.diamond_count!==1) throw new Error('node gift quantity/price self-test failed');
  if(gift.structured?.gift?.image_url!=='https://example.invalid/rose.png') throw new Error('node gift image self-test failed');
  const interim=normalizeGift('node_connector_auth','GIFT',{giftId:'5655',repeatCount:2,repeatEnd:false,giftDetails:{giftType:1}},'@selftest','8100000000000000006');
  if(interim!==null) throw new Error('node gift streak de-duplication self-test failed');
  const cb=parseCookieHeaderBundle('ttwid=abc; sessionid=SID123; tt-target-idc=sg1');
  if(cb?.value?.sessionId!=='SID123'||cb?.value?.ttTargetIdc!=='sg1') throw new Error('authenticated cookie bundle self-test failed');
  const encVar=(n)=>{let x=BigInt(n),a=[];do{let b=Number(x&0x7fn);x>>=7n;if(x)b|=128;a.push(b)}while(x);return Buffer.from(a)};
  const fldV=(n,v)=>Buffer.concat([encVar((BigInt(n)<<3n)|0n),encVar(v)]);
  const fldB=(n,b)=>{b=Buffer.from(b);return Buffer.concat([encVar((BigInt(n)<<3n)|2n),encVar(b.length),b])};
  const envWire=Buffer.concat([fldB(1,Buffer.from('E600')),fldV(2,4),fldV(5,600),fldV(6,20)]);
  const commonWire=Buffer.concat([fldB(1,Buffer.from('WebcastEnvelopeMessage')),fldV(2,123),fldV(3,456)]);
  const payload=Buffer.concat([fldB(1,commonWire),fldB(2,envWire),fldV(3,1)]);
  const wire=decodeEnvelopeWire(payload);
  if(!wire||wire.envelopeInfo?.diamondCount!==600||wire.envelopeInfo?.peopleCount!==20) throw new Error('raw envelope wire self-test failed');
  process.stdout.write(JSON.stringify({ok:true,amount:rec.structured.envelope.diamond_count,legacy_portal_total:rec.structured.envelope.legacy_portal_total_coins,envelope_id:rec.structured.envelope.envelope_id,gift_quantity:gift.structured.gift.quantity,gift_unit:gift.structured.gift.diamond_count,auth_cookie_bundle:true,raw_wire_amount:wire.envelopeInfo.diamondCount})+'\n');
  process.exit(0);
}

const mode=arg('mode','node_connector');
const targetRaw=arg('target','');
const target=targetRaw.startsWith('@')?targetRaw:'@'+targetRaw;
const username=target.replace(/^@/,'');
const dataRoot=path.resolve(arg('data-root','.'));
const stopFile=path.resolve(arg('stop-file',path.join(dataRoot,'.stop')));
const manifestFile=path.resolve(arg('manifest-file',path.join(dataRoot,'manifest.json')));
const roomHint=arg('room-id','');
ensureDir(dataRoot); ensureDir(path.dirname(manifestFile));
const cleanPath=path.join(dataRoot,'events_clean.jsonl');
const rawPath=path.join(dataRoot,'events_node_raw.jsonl');
const wirePath=path.join(dataRoot,'events_node_wire.jsonl');
let state='starting', connectionState='starting', lastReason='', errorClass='', roomId=roomHint, packageVersion='';
let eventCount=0,envelopeCount=0,amountCount=0,rawEnvelopeCount=0,rawDataCount=0,rawDataBytes=0,handlerErrors=0,lastHandlerError='',lastEventAt='',lastHeartbeat=Date.now()/1000,reconnectCount=0;
let client=null,stopping=false,connectedAt=Date.now();
let lastDiagnostic=null;
function captureDiagnostic(e,stage,retry){
  // Only structured technical enums/status codes. Raw upstream text can contain cookies or signed URLs.
  const safe=(v)=>/^(?:[A-Za-z][A-Za-z0-9_]{0,60}(?:Error|Exception)|Error|E[A-Z_]{2,30})$/.test(String(v||''))?String(v):null;
  const code=Number(e?.response?.status??e?.statusCode??e?.status);
  lastDiagnostic={at:nowIso(),stage,retry,exception:safe(e?.name),cause:safe(e?.cause?.name),
    code:safe(e?.code)||safe(e?.cause?.code),http_status:Number.isInteger(code)&&code>=100&&code<=599?code:null};
}
function writeManifest(){
  const o={version:VERSION,role:'optional_node_source',source:mode,library:mode,pid:process.pid,state,connection_state:connectionState,session_dir:dataRoot,target,room_id:roomId,last_event_at:lastEventAt,last_heartbeat_at_unix:lastHeartbeat,last_reason:lastReason,last_diagnostic:lastDiagnostic,error_class:errorClass,event_count:eventCount,envelope_count:envelopeCount,amount_count:amountCount,raw_envelope_count:rawEnvelopeCount,raw_data_count:rawDataCount,raw_data_bytes:rawDataBytes,handler_error_count:handlerErrors,last_handler_error:lastHandlerError,package_version:packageVersion,reconnect_count:reconnectCount,capture_scope:'all-events-decoded + all-protobuf-raw/treasure-clean',started_at:startedAt};
  let last=null;
  for(let i=0;i<8;i++){
    const tmp=manifestFile+'.tmp.'+process.pid+'.'+Date.now()+'.'+Math.random().toString(16).slice(2);
    try {
      fs.writeFileSync(tmp,JSON.stringify(o,null,2),'utf8');
      fs.renameSync(tmp,manifestFile);
      return true;
    } catch(e) {
      last=e;
      try{fs.unlinkSync(tmp)}catch{}
      if(i<7){ const until=Date.now()+Math.min(180,20*(i+1)); while(Date.now()<until){} }
    }
  }
  // Status output must never kill raw capture.
  process.stderr.write(JSON.stringify({event:'manifest_write_failed',at:nowIso(),code:last?.code||'',error:String(last||'')})+'\n');
  return false;
}
function appendJson(p,o){ fs.appendFileSync(p,JSON.stringify(safeValue(o))+'\n','utf8'); }
function handleEvent(eventName,data){
  try{
    lastEventAt=nowIso(); lastHeartbeat=Date.now()/1000; state='running'; connectionState='connected'; eventCount++;
    appendJson(rawPath,{captured_at:lastEventAt,source:mode,transport:mode,event_name:eventName,data:safeValue(data)});
    const safe=safeValue(data);
    const rec=normalizeEnvelope(mode,eventName,safe,target,roomId)||normalizeGift(mode,eventName,safe,target,roomId);
    if(rec){
      rec.collector_session_id=path.basename(dataRoot);
      if(rec.room_id){roomId=String(rec.room_id);}
      if(rec.kind==='treasure_box'){
        const env=rec.structured?.envelope||{}; if(env.room_id){roomId=String(env.room_id);rec.room_id=roomId;}
        envelopeCount++; if(Number(env.diamond_count)>0) amountCount++;
      }
      appendJson(cleanPath,rec);
    }
  }catch(e){ handlerErrors++; lastHandlerError=String(e?.stack||e); lastReason=lastHandlerError; errorClass='NodeEventHandlerError'; }
  writeManifest();
}
async function stopClient(){
  if(!client) return;
  for(const name of ['disconnect','close','stop']){ const fn=client?.[name]; if(typeof fn==='function'){ try{ await fn.call(client); return; }catch{} } }
}
const startedAt=nowIso();
writeManifest();
setInterval(()=>{ lastHeartbeat=Date.now()/1000; writeManifest(); if(fs.existsSync(stopFile)&&!stopping){ stopping=true; state='stopping';connectionState='stopping';writeManifest();stopClient().finally(()=>process.exit(0)); } },1000).unref();

async function runPirateTok(){
  const mod=await import('piratetok-live-js');
  packageVersion='0.1.5';
  const {TikTokLiveClient,EventType}=mod;
  client=new TikTokLiveClient(username);
  try{ if(typeof client.timeout==='function') client=client.timeout(15000)||client; }catch{}
  try{ if(typeof client.maxRetries==='function') client=client.maxRetries(10)||client; }catch{}
  try{ if(typeof client.staleTimeout==='function') client=client.staleTimeout(90000)||client; }catch{}
  const values=[]; const seen=new Set();
  for(const [k,v] of Object.entries(EventType||{})){ if(typeof v==='string'&&!seen.has(v)){seen.add(v);values.push([k,v]);} }
  const treasureValues=values.filter(([k,v])=>/(envelope|treasure|chest)/i.test(String(k)+' '+String(v)));
  const selected=treasureValues.length?treasureValues:values;
  for(const [name,ev] of selected){ try{ client.on(ev,(data)=>handleEvent(name,data)); }catch{} }
  state='running'; connectionState='connecting'; writeManifest();
  const r=await client.connect();
  if(r?.roomId) roomId=String(r.roomId);
  state='running'; connectionState='connected'; errorClass=''; lastReason=''; connectedAt=Date.now(); writeManifest();
  while(!stopping) await new Promise(r=>setTimeout(r,500));
}

async function runConnector(authenticated=false){
  const mod=await import('tiktok-live-connector');
  packageVersion='2.5.0';
  const {TikTokLiveConnection,WebcastEvent,ControlEvent}=mod;
  const cookieHeader=String(process.env.TLC_PIRATETOK_COOKIES||'').trim();
  const cookieBundle=parseCookieHeaderBundle(cookieHeader);
  if(authenticated && !cookieBundle) throw new Error('authenticated connector requires sessionid + tt-target-idc');
  let attempt=0;
  let extendedGifts=true;
  while(!stopping){
    let disconnectedResolve=()=>{};
    const disconnected=new Promise(resolve=>{disconnectedResolve=resolve;});
    const options={processInitialData:true,fetchRoomInfoOnConnect:false,enableExtendedGiftInfo:extendedGifts};
    if(authenticated){ options.session={cookie:cookieBundle}; options.authenticateWs=true; }
    client=new TikTokLiveConnection(username,options);
    const values=[]; const seen=new Set();
    for(const [k,v] of Object.entries(WebcastEvent||{})){ if(typeof v==='string'&&!seen.has(v)){seen.add(v);values.push([k,v]);} }
    const treasureValues=values.filter(([k,v])=>/(envelope|treasure|chest)/i.test(String(k)+' '+String(v)));
    const selected=values; // Observe all decoded events to distinguish idle treasure from stalled transport.
    for(const [name,ev] of selected){ try{ client.on(ev,(data)=>handleEvent(name,data)); }catch{} }
    if(ControlEvent){
      try{ client.on(ControlEvent.RAW_DATA,(messageTypeName,binary)=>{
        const name=String(messageTypeName||'');
        const buf=Buffer.from(binary||[]);
        rawDataCount++; rawDataBytes+=buf.length;
        appendJson(wirePath,{captured_at:nowIso(),source:mode,transport:'rawData',message_type:name,payload_size_bytes:buf.length,payload_sha256:crypto.createHash('sha256').update(buf).digest('hex'),payload_b64:buf.toString('base64')});
        if(/WebcastEnvelopeMessage|Envelope/i.test(name)){
          rawEnvelopeCount++;
          const decoded=decodeEnvelopeWire(buf);
          if(decoded) handleEvent('RAW:'+String(name||'WebcastEnvelopeMessage'),decoded);
        }
        writeManifest();
      }); }catch{}
      try{ client.on(ControlEvent.DECODED_DATA,(event,decodedData)=>{
        if(/WebcastEnvelopeMessage|Envelope/i.test(String(event||''))) handleEvent('DECODED:'+String(event||'WebcastEnvelopeMessage'),decodedData);
      }); }catch{}
      try{ client.on(ControlEvent.ERROR,(e)=>{lastReason=String(e?.info||e?.message||e||'');errorClass=String(e?.exception?.name||'ConnectorError');writeManifest();}); }catch{}
      try{ client.on(ControlEvent.DISCONNECTED,(e)=>{connectionState='reconnecting';lastReason=JSON.stringify(safeValue(e));writeManifest();disconnectedResolve(e);}); }catch{}
    }
    state='running'; connectionState=attempt?'reconnecting':'connecting'; writeManifest();
    try{
      const r=await client.connect(roomHint||undefined);
      if(r?.roomId) roomId=String(r.roomId);
      connectedAt=Date.now(); state='running'; connectionState='connected'; errorClass=''; lastReason=authenticated?'authenticated session + RoomID supplied; PirateTok JS bootstrap replaced':'RoomID supplied; discovery bypassed'; attempt=0; writeManifest();
      await Promise.race([disconnected, new Promise(resolve=>{
        const timer=setInterval(()=>{
          if(stopping || (Date.now()-Math.max(connectedAt,Date.parse(lastEventAt)||0))>600000){
            lastReason='No decoded events for 600s; reconnecting'; clearInterval(timer); resolve();
          }
        },1000);
        disconnected.finally(()=>clearInterval(timer));
      })]);
    }catch(e){
      if(stopping) break;
      const errorText=String(e?.stack||e);
      const plan=planEvidence(e);
      const permanentBusinessPlan=plan==='confirmed';
      const missingTokens=/SignatureMissingTokensError/i.test(errorText);
      captureDiagnostic(e,'connect',plan!=='none'||missingTokens?'stopped_this_session':'scheduled');
      if(missingTokens && !permanentBusinessPlan){
        lastReason='Signature service returned no usable signing tokens; retries stopped for this session; check service configuration';
        errorClass='MissingSigningTokens'; state='unavailable'; connectionState='unavailable'; writeManifest();
      }else if(permanentBusinessPlan){
        lastReason='Signature service requires a Business plan; retries suppressed for this session';
        errorClass='PermanentUnavailable'; state='unavailable'; connectionState='unavailable'; writeManifest();
      }else if(plan==='unverified'){
        lastReason='Connector reported a plan restriction without a verifiable service response; retries stopped for this session';
        errorClass='UnverifiedServiceRestriction'; state='unavailable'; connectionState='unavailable'; writeManifest();
      }else if(extendedGifts && /(available gifts|gift[^\n]*403|403[^\n]*gift)/i.test(errorText)){
        extendedGifts=false;
        lastReason='Extended gift catalog was rejected; reconnecting without it while preserving live events';
        errorClass=String(e?.name||'ConnectorConnectError'); connectionState='reconnecting'; writeManifest();
      }else{
        lastReason='Connection failed; retry scheduled';
        errorClass=String(e?.name||'ConnectorConnectError'); connectionState='reconnecting'; writeManifest();
      }
      if(plan!=='none' || missingTokens){
        try{ await stopClient(); }catch{}
        client=null;
        while(!stopping){ await new Promise(r=>setTimeout(r,5000)); lastHeartbeat=Date.now()/1000; writeManifest(); }
        return;
      }
    }finally{
      try{ await stopClient(); }catch{}
      client=null;
    }
    if(stopping) break;
    reconnectCount++; attempt++;
    const delay=Math.min(30000,1000*Math.pow(2,Math.min(attempt,5)))+Math.floor(Math.random()*750);
    await new Promise(resolve=>setTimeout(resolve,delay));
  }
}

try{
  if(mode==='piratetok_js') await runPirateTok();
  else if(mode==='node_connector') await runConnector();
  else if(mode==='node_connector_auth') await runConnector(true);
  else throw new Error('unknown mode '+mode);
}catch(e){
  const txt=String(e?.stack||e);
  const knownBootstrap=(mode==='piratetok_js' && /ttwid|bootstrap|TikTokBlockedError/i.test(txt));
  captureDiagnostic(e,'initialization','stopped_this_session');
  if(knownBootstrap){
    state='unavailable';connectionState='unavailable';errorClass=/TikTokBlockedError/i.test(txt)?'AccessRejected':'BootstrapFailed';
    lastReason='PirateTok JS session initialization failed; stopped for this session';writeManifest();
    while(!stopping && !fs.existsSync(stopFile)){ await new Promise(r=>setTimeout(r,5000)); lastHeartbeat=Date.now()/1000; writeManifest(); }
  }else{
    state='error';connectionState='error';errorClass=e?.name||'Error';lastReason='Source worker failed during initialization';writeManifest();
    process.stderr.write(lastReason+'\n'); process.exitCode=2;
  }
}

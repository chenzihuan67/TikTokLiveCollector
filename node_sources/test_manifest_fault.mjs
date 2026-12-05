import fs from 'node:fs';
import vm from 'node:vm';
const text=fs.readFileSync(new URL('./collector_node_source.mjs',import.meta.url),'utf8');
const fn=text.slice(text.indexOf('function writeManifest(){'),text.indexOf('function appendJson('));
let denied=true,writes=0,errors=0,unlinks=0;
const context={
  lastDiagnostic:null,VERSION:'test',mode:'node_connector',process:{pid:1,stderr:{write(){errors++}}},
  state:'running',connectionState:'connected',dataRoot:'.',target:'@test',roomId:'8100000000000000007',
  lastEventAt:'',lastHeartbeat:1,lastReason:'',errorClass:'',eventCount:0,envelopeCount:0,amountCount:0,
  rawEnvelopeCount:0,rawDataCount:0,rawDataBytes:0,handlerErrors:0,lastHandlerError:'',packageVersion:'test',
  reconnectCount:0,startedAt:'',manifestFile:'test.json',nowIso:()=>'',
  fs:{writeFileSync(){writes++},renameSync(){if(denied)throw Object.assign(new Error('sharing violation'),{code:'EPERM'})},unlinkSync(){unlinks++}},
  Date,Math,JSON
};
vm.createContext(context);
vm.runInContext(fn+';writeManifest()',context);
if(errors!==1)throw Error('EPERM exhaustion not logged exactly once');
if(writes!==8)throw Error('Expected 8 bounded replace attempts, got '+writes);
denied=false;
vm.runInContext('writeManifest()',context);
if(writes!==9)throw Error('Heartbeat did not recover on next write');
if(unlinks<8)throw Error('Temporary files were not cleaned after sharing violations');
console.log('Node manifest EPERM bounded retry and recovery: PASS');

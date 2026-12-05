// Execute the shipped page's handlers with a small in-memory DOM and HTTP fixture.
const fs = require('node:fs');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const source = fs.readFileSync(__dirname + '/gui.py', 'utf8');
function section(from, to) {
  return source.slice(source.indexOf(from), source.indexOf(to, source.indexOf(from)));
}
const saved = {window_width:783, window_height:487, display_scale:113};
const fields = {window_width:'memberWindowWidth', window_height:'memberWindowHeight', display_scale:'memberDisplayScale'};
const controls = Object.fromEntries(Object.entries(fields).map(([key,id])=>[id,{value:saved[key]}]));
const updates=[];
const document = {
  getElementById(id) { return controls[id] ||= {classList:{contains:()=>false}}; },
  activeElement:null
};
const context = vm.createContext({
  document, MEMBER_FIELDS:fields, memberSavedSnapshot:{...saved}, memberSettingsLoaded:true,
  memberSettingsLoading:false, memberSaveChain:Promise.resolve(), memberSaveTimer:null, clearTimeout,
  memberIssues:()=>new Map(),refreshMemberCopy:()=>{}, previewWords:(zh)=>zh,
  currentMemberFormSettings:()=>Object.fromEntries(Object.entries(fields).map(([k,id])=>[k,Number(controls[id].value)])),
  api:async(path,opts)=>{
    if(path.endsWith('/settings')) { const p=JSON.parse(opts.body); updates.push(p); Object.assign(saved,p); }
    return {ok:true,ready:true,geometry:{...saved},feed:{}};
  }
});
vm.runInContext(section('async function saveMemberSettings()', 'let memberPreviewActive=')+
  section('async function openMemberWindow(', 'async function toggleMemberPositioning(')+
  section('async function pollMemberFeedStatus()', 'setInterval(pollMemberFeedStatus'), context);
(async()=>{
  Object.assign(saved,{window_width:617,window_height:1920,display_scale:107});
  assert.equal(await context.openMemberWindow(),true);
  assert.deepEqual(updates,[]);
  controls.memberWindowWidth.value=620;
  document.activeElement=controls.memberDisplayScale;
  await context.pollMemberFeedStatus();
  assert.equal(controls.memberWindowWidth.value,620);
  assert.equal(controls.memberWindowHeight.value,1920);
  assert.equal(controls.memberDisplayScale.value,113);
  await context.saveMemberSettings();
  assert.deepEqual(updates,[{window_width:620}]);
  document.activeElement=null;
  await context.pollMemberFeedStatus();
  assert.equal(controls.memberDisplayScale.value,107);
  console.log('PASS: reopen with stale form, preserve pending edits/focus, sync native geometry, delta save');
})().catch(e=>{console.error(e);process.exitCode=1;});

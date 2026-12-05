// Run the production handlers for mixed valid/invalid edits with a minimal DOM.
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(__dirname+'/gui.py','utf8');
function section(from,to){return source.slice(source.indexOf(from),source.indexOf(to,source.indexOf(from)));}
const freq={type:'checkbox',checked:false};
const size={type:'number',value:'',min:'12',max:'64',valid:false,checkValidity(){return this.valid},setAttribute(k,v){this[k]=v},closest(){return {textContent:'昵称字号'}}};
const notice={};
const controls={freq,size,memberNotice:notice};
const patches=[];
const ctx=vm.createContext({document:{getElementById:id=>controls[id],querySelectorAll:()=>[]},memberSavedSnapshot:{show_frequency:false,name_font_size:28},
 MEMBER_FIELDS:{show_frequency:'freq',name_font_size:'size'},memberSettingsLoaded:true,clearTimeout,memberSaveTimer:null,memberSaveChain:Promise.resolve(),
 previewWords:zh=>zh,refreshMemberCopy:()=>{},currentMemberFormSettings:()=>({name_font_size:Number(size.value),show_frequency:freq.checked}),
 api:async(_,req)=>{patches.push(JSON.parse(req.body))}});
vm.runInContext(section('function memberIssues()', 'function scheduleMemberSave()')+section('async function saveMemberSettings()', 'let memberPreviewActive='),ctx);
(async()=>{
 freq.checked=true;await ctx.saveMemberSettings();
 assert.deepEqual(patches,[{show_frequency:true}]);assert.match(notice.textContent,/昵称字号.*12–64/);
 assert.equal(size['aria-invalid'],'true');
 size.value='37';size.valid=true;await ctx.saveMemberSettings();
 assert.deepEqual(patches[1],{name_font_size:37});assert.equal(size['aria-invalid'],'false');
 console.log('PASS frequency saved with invalid font field; exact field and allowed range shown; corrected size saved independently');
})().catch(e=>{console.error(e);process.exitCode=1});

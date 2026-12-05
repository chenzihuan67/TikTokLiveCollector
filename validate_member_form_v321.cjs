// Development-only DOM behavior test; jsdom is not a Collector runtime dependency.
const fs=require('fs'),assert=require('assert');
const {JSDOM}=require('jsdom');
const source=fs.readFileSync(__dirname+'/gui.py','utf8');
const html=source.split("HTML = r'''")[1].split("'''")[0];
const dom=new JSDOM(html.replace(/<script[\s\S]*?<\/script>/g,''),{runScripts:'outside-only',url:'http://localhost/'});
const w=dom.window,doc=w.document;w.lang='zh';
const delay=ms=>new Promise(r=>setTimeout(r,ms));let calls=[],latency=0,fail=false;
const defaults=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));let saved={...defaults};
w.api=async(path,opt)=>{
 if(path==='/api/member/alert-history')return {items:[]};
 if(!opt)return {...saved};
 const patch=JSON.parse(opt.body);calls.push(patch);await delay(latency);
 if(fail)throw Error('offline');Object.assign(saved,patch);return {...saved};
};
const formScript=html.slice(html.indexOf('const MEMBER_FIELDS='),html.indexOf('let memberPreviewActive='));
w.refreshHeldMemberPreview=()=>{};
w.eval(formScript+html.slice(html.indexOf('function memberFormChanged('),html.indexOf('async function pollMemberFeedStatus('))+"\nwindow.setHistoryRows=(rows)=>{memberHistoryRows=rows;renderMemberHistory()};");
function input(id,value,type='input'){const el=doc.getElementById(id);if(el.type==='checkbox')el.checked=value;else el.value=value;el.dispatchEvent(new w.Event(type,{bubbles:true}));}
(async()=>{
 await w.loadMemberSettings();
 for(let i=0;i<30;i++)input('memberBodyFontSize',20+i%10);
 await delay(260);assert.equal(calls.length,1);assert.equal(saved.body_font_size,29);
 latency=260;input('memberBodyColor','#ff1122');await delay(200);input('memberBodyColor','#11ff22');await delay(650);
 assert.equal(saved.body_color,'#11ff22');assert(!calls.some(c=>'window_width' in c));
 saved.window_width=999;input('memberFirst',false,'change');await delay(500);assert.equal(saved.window_width,999);assert.equal(saved.show_first_event,false);
 const count=calls.length;input('memberBodyFontSize','');await delay(250);assert.equal(calls.length,count);
 input('memberBodyFontSize',32);await delay(500);assert.equal(saved.body_font_size,32);
 latency=0;fail=true;input('memberTextStyle','outline','change');await delay(240);assert(doc.getElementById('memberNotice').textContent.includes('保存失败'));
 fail=false;await w.saveMemberSettings();assert.equal(saved.text_style,'outline');
 w.setHistoryRows([{name:'<img src=x onerror=alert(1)>👩🏽‍💻',uid:'123',target:'room',tags:[],lines:['<script>bad()</script>'],first_at:1,updated_at:2}]);
 assert.equal(doc.querySelectorAll('#memberHistoryList img, #memberHistoryList script').length,0);
 assert(doc.getElementById('memberHistoryList').textContent.includes('<script>bad()</script>'));
 console.log(JSON.stringify({environment:'jsdom; not a real browser/Windows desktop',checks:['debounced input','serialized last edit wins','delta saves preserve native geometry','checkbox auto save','invalid number held back','failed save retry','untrusted nickname and content rendered as text'],requests:calls.length},null,2));
 dom.window.close();
})().catch(e=>{console.error(e);dom.window.close();process.exitCode=1});

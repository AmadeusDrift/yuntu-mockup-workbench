'use strict';
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const status=JSON.parse(fs.readFileSync(path.join(process.argv[2],'desktop-status.json'),'utf8'));
const run=process.argv[3],pending=new Map();let ws,id=0;
async function api(route,body){const r=await fetch(status.url+route,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Workbench':'1'},body:JSON.stringify(body)});const result=await r.json();assert(r.ok,JSON.stringify(result));return result;}
function command(method,params={}){return new Promise((resolve,reject)=>{const key=++id;pending.set(key,{resolve,reject});ws.send(JSON.stringify({id:key,method,params}))});}
async function evaluate(fn,arg){const r=await command('Runtime.evaluate',{expression:`(${fn})(${JSON.stringify(arg)})`,returnByValue:true,awaitPromise:true});assert(!r.exceptionDetails,JSON.stringify(r.exceptionDetails));return r.result.value;}
async function wait(fn){const deadline=Date.now()+180000;while(true){const result=await fn();if(result)return result;assert(Date.now()<deadline,'UI condition timed out');await new Promise(r=>setTimeout(r,150));}}
async function click(selector){await wait(()=>evaluate(sel=>{const el=document.querySelector(sel);return Boolean(el&&!el.disabled)},selector));await evaluate(sel=>document.querySelector(sel).click(),selector);}
async function task(kind,accept=()=>true){return wait(async()=>{const s=await api('/api/state');assert(s.task.status!=='failed',JSON.stringify(s.task));return s.task.kind===kind&&s.task.status==='done'&&(kind!=='preview'||s.task.preview_quality==='full')&&accept(s)?s:false;});}
async function key(name,code){await command('Input.dispatchKeyEvent',{type:'keyDown',key:name,code:name,windowsVirtualKeyCode:code});await command('Input.dispatchKeyEvent',{type:'keyUp',key:name,code:name,windowsVirtualKeyCode:code});}
async function setValue(selector,value){await wait(()=>evaluate(sel=>{const el=document.querySelector(sel);return el&&!el.disabled},selector));await evaluate(({selector,value})=>{const el=document.querySelector(selector);el.value=String(value);el.dispatchEvent(new Event('input',{bubbles:true}));el.dispatchEvent(new Event('change',{bubbles:true}));},{selector,value});}

const crypto=require('node:crypto');
const hash=file=>crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const batches={},checks=[];
async function exportBatch(label,expected){
 await click('[data-step-target="4"]');
 await click('[data-nas-mode="local"]');
 const before=(await api('/api/state')).task.task_id;
 await click('[data-action="batch"]');const state=await task('batch',s=>s.task.task_id!==before);
 const folder=state.task.results[0],saved=JSON.parse(fs.readFileSync(path.join(folder,'运行状态.json'),'utf8'));
 assert.deepEqual(saved.identity.files.map(row=>row[0]),expected);
 assert.deepEqual(Object.keys(saved.records).sort(),[...expected].sort());
 const actual=[];function scan(dir){for(const f of fs.readdirSync(dir,{withFileTypes:true})){const p=path.join(dir,f.name);if(f.isDirectory())scan(p);else if(/\.(png|jpg)$/i.test(f.name))actual.push(path.relative(folder,p).replaceAll('\\','/'));}}scan(folder);
 const listed=[];
 for(const record of Object.values(saved.records)){
  assert.equal(record.status,'成功');assert.equal(record.outputs.length,sceneCount);
  for(const p of record.outputs){listed.push(p.replaceAll('\\','/'));assert.equal(hash(path.join(folder,p)),record.sha256[p]);}
 }
 assert.deepEqual(actual.sort(),listed.sort());
 batches[label]={path:folder,records:saved.records,files:expected,outputs:listed.length};
 console.log('PASS batch '+label+': '+expected.length+' prints / '+listed.length+' images');
 return batches[label];
}
function compare(before,after,name,changed){
 const a=before.records[name],b=after.records[name];assert(a&&b);
 const differences=a.outputs.filter((p,i)=>hash(path.join(before.path,p))!==hash(path.join(after.path,b.outputs[i]))).length;
 if(changed)assert(differences>0,name+' did not change');else assert.equal(differences,0,name+' unexpectedly changed');
 checks.push({print:name,before:before.path,after:after.path,expected_changed:changed,different_scenes:differences,total_scenes:a.outputs.length});
}
let paths,names,sceneCount;
async function pick(indices){
 await click('[data-step-target="3"]');
 await wait(()=>evaluate(()=>!document.querySelector('#sample-navigator [data-action="pick-clear"]').disabled));
 await click('#sample-navigator [data-action="pick-clear"]');
 for(const index of indices){await wait(()=>evaluate(()=>!document.querySelector('#sample-navigator [data-pick-artwork]').disabled));await evaluate(i=>document.querySelectorAll('#sample-navigator [data-pick-artwork]')[i].click(),index);}
 if(indices.length){await evaluate(i=>document.querySelectorAll('.sample-thumb')[i].click(),indices[0]);await task('preview',s=>s.task.preview_source===paths[indices[0]]);}
}
async function main(){
 const targets=await (await fetch('http://127.0.0.1:9343/json/list')).json();const target=targets.find(t=>t.type==='page'&&t.url===status.url+'/');assert(target);
 ws=new WebSocket(target.webSocketDebuggerUrl);await new Promise(resolve=>ws.addEventListener('open',resolve,{once:true}));
 ws.addEventListener('message',e=>{const m=JSON.parse(e.data);if(!m.id)return;const p=pending.get(m.id);if(!p)return;pending.delete(m.id);m.error?p.reject(Error(m.error.message)):p.resolve(m.result)});
 await wait(()=>evaluate(()=>document.querySelectorAll('.artwork-tile').length===4));
 paths=await evaluate(()=>[...document.querySelectorAll('.artwork-tile')].map(e=>e.dataset.artwork));names=paths.map(p=>path.basename(p));
 sceneCount=(await api('/api/state')).templates[0].scenes.filter(s=>s.mode!=='skip').length;
 assert.equal(await evaluate(()=>document.querySelector('[data-setting="export_scope"]').value),'all');
 const baseline=await exportBatch('default_all',names);
 await pick([0]);await setValue('#scene-scope-fields [data-placement-scope]','selected');
 await setValue('input[type="number"][data-placement="scale"]',78);
 await setValue('input[type="number"][data-placement="offset_y"]',9);
 await wait(()=>evaluate(()=>document.querySelector('.preview-grid')?.dataset.previewCurrent==='true'));
 const shot=await command('Page.captureScreenshot',{format:'png'});fs.writeFileSync(path.join(run,'single-adjustment.png'),Buffer.from(shot.data,'base64'));
 const single=await exportBatch('single_adjust_all',names);
 names.forEach((n,i)=>compare(baseline,single,n,i===0));
 await pick([1,3]);await setValue('#scene-scope-fields [data-placement-scope]','selected');
 await setValue('input[type="number"][data-placement="scale"]',83);
 await setValue('input[type="number"][data-placement="offset_x"]',-7);
 const multi=await exportBatch('multi_adjust_all',names);
 names.forEach((n,i)=>compare(single,multi,n,[1,3].includes(i)));
 await setValue('[data-step-panel="4"] [data-setting="export_scope"]','selected');
 const selected=await exportBatch('selected_only',[names[1],names[3]]);
 [names[1],names[3]].forEach(n=>compare(multi,selected,n,false));
 await setValue('[data-step-panel="4"] [data-setting="export_scope"]','all');
 const allAgain=await exportBatch('all_with_selection',names);
 names.forEach(n=>compare(multi,allAgain,n,false));
 await pick([]);await click('[data-step-target="4"]');await setValue('[data-step-panel="4"] [data-setting="export_scope"]','selected');
 assert(await evaluate(()=>document.querySelector('[data-action="batch"]').disabled));
 fs.writeFileSync(path.join(run,'verification.json'),JSON.stringify({status:'PASS',sceneCount,batches,checks,empty_selection_blocked:true},null,2));
 console.log('PASS: all real-artwork comparisons, exact output inventories, default-all and empty selection guard');ws.close();
}
main().catch(e=>{console.error(e);if(ws)ws.close();process.exitCode=1;});


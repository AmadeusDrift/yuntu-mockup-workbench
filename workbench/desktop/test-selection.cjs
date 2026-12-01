'use strict';
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const status=JSON.parse(fs.readFileSync(path.join(process.argv[2],'desktop-status.json'),'utf8'));
const run=process.argv[3],pending=new Map();let ws,id=0;
async function api(route,body){const r=await fetch(status.url+route,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Workbench':'1'},body:JSON.stringify(body)});const result=await r.json();assert(r.ok,JSON.stringify(result));return result;}
function command(method,params={}){return new Promise((resolve,reject)=>{const key=++id;pending.set(key,{resolve,reject});ws.send(JSON.stringify({id:key,method,params}))});}
async function evaluate(fn,arg){const r=await command('Runtime.evaluate',{expression:`(${fn})(${JSON.stringify(arg)})`,returnByValue:true,awaitPromise:true});assert(!r.exceptionDetails,JSON.stringify(r.exceptionDetails));return r.result.value;}
async function wait(fn){const deadline=Date.now()+30000;while(true){const result=await fn();if(result)return result;assert(Date.now()<deadline,'UI condition timed out');await new Promise(r=>setTimeout(r,150));}}
async function click(selector){await wait(()=>evaluate(sel=>{const el=document.querySelector(sel);return Boolean(el&&!el.disabled)},selector));await evaluate(sel=>document.querySelector(sel).click(),selector);}
async function task(kind,accept=()=>true){return wait(async()=>{const s=await api('/api/state');assert(s.task.status!=='failed',JSON.stringify(s.task));return s.task.kind===kind&&s.task.status==='done'&&(kind!=='preview'||s.task.preview_quality==='full')&&accept(s)?s:false;});}
async function key(name,code){await command('Input.dispatchKeyEvent',{type:'keyDown',key:name,code:name,windowsVirtualKeyCode:code});await command('Input.dispatchKeyEvent',{type:'keyUp',key:name,code:name,windowsVirtualKeyCode:code});}
async function setValue(selector,value){await wait(()=>evaluate(sel=>{const el=document.querySelector(sel);return el&&!el.disabled},selector));await evaluate(({selector,value})=>{const el=document.querySelector(selector);el.value=String(value);el.dispatchEvent(new Event('input',{bubbles:true}));el.dispatchEvent(new Event('change',{bubbles:true}));},{selector,value});}
async function main(){
 const targets=await (await fetch('http://127.0.0.1:9343/json/list')).json();const target=targets.find(t=>t.type==='page'&&t.url===status.url+'/');assert(target);
 ws=new WebSocket(target.webSocketDebuggerUrl);await new Promise(resolve=>ws.addEventListener('open',resolve,{once:true}));
 ws.addEventListener('message',e=>{const m=JSON.parse(e.data);if(!m.id)return;const p=pending.get(m.id);if(!p)return;pending.delete(m.id);m.error?p.reject(Error(m.error.message)):p.resolve(m.result)});
 await wait(()=>evaluate(()=>document.querySelectorAll('.artwork-tile').length===3));
 await click('[data-step-target="3"]');await task('preview');
 const paths=await evaluate(()=>[...document.querySelectorAll('.sample-thumb')].map(e=>e.dataset.sampleArtwork));
 for(const index of [0,1]){
   await wait(()=>evaluate(()=>!document.querySelector('[data-pick-artwork]').disabled));
   await evaluate(i=>document.querySelectorAll('#sample-navigator [data-pick-artwork]')[i].click(),index);
 }
 await setValue('#scene-scope-fields [data-placement-scope]','selected');
 await setValue('input[type="number"][data-placement="scale"]',70);
 await setValue('input[type="number"][data-placement="offset_y"]',10);
 await task('preview',s=>Object.values(s.task.preview_settings.artwork_placements||{}).length===2);
 await evaluate(()=>document.querySelectorAll('.sample-thumb')[2].click());
 await task('preview',s=>s.task.preview_source===paths[2]);
 assert.equal(await evaluate(()=>Number(document.querySelector('[data-placement="scale"]').value)),100);
 await evaluate(()=>document.querySelectorAll('.sample-thumb')[1].click());
 await task('preview',s=>s.task.preview_source===paths[1]);
 assert.equal(await evaluate(()=>Number(document.querySelector('[data-placement="scale"]').value)),70);
 await wait(()=>evaluate(()=>document.querySelector('.preview-grid')?.dataset.previewCurrent==='true'));
 for(const [width,height] of [[1520,960],[1060,700]]){
   await command('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false});
   assert(await evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
   assert(await evaluate(()=>{const strip=document.querySelector('.sample-strip'),thumb=strip.querySelector('.sample-thumb');return thumb.getBoundingClientRect().bottom<=strip.getBoundingClientRect().top+strip.clientHeight;}));
   const shot=await command('Page.captureScreenshot',{format:'png'});fs.writeFileSync(path.join(run,`selection-${width}.png`),Buffer.from(shot.data,'base64'));
 }
 await click('[data-step-target="4"]');
 await click('[data-nas-mode="local"]');
 await setValue('[data-step-panel="4"] [data-setting="export_scope"]','selected');
 await click('[data-action="batch"]');const completed=await task('batch');
 const batch=completed.task.results[0];const checkpoint=JSON.parse(fs.readFileSync(path.join(batch,'运行状态.json'),'utf8'));
 assert.deepEqual(checkpoint.identity.files.map(row=>row[0]),['a.png','b.png']);
 assert.equal(Object.keys(checkpoint.records).length,2);
 assert(Object.values(checkpoint.records).every(row=>row.status==='成功'&&row.outputs.length===3));
 await evaluate(()=>location.reload());await wait(()=>evaluate(()=>!!document.querySelector('[data-step-target="3"]')));
 await click('[data-step-target="3"]');await task('preview');
 assert.equal(await evaluate(()=>Number(document.querySelector('[data-placement="scale"]').value)),70);
 assert.equal(await evaluate(()=>document.querySelectorAll('#sample-navigator [data-pick-artwork]:checked').length),2);
 await click('[data-step-target="1"]');
 await click('[data-select-template="fixture-b"]');
 await click('#batch-scenes summary');
 assert.deepEqual(await evaluate(()=>[...document.querySelectorAll('[data-batch-scene-mode]')].map(el=>el.value)),['all','all']);
 await setValue('[data-batch-scene-mode="fixture"]','custom');
 await setValue('[data-batch-scene-mode="fixture-b"]','custom');
 for(const [id,scene] of [['fixture','1'],['fixture-b','0'],['fixture-b','2']]){
   await click(`[data-batch-scene="${id}"][value="${scene}"]`);
 }
 assert.match(await evaluate(()=>document.querySelector('#workflow-summary').textContent),/预计导出 6 张/);
 await click('[data-step-target="4"]');
 await setValue('[data-output-layout]','flat');
 assert.match(await evaluate(()=>document.querySelector('#naming-example').textContent),/^1\.png、2\.png、3\.png$/);
 await setValue('[data-flat-name-mode]','custom');
 await setValue('[data-flat-name]','{scene:02}_{artwork}_{template}');
 assert.equal(await evaluate(()=>document.querySelector('#naming-example').textContent),'01_印花示例_模板示例.png');
 const previous=(await api('/api/state')).task.task_id;
 await click('[data-action="batch"]');
 const flat=await task('batch',s=>s.task.task_id!==previous);
 assert.equal(flat.task.results.length,1);
 const names=fs.readdirSync(flat.task.results[0]).filter(name=>name.endsWith('.png')).sort();
 assert.deepEqual(names,['01_a_印花拖动缩放测试.png','01_b_印花拖动缩放测试.png','02_a_第二模板.png',
   '02_b_第二模板.png','03_a_印花拖动缩放测试.png','03_b_印花拖动缩放测试.png']);
 await click('[data-step-target="1"]');
 await click('#batch-scenes summary');
 assert.deepEqual(await evaluate(()=>[...document.querySelectorAll('[data-batch-scene-mode]')].map(el=>el.value)),['all','all']);
 fs.writeFileSync(path.join(run,'ui-result.json'),JSON.stringify({selected_positions:true,other_print_unchanged:true,exported:['a.png','b.png'],persisted:true,batch,flat_names:names},null,2));
 ws.close();console.log('PASS: selected placement, saved preferences, per-template scene selection and shared-folder naming');
}
main().catch(e=>{console.error(e);if(ws)ws.close();process.exitCode=1;});

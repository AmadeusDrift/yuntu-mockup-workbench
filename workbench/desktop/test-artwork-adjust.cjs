'use strict';
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const run=process.argv[2],status=JSON.parse(fs.readFileSync(path.join(run,'data','desktop-status.json'),'utf8'));
const pending=new Map(),errors=[];let ws,id=0;
async function api(route,body){const r=await fetch(status.url+route,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Workbench':'1'},body:JSON.stringify(body)});const result=await r.json();assert(r.ok,JSON.stringify(result));return result;}
function command(method,params={}){return new Promise((resolve,reject)=>{const key=++id;pending.set(key,{resolve,reject});ws.send(JSON.stringify({id:key,method,params}));});}
async function evaluate(fn,arg){const r=await command('Runtime.evaluate',{expression:`(${fn})(${JSON.stringify(arg)})`,returnByValue:true,awaitPromise:true});assert(!r.exceptionDetails,JSON.stringify(r.exceptionDetails));return r.result.value;}
async function wait(fn,label){const deadline=Date.now()+45000;while(true){const result=await fn();if(result)return result;assert(Date.now()<deadline,'Timed out: '+label);await new Promise(r=>setTimeout(r,100));}}
async function click(selector){await wait(()=>evaluate(sel=>{const e=document.querySelector(sel);return Boolean(e&&!e.disabled)},selector),selector);await evaluate(sel=>document.querySelector(sel).click(),selector);}
async function set(selector,value){await evaluate(({selector,value})=>{const field=document.querySelector(selector);if(!field)throw Error(selector);field.value=value;field.dispatchEvent(new Event('input',{bubbles:true}));field.dispatchEvent(new Event('change',{bubbles:true}));},{selector,value});}
async function task(kind,previousId){return wait(async()=>{const s=await api('/api/state');assert(s.task.status!=='failed',JSON.stringify(s.task));return s.task.kind===kind&&s.task.status==='done'&&s.task.task_id!==previousId?s:false;},kind);}
async function updatedPreview(){const previousId=(await api('/api/state')).task.task_id;await click('[data-adjust-action="preview"]');const s=await task('adjust_preview',previousId);await wait(()=>evaluate(()=>document.querySelector('.adjust-preview-status')?.textContent==='预览与当前参数一致'),'preview paint');return s.task.adjust_preview;}
async function main(){
  const targets=await (await fetch('http://127.0.0.1:9346/json/list')).json();const target=targets.find(t=>t.type==='page'&&t.url===status.url+'/');assert(target);
  ws=new WebSocket(target.webSocketDebuggerUrl);await new Promise((resolve,reject)=>{ws.addEventListener('open',resolve,{once:true});ws.addEventListener('error',reject,{once:true});});
  ws.addEventListener('message',event=>{const m=JSON.parse(event.data);if(m.method==='Runtime.exceptionThrown')errors.push(m.params.exceptionDetails);if(!m.id)return;const p=pending.get(m.id);if(!p)return;pending.delete(m.id);m.error?p.reject(Error(m.error.message)):p.resolve(m.result);});
  await command('Runtime.enable');
  await wait(()=>evaluate(()=>!!document.querySelector('[data-page="adjust"]')),'module navigation');
  assert.equal((await api('/api/state')).templates.length,0);
  await click('[data-page="adjust"]');
  await set('[data-adjust-pref="input"]',path.join(run,'input'));
  await wait(()=>evaluate(()=>document.querySelectorAll('[data-adjust-source]').length===3),'recursive file list');
  await set('[data-adjust-pref="output"]',path.join(run,'output'));
  let preview=await updatedPreview();assert.deepEqual(preview.cropped_size,[120,200]);assert.deepEqual(preview.output_size,[120,200]);
  await set('[data-adjust-setting="size_mode"]','width');
  await set('[data-adjust-setting="unit"]','cm');
  await set('[data-adjust-setting="width"]','2.54');
  preview=await updatedPreview();assert.deepEqual(preview.output_size,[300,500]);
  await click('[data-adjust-background="dark"]');
  const metrics=[];
  for(const [width,height] of [[1520,960],[1060,700]]){
    await command('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false});
    const metric=await evaluate(()=>({overflow:document.documentElement.scrollWidth>innerWidth,footer:document.querySelector('.adjust-footer').getBoundingClientRect().bottom,buttons:[...document.querySelectorAll('.adjust-footer button')].map(e=>e.getBoundingClientRect().right),images:[...document.querySelectorAll('.adjust-comparison img')].every(e=>e.complete&&e.naturalWidth>0)}));
    assert(!metric.overflow,JSON.stringify(metric));assert(metric.footer<=height+1,JSON.stringify(metric));assert(metric.buttons.every(x=>x<=width));assert(metric.images);
    metrics.push({width,height,...metric});
    const shot=await command('Page.captureScreenshot',{format:'png'});fs.writeFileSync(path.join(run,`adjust-${width}.png`),Buffer.from(shot.data,'base64'));
  }
  await click('[data-adjust-action="export-one"]');const single=(await task('adjust_export')).task.adjust_export;
  await wait(()=>evaluate(()=>!document.querySelector('[data-adjust-setting="size_mode"]').disabled),'export unlock');
  await set('[data-adjust-setting="unit"]','px');
  await set('[data-adjust-setting="size_mode"]','box');
  await set('[data-adjust-setting="width"]','400');await set('[data-adjust-setting="height"]','400');
  preview=await updatedPreview();assert.deepEqual(preview.output_size,[400,400]);
  await click('[data-adjust-action="batch"]');const batchState=await task('adjust_batch');const batch=batchState.task.results[0];
  assert.equal(batchState.history[0].counts.success,3);assert.equal(batchState.history[0].kind,'adjust_batch');
  assert.equal(batchState.preferences.settings.ppi,72);assert.equal(batchState.preferences.settings.width,0);
  await click('[data-page="history"]');await wait(()=>evaluate(()=>document.querySelector('#page-content').textContent.includes('印花调整')),'history entry');
  await click('[data-page="adjust"]');assert.equal(await evaluate(()=>document.querySelector('[data-adjust-setting="width"]').value),'400');
  await evaluate(()=>location.reload());
  await wait(()=>evaluate(()=>!!document.querySelector('[data-page="adjust"]')),'reload navigation');
  await click('[data-page="adjust"]');
  assert.equal(await evaluate(()=>document.querySelector('[data-adjust-setting="width"]').value),'400');
  assert.equal(await evaluate(()=>document.querySelector('[data-adjust-setting="ppi"]').value),'300');
  await set('[data-adjust-pref="preview_source"]',path.join(run,'snowman.png'));
  await set('[data-adjust-setting="width"]','1000');await set('[data-adjust-setting="height"]','1000');
  await click('[data-adjust-action="cutout-preset"]');
  preview=await updatedPreview();assert.deepEqual(preview.output_size,[755,1000]);
  assert.equal(await evaluate(()=>document.querySelector('[data-adjust-setting="trim"]').value),'cutout');
  await click('[data-adjust-background="dark"]');
  const cutoutShot=await command('Page.captureScreenshot',{format:'png'});fs.writeFileSync(path.join(run,'snowman-cutout.png'),Buffer.from(cutoutShot.data,'base64'));
  await click('[data-adjust-action="export-one"]');const cutout=(await task('adjust_export')).task.adjust_export;
  fs.writeFileSync(path.join(run,'cutout-result.json'),JSON.stringify(cutout,null,2));
  assert.deepEqual(errors,[]);
  fs.writeFileSync(path.join(run,'result.json'),JSON.stringify({single,batch,metrics,errors},null,2));
  console.log('PASS: standalone navigation, live settings, physical sizing, transparency preview, exports and settings isolation');
  ws.close();
}
main().catch(error=>{console.error(error);if(ws)ws.close();process.exitCode=1;});

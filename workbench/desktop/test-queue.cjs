// Exercise a shipped desktop with two real PSDs and two prints in the same folder.
'use strict';
const fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict');
const {spawn, execFileSync} = require('node:child_process');
const {createHash} = require('node:crypto');
const {once} = require('node:events');
const {pathToFileURL} = require('node:url');
const root = path.resolve(__dirname, '../..');
const version = require('./package.json').version;
const exe = path.join(root, 'release', '套图工作台-v'+version, '套图工作台.exe');
const run = fs.mkdtempSync(path.join(root,'.analysis-temp','queue-desktop-'));
const profile = path.join(run,'profile'), input = path.join(run,'印花'), output = path.join(run,'成品');
const indexerFile = process.argv.find(arg=>arg.startsWith('--nas-indexer='))?.slice('--nas-indexer='.length);
const share = path.join(run,'share');
for(const dir of ['incoming/成品/Peter','incoming/导出请求','results/按请求']) fs.mkdirSync(path.join(share,dir),{recursive:true});
for(const folder of [profile,input,output])fs.mkdirSync(folder);
const json = file=>JSON.parse(fs.readFileSync(file,'utf8'));
const save = (file,value)=>fs.writeFileSync(file,JSON.stringify(value,null,2));
const hash = file=>createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const work = path.join(root,'workbench','data');
// Preserve nanosecond file fingerprints when writing the isolated Python profile.
const catalog = JSON.parse(fs.readFileSync(path.join(work,'templates.json'),'utf8'),
  (key,value,context)=>key==='mtime'&&typeof value==='number'?JSON.rawJSON(context.source):value);
const available = catalog.filter(t=>fs.existsSync(t.path));
assert(available.length>=2,'The real-PSD acceptance test requires two available library templates');
const templates = [available[0],available[2]||available[1]];
save(path.join(profile,'templates.json'),templates);
for(const t of templates){
  const thumbnails=path.join(work,'thumbs',t.id);
  if(fs.existsSync(thumbnails))fs.cpSync(thumbnails,path.join(profile,'thumbs',t.id),{recursive:true});
}
const files = [path.join(input,'印花1.png'),path.join(input,'印花2.png')];
fs.copyFileSync(path.join(work,'acceptance','test-artwork.png'),files[0]);
const examples=path.join(root,'通用PSD高速套图_正片叠底_2套并行便携版','示例产品图');
fs.copyFileSync(path.join(examples,fs.readdirSync(examples).find(p=>p.endsWith('.png'))),files[1]);
const settings={width:320,height:320,ppi:72,quality:95,format:'png',fit:'auto',input_layout:'flat',
  naming:{folder:'{name}',image:'{scene:02}',start:1}};
save(path.join(profile,'preferences.json'),{input,output,settings,limit:0,preferences_version:3});
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function wait(fn,label,timeout=45000){
  const end=Date.now()+timeout;
  do{const value=await fn();if(value)return value;await sleep(150);}while(Date.now()<end);
  throw Error('Timed out: '+label);
}

async function verify(){
  const log=fs.openSync(path.join(run,'desktop.log'),'w');
  const env={...process.env,WORKBENCH_NAS_ROOT:share};delete env.ELECTRON_RUN_AS_NODE;
  const child=spawn(exe,['--data-dir='+profile,'--remote-debugging-port=0','--quit-on-close'],{env,windowsHide:true,stdio:['ignore',log,log]});
  let ws;
  try{
    const status=await wait(()=>{
      assert.equal(child.exitCode,null,'Desktop exited during startup');
      const p=path.join(profile,'desktop-status.json');return fs.existsSync(p)&&json(p);
    },'desktop service');
    const port=fs.readFileSync(path.join(profile,'DevToolsActivePort'),'utf8').split('\n')[0];
    const api=async()=>{const r=await fetch(status.url+'/api/state');assert(r.ok);return r.json();};
    const target=await wait(async()=>{
      const pages=await(await fetch('http://127.0.0.1:'+port+'/json/list')).json();
      return pages.find(p=>p.type==='page'&&p.url===status.url+'/');
    },'workbench window');
    ws=new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject;});
    let seq=0;const pending=new Map();
    ws.onmessage=e=>{const m=JSON.parse(e.data);if(!pending.has(m.id))return;
      const {resolve,reject}=pending.get(m.id);pending.delete(m.id);m.error?reject(Error(m.error.message)):resolve(m.result);};
    function command(method,params={}){return new Promise((resolve,reject)=>{
      const id=++seq;pending.set(id,{resolve,reject});ws.send(JSON.stringify({id,method,params}));});}
    async function evaluate(fn,arg){
      const r=await command('Runtime.evaluate',{expression:'('+fn+')('+JSON.stringify(arg)+')',returnByValue:true,awaitPromise:true});
      assert(!r.exceptionDetails,JSON.stringify(r.exceptionDetails));return r.result.value;
    }
    function click(selector){return wait(()=>evaluate(sel=>{
      const control=document.querySelector(sel);if(!control||control.disabled||!control.getClientRects().length)return false;
      control.click();return true;
    },selector),'button '+selector);}
    function set(selector,value){return evaluate(([sel,v])=>{
      const el=document.querySelector(sel);el.value=v;
      for(const event of ['input','change'])el.dispatchEvent(new Event(event,{bubbles:true}));
    },[selector,value]);}
    const report={version,templates:templates.map(t=>t.path),viewports:[],exports:[]};
    await click('[data-step-target="2"]');
    await click('[data-step-panel="2"] [data-pick-artwork]');
    await set('[data-step-panel="2"] [data-setting="export_scope"]','selected');
    await click('[data-step-target="4"]');
    if(indexerFile){
      await wait(()=>evaluate(()=>document.querySelector('[data-nas-operator]')?.value==='peter'),'discovered operator');
      assert.equal(await evaluate(()=>document.querySelector('[data-nas-product]').value),path.parse(templates[0].path).name);
      assert.equal(await evaluate(()=>!!document.querySelector('#output-path')),false);
      await click('#advanced-settings summary');
      await click('[data-original-size]');
      assert(await evaluate(()=>document.querySelector('[data-setting=width]').disabled && document.querySelector('[data-setting=height]').disabled));
      await click('[data-original-size]');
      assert.equal(await evaluate(()=>document.querySelector('[data-setting=width]').value),'320');
      await click('[data-layout-choice=flat]');
      assert(await evaluate(()=>!!document.querySelector('[data-naming-mode=folder]') && !!document.querySelector('[data-flat-name-mode]')));
      await click('[data-layout-choice=folders]');
      await set('[data-nas-product]','帆布画');
      await click('[data-nas-tab="links"]');
      await click('[data-example-url]');
      assert.match(await evaluate(()=>document.querySelector('#nas-result-dialog code').textContent),/^https:\/\/images\.example\/asset\/v2\/\w+\.jpg$/);
      await click('[data-nas-close]');
      const shot=await command('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
      fs.writeFileSync(path.join(run,'export-settings.png'),Buffer.from(shot.data,'base64'));
      await click('[data-nas-tab="images"]');
    } else await click('[data-nas-mode="local"]');
    await click('[data-action="enqueue"]');
    await wait(()=>evaluate(()=>document.querySelectorAll('.queue-row[data-status=pending]').length===1),'first job from workbench');
    await set('#queue-template',templates[1].id);
    if(indexerFile){
      assert.equal(await evaluate(()=>document.querySelector('[data-nas-product]').value),path.parse(templates[1].path).name);
      await set('[data-nas-product]','帆布画');
    }
    await click('[data-queue="images"]');
    execFileSync('powershell.exe',['-NoProfile','-ExecutionPolicy','Bypass','-File',path.join(__dirname,'choose-folder-test.ps1'),
      '-OwnerPid',String(child.pid),'-Folder',files[1],'-DialogTitle','选择印花图片'],{windowsHide:true,timeout:20000});
    await click('[data-queue="add"]');
    await wait(()=>evaluate(()=>document.querySelectorAll('.queue-row[data-status=pending]').length===2),'second paired job');
    const initial=(await api()).queue.jobs.map(j=>j.id);
    await click('[data-queue="down"]:not(:disabled)');
    await wait(async()=>(await api()).queue.jobs[0].id===initial[1],'move down');
    await click('[data-queue="up"]:not(:disabled)');
    await wait(async()=>(await api()).queue.jobs[0].id===initial[0],'move back');
    await evaluate(()=>location.reload());
    await click('nav [data-page="queue"]');
    for(const [width,height] of [[1060,700],[1520,960]]){
      await command('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false});
      const bounds=await evaluate(()=>({overflow:document.documentElement.scrollWidth>innerWidth,
        add:document.querySelector('[data-queue=add]').getBoundingClientRect().bottom,
        start:document.querySelector('[data-queue=start]').getBoundingClientRect().bottom}));
      assert(!bounds.overflow&&bounds.add<=height&&bounds.start<=height,JSON.stringify(bounds));
      const shot=await command('Page.captureScreenshot',{format:'png'});
      fs.writeFileSync(path.join(run,'queue-'+width+'.png'),Buffer.from(shot.data,'base64'));
      report.viewports.push({width,height,...bounds});
    }
    await click('[data-queue="start"]');
    const done=await wait(async()=>{
      const state=await api();const failed=state.queue.jobs.find(j=>['failed','partial'].includes(j.status));
      assert(!failed,JSON.stringify(failed));return state.queue.jobs.every(j=>j.status==='done')&&state;
    },'both real PSD exports',240000);
    if(indexerFile){
      const [first,second]=done.queue.jobs;
      assert.equal(second.nas.sourceDirectory,first.nas.sourceDirectory+'-2');
      assert.notEqual(first.nas.exportId,second.nas.exportId);
      assert.deepEqual(done.queue.jobs.map(j=>j.nas.status),['awaiting_result','awaiting_result']);
      await wait(()=>evaluate(()=>document.querySelectorAll('.queue-row[data-status=waiting_excel]').length===2 &&
        [...document.querySelectorAll('.queue-row[data-status=waiting_excel] .queue-status')].every(b=>b.textContent==='等待本批 Excel')),
        'both requests remain under NAS delivery until their workbooks are verified');
      const {createRequestIndexer}=await import(pathToFileURL(path.resolve(indexerFile)).href);
      const engine=await createRequestIndexer({input:path.join(share,'incoming','成品'),requests:path.join(share,'incoming','导出请求'),
        results:path.join(share,'results','按请求'),state:path.join(run,'indexer-state'),publicBase:'https://images.htcerp.app'});
      await engine.scan();
      for(const [i,job] of done.queue.jobs.entries()){
        const id=job.nas.exportId;
        await click('[data-nas-action="result"][data-export-id="'+id+'"]');
        await wait(()=>evaluate(()=>!!document.querySelector('#nas-result-dialog[open] .nas-sheet a[target]')),'verified batch links');
        const view=await evaluate(()=>({path:document.querySelector('.nas-detail-path').textContent,
          urls:[...document.querySelectorAll('#nas-result-dialog .nas-sheet a')].map(a=>a.href),
          workbook:document.querySelector('#nas-result-dialog [data-nas-action="open-workbook"]').dataset.exportId}));
        const receipt=json(path.join(share,'results','按请求','peter',id,'urls.json'));
        assert.equal(view.path,job.nas.sourceDirectory);assert.equal(view.workbook,id);
        assert.deepEqual(view.urls,receipt.items.map(item=>item.url));
        assert(receipt.items.every(item=>item.sku===path.parse(files[i]).name));
        assert(fs.existsSync(path.join(share,'results','按请求','peter',id,receipt.workbook.file)));
        report.exports.push({template:job.templates[0],input:path.basename(files[i]),path:view.path,count:view.urls.length});
        await click('[data-nas-close]');
      }
      await click('nav [data-page="workbench"]');
      await click('[data-step-target="4"]');
      await set('[data-nas-product]','直接导出验收');
      await click('[data-nas-tab="links"]');
      await click('[data-action="batch"]');
      const direct=await wait(async()=>{
        const s=await api();
        assert(s.task.status!=='failed',s.task.error);
        return s.task.nasExportId && !s.task.queue_id && s.task.status==='done' && s.task.nasExportId;
      },'direct NAS export',180000);
      await engine.scan();
      await click('#nas-links [data-nas-action=result][data-export-id="'+direct+'"]');
      const directLinks=await wait(()=>evaluate(()=>document.querySelector('#nas-result-dialog[open] .nas-sheet a')?.href),'direct verified link');
      await click('[data-nas-close]');
      await wait(()=>evaluate(url=>document.querySelector('#nas-links .nas-sheet a')?.href===url,directLinks),'direct link replaces sample');
      assert.equal(await evaluate(()=>document.querySelector('#nas-links [data-example-url]')),null);
      report.direct_verified=true;
      await click('nav [data-page="queue"]');
    }else for(const [i,job] of done.queue.jobs.entries()){
      const dest=job.results[0], saved=json(path.join(dest,'运行状态.json')),name=path.basename(files[i]);
      assert.deepEqual(Object.keys(saved.records),[name]);assert.deepEqual(job.templates,[templates[i].name]);
      const record=saved.records[name];assert.equal(record.status,'成功');assert.equal(record.outputs.length,job.images);
      for(const rel of record.outputs)assert.equal(hash(path.join(dest,rel)),record.sha256[rel]);
      report.exports.push({template:job.templates[0],input:name,path:dest,count:record.outputs.length});
    }
    await wait(()=>evaluate(()=>document.querySelectorAll('.queue-row[data-status=done]').length===2),'completion visible');
    save(path.join(run,'result.json'),report);console.log(JSON.stringify({run,...report}));
    await click('[data-window-action="close"]');
  }finally{
    ws?.close();
    if(child.exitCode===null){
      const exited=once(child,'exit');
      try{execFileSync('powershell.exe',['-NoProfile','-ExecutionPolicy','Bypass','-File',path.join(__dirname,'window-test.ps1'),
        '-OwnerPid',String(child.pid),'-ExpectedExe',exe,'-Action','close'],{windowsHide:true,timeout:10000,stdio:'ignore'});}catch{}
      await Promise.race([exited,sleep(12000)]);
      if(child.exitCode===null)child.kill();
    }
    fs.closeSync(log);
  }
}
verify().catch(error=>{console.error(run,error);process.exitCode=1;});

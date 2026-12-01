'use strict';
// Runs against a candidate package and only writes into a fresh workspace profile.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const net = require('node:net');
const readline = require('node:readline');
const {spawn, execFile} = require('node:child_process');
const {promisify} = require('node:util');

const exec = promisify(execFile);
const args = process.argv.slice(2);
assert(args.length === 2 || args.length === 3, 'Usage: node test-mcp.cjs <candidate folder> <real PSD> [codex.exe]');
const product = path.resolve(args[0]);
const templatePath = path.resolve(args[1]);
const app = path.join(product, 'resources', 'app');
const packageVersion = JSON.parse(fs.readFileSync(path.join(app,'package.json'),'utf8')).version;
const python = path.join(app, 'python', 'runtime', 'python.exe');
const entry = path.join(app, 'workbench', 'mcp_stdio.py');
const root = path.resolve(__dirname, '../..');
const scratch = fs.mkdtempSync(path.join(root, '.analysis-temp', 'native-mcp-'));
const profile = path.join(scratch, '隔离资料');
const hash = file => crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

async function wait(callback, interval=150, timeout=90000) {
  const deadline = Date.now() + timeout;
  for (;;) {
    const value = await callback();
    if (value) return value;
    if (Date.now() >= deadline) throw Error('Timed out: ' + callback.toString().slice(0, 200));
    await sleep(interval);
  }
}

class Client {
  constructor(dataRoot=profile, command=python, invocation=['-I','-B',entry,'--data-root',dataRoot]) {
    this.counter = 0;
    this.pending = new Map();
    this.stderr = '';
    this.process = spawn(command, invocation, {windowsHide:true, stdio:['pipe','pipe','pipe']});
    this.process.stderr.setEncoding('utf8').on('data', data => {this.stderr += data});
    this.process.on('error', error => this.fail(error));
    this.closed = new Promise(resolve => this.process.once('exit', (code) => {
      this.fail(Error(`MCP exited ${code}\n${this.stderr}`));
      resolve(code);
    }));
    readline.createInterface({input:this.process.stdout}).on('line', line => {
      try {
        const message = JSON.parse(line);
        const pending = this.pending.get(message.id);
        if (!pending) return;
        clearTimeout(pending.timer);
        this.pending.delete(message.id);
        if (message.error) pending.reject(Error(JSON.stringify(message.error)));
        else pending.resolve(message.result);
      } catch (error) { this.fail(error); }
    });
  }
  fail(error) {
    for (const pending of this.pending.values()) {
      clearTimeout(pending.timer);
      pending.reject(error);
    }
    this.pending.clear();
  }
  send(message) { this.process.stdin.write(JSON.stringify({jsonrpc:'2.0', ...message}) + '\n'); }
  rpc(method,params={}) {
    return new Promise((resolve,reject) => {
      const id = ++this.counter;
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(Error(`MCP ${method} timed out\n${this.stderr}`));
      },120000);
      this.pending.set(id,{resolve,reject,timer});
      this.send({method,params,id});
    });
  }
  async open() {
    const info=await this.rpc('initialize',{protocolVersion:'2025-11-25',capabilities:{},clientInfo:{name:'workbench-regression',version:'1'}});
    assert.equal(info.serverInfo.name,'taotu-workbench');
    this.send({method:'notifications/initialized'});
    return this.rpc('tools/list');
  }
  async invoke(name, args) {
    const result=await this.rpc('tools/call',{name,arguments:args});
    if (result.isError) throw Error(`${name}: ${JSON.stringify(result.content)}`);
    return result;
  }
  async call(name, args={}) { return (await this.invoke(name,args)).structuredContent; }
  async close() {
    if(!this.process.stdin.destroyed)this.process.stdin.end();
    const timer=setTimeout(()=>this.process.kill(),5000);
    try { return await this.closed; } finally { clearTimeout(timer); }
  }
}

async function freePort() {
  const server=net.createServer();
  await new Promise((resolve,reject)=>server.once('error',reject).listen(0,'127.0.0.1',resolve));
  const port=server.address().port;
  await new Promise(resolve=>server.close(resolve));
  return port;
}

async function closeDesktop(origin, port) {
  const target=await wait(async()=>{
    try {
      const list=await(await fetch(`http://127.0.0.1:${port}/json/list`)).json();
      return list.find(item=>item.type==='page' && item.url===origin+'/');
    } catch {return null;}
  });
  const socket=new WebSocket(target.webSocketDebuggerUrl);
  try {
    await new Promise((resolve,reject)=>{
      socket.addEventListener('open',resolve,{once:true});
      socket.addEventListener('error',reject,{once:true});
    });
    // Closing the actual window can end the debugger before it replies.
    socket.send(JSON.stringify({id:1,method:'Runtime.evaluate',params:{expression:"window.desktop.window.action('close')"}}));
    await sleep(150);
  } finally {socket.close();}
}

async function main() {
  const first=new Client(), concurrent=new Client();
  let desktop, second, isolatedClient;
  const report={profile,scratch,checks:[]};
  try {
    const listed=await Promise.all([first.open(),concurrent.open()]);
    assert(listed[0].tools.some(tool=>tool.name==='plan_batch'));
    report.tool_count=listed[0].tools.length;
    if (args[2]) {
      report.codex_tool_count=await checkCodex(path.resolve(args[2]));
      assert.equal(report.codex_tool_count,report.tool_count);
    }
    const [initial,other]=await Promise.all([first.call('get_capabilities'),concurrent.call('get_capabilities')]);
    assert.equal(initial.instance_id,other.instance_id);
    assert.equal(initial.workbench_version,packageVersion);
    assert.equal(initial.data_root,profile);
    assert.deepEqual(initial.export_modes,{cloud:'边套边传',local:'先套后传'});
    const destinations=await first.call('get_delivery_destinations');
    assert.deepEqual(destinations.modes.map(item=>item.mode),['cloud','local']);
    assert.equal((await first.call('get_preferences')).workbench.export_destination,'cloud');
    await assert.rejects(first.call('save_preferences',{section:'workbench',preferences:{export_destination:'nas'}}),/边套边传.*先套后传/);
    await assert.rejects(first.call('get_delivery_status',{export_id:'legacy',mode:'nas'}),/nas|cloud/);
    report.checks.push('MCP presents the two current delivery modes and rejects NAS submission');
    report.version=initial.workbench_version;
    report.checks.push('simultaneous stdio clients, one headless worker');
    await concurrent.close();

    const before=hash(templatePath);
    const imported=await first.call('import_templates',{paths:[templatePath]});
    assert.equal((await operation(first,imported.task_id)).status,'done');
    const list=await first.call('list_templates');
    const template=await first.call('get_template',{template_id:list.items[0].template_id});
    const active=template.scenes.filter(scene=>scene.mode!=='skip');
    assert(active.some(scene=>scene.mode==='replace'));
    const replacements=path.join(scratch,'测试印花');
    fs.mkdirSync(replacements);
    const files=['箭头.png','圆点.png'].map(name=>path.join(replacements,name));
    await exec(python,['-I','-B','-c',[
      'import sys','sys.path.insert(0,sys.argv[1])','from PIL import Image, ImageDraw',
      'with Image.new("RGBA",(420,560)) as a:',
      ' ImageDraw.Draw(a).polygon([(210,35),(380,245),(280,245),(280,520),(140,520),(140,245),(40,245)], fill="red")',
      ' a.save(sys.argv[2])',
      'with Image.new("RGB",(480,620),"navy") as b:',
      ' ImageDraw.Draw(b).ellipse((50,110,430,490), fill="gold")',' b.save(sys.argv[3])'
    ].join('\n'),path.join(app,'python','vendor'),...files],{windowsHide:true});
    const preview=await first.call('preview_template',{template_id:template.template_id,source:files[0],scene:active[0].id,
      settings:{width:640,height:640,orientation:'original',fit:'contain',offset_y:-6}});
    const previewDone=await operation(first,preview.task_id);
    const picture=await first.invoke('read_preview',{asset:previewDone.preview[0].url});
    assert(picture.content.some(item=>item.type==='image' && item.data.length>1000));
    report.checks.push('real PSD import, scoped placement, MCP image preview');

    const port=await freePort();
    desktop=spawn(path.join(product,'套图工作台.exe'),[`--data-dir=${profile}`,'--start-hidden',`--remote-debugging-port=${port}`],
      {windowsHide:true,stdio:'ignore'});
    const desktopClosed=new Promise(resolve=>desktop.once('exit',resolve));
    const record=await wait(()=>{
      try{return JSON.parse(fs.readFileSync(path.join(profile,'desktop-status.json'),'utf8'));}catch{return null;}
    });
    assert.equal(record.instance_id,initial.instance_id);
    const manifest=path.join(scratch,'本批清单.json');
    const sku=['MCP001','MCP002-A'];
    fs.writeFileSync(manifest,JSON.stringify({
      templates:[{template_id:template.template_id,sha256:template.sha256,
        scenes:active.map((scene,index)=>({scene_id:scene.id,slot:index+1}))}],
      artworks:files.map((file,index)=>({path:file,sha256:hash(file),sku:sku[index],template_id:template.template_id})),
      export:{mode:'local',output:path.join(scratch,'出图'),format:'png',settings:{orientation:'original',fit:'contain'}}
    }));
    const legacyManifest=path.join(scratch,'旧交付模式检查.json');
    const legacy=JSON.parse(fs.readFileSync(manifest,'utf8'));
    legacy.export.mode='nas';
    fs.writeFileSync(legacyManifest,JSON.stringify(legacy));
    await assert.rejects(first.call('plan_batch',{manifest_path:legacyManifest}),/边套边传.*先套后传/);
    const plan=await first.call('plan_batch',{manifest_path:manifest});
    assert.equal(plan.image_count, 2*active.length);
    const filters={plan_id:plan.plan_id,request_id:crypto.randomUUID()};
    const batch=await first.call('submit_batch',filters);
    const guiQueue=await(await fetch(record.url+'/api/state')).json();
    assert(guiQueue.queue.jobs.some(job=>job.id===batch.batch_id));
    await closeDesktop(record.url,port);
    await Promise.race([desktopClosed,wait(()=>desktop.exitCode!==null,100,15000)]);
    await first.close();
    report.checks.push('desktop shares submitted task and closes independently of MCP and backend');

    second=new Client();
    await second.open();
    assert.equal((await second.call('get_capabilities')).instance_id,initial.instance_id);
    assert.equal((await second.call('submit_batch',filters)).batch_id,batch.batch_id);
    const result=await wait(async()=>{
      const item=await second.call('get_batch',{batch_id:batch.batch_id});
      if(['failed','partial','interrupted'].includes(item.status))throw Error(JSON.stringify(item));
      return item.status==='done' && item;
    });
    assert.equal(result.results.length,2*active.length);
    for (const row of result.results) {
      assert(sku.includes(row.sku));
      assert.equal(hash(row.local_path),row.sha256);
      assert.equal(row.scene_id,active[row.slot-1].id);
    }
    assert.equal(new Set(result.results.map(row=>`${row.sku}/${row.slot}`)).size,result.results.length);
    assert.equal(before,hash(templatePath));
    report.batch_id=batch.batch_id;
    report.images=result.results.length;
    report.manifest_path=result.manifest_path;
    report.checks.push('MCP reconnect, idempotent submission, exact SKU + slot + SHA-256 for every image');

    const separate=path.join(scratch,'第二个隔离资料');
    isolatedClient=new Client(separate);
    await isolatedClient.open();
    assert.notEqual((await isolatedClient.call('get_capabilities')).instance_id,initial.instance_id);
    assert.equal((await isolatedClient.call('list_batches')).total,0);
    report.checks.push('independent profile uses separate queue');
  } finally {
    if (desktop && desktop.exitCode===null)desktop.kill();
    await Promise.all([first,concurrent,second,isolatedClient].filter(Boolean).map(client=>client.close()));
    for (const dir of [profile,path.join(scratch,'第二个隔离资料')]) {
      await exec(python,['-I','-B',path.join(app,'workbench','backend_process.py'),'--data-root',dir,'--stop'],{windowsHide:true,timeout:30000});
    }
  }
  fs.writeFileSync(path.join(scratch,'mcp-verification.json'),JSON.stringify(report,null,2));
  console.log(JSON.stringify(report,null,2));
}

async function operation(client,id) {
  return wait(async()=>{
    const result=await client.call('get_operation',{operation_id:id});
    if(result.status==='failed')throw Error(result.error);
    return result.status==='done' && result;
  });
}

async function checkCodex(binary) {
  const name='taotu_candidate_test';
  const configured=new Client(profile,binary,[
    '-c',`mcp_servers.${name}.command=${JSON.stringify(python)}`,
    '-c',`mcp_servers.${name}.args=${JSON.stringify(['-I','-B',entry,'--data-root',profile])}`,
    '-c',`mcp_servers.${name}.startup_timeout_sec=45`,
    'app-server','--listen','stdio://'
  ]);
  try {
    await configured.rpc('initialize',{clientInfo:{name:'taotu-release-check',version:packageVersion}});
    configured.send({method:'initialized'});
    const status=await configured.rpc('mcpServerStatus/list',{serverName:name,detail:'toolsAndAuthOnly'});
    const item=status.data.find(server=>server.name===name);
    assert(item?.tools?.plan_batch,'Codex app-server discovers the plan_batch MCP tool');
    return Object.keys(item.tools).length;
  } finally {await configured.close();}
}

main().catch(error=>{console.error(error);console.error(`Isolated evidence: ${scratch}`);process.exitCode=1;});

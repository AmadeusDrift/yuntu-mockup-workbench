'use strict';
// Run with node workbench/tests/cloud-loopback.cjs "D:/云图工作台".
// The child preload redirects only the two configured QA destinations to this local fixture.
const path=require('node:path'), fs=require('node:fs'), http=require('node:http'), https=require('node:https');
const config=require('../cloud-runtime/server.json');
if(process.env.MOCKUP_QA_PORT){
  const base='http://127.0.0.1:'+Number(process.env.MOCKUP_QA_PORT);
  const fetchLocal=global.fetch;
  global.fetch=(url,opts)=>{
    const u=new URL(url);
    if(u.origin!==config.apiBase)throw Error('Unexpected QA API destination');
    return fetchLocal(base+u.pathname+u.search,opts);
  };
  https.request=(url,opts,cb)=>{
    const u=new URL(url);
    if(u.host!==config.uploadHost)throw Error('Unexpected QA R2 destination');
    const req=http.request(base+'/put'+u.pathname,opts,cb);
    req.on('socket',s=>s.once('connect',()=>s.emit('secureConnect')));
    return req;
  };
}else if(require.main===module){
  main().catch(e=>{console.error(e); process.exitCode=1;});
}

async function main(){
  const assert=require('node:assert/strict');
  const {createRequire}=require('node:module'),{spawn}=require('node:child_process');
  const project=path.resolve(process.argv[2]||'D:/云图工作台'),from=createRequire(path.join(project,'package.json'));
  const {Miniflare,convertV4MiniflareOptions}=from('miniflare');
  const bundle=await from('esbuild').build({entryPoints:[path.join(project,'server/index.ts')],bundle:true,write:false,format:'esm',platform:'browser'});
  const mf=new Miniflare(convertV4MiniflareOptions({modules:true,script:bundle.outputFiles[0].text,
    compatibilityDate:'2026-10-29', d1Databases:['DB'],r2Buckets:['BUCKET'],bindings:{SETUP_TOKEN:'local',
    CONFIG_KEY:'local',OPERATOR_CARD_ENTRY_ENABLED:'true',R2_ENDPOINT:'https://'+config.uploadHost,R2_BUCKET_NAME:'test'}}));
  let server;
  try{
    const db=await mf.getD1Database('DB'),bucket=await mf.getR2Bucket('BUCKET');
    await db.exec(fs.readFileSync(path.join(project,'server/schema.sql'),'utf8').replace(/\n/g,' '));
    let token='';
    async function api(route,body){
      const resp=await mf.dispatchFetch(config.apiBase+'/api/'+route,{method:body?'POST':'GET',headers:{
        Authorization:'Bearer '+token,'Content-Type':'application/json','X-Device-Id':'local-test'},
        body:body?JSON.stringify(body):undefined});
      const data=await resp.json();assert.ok(resp.ok,JSON.stringify(data));return data;
    }
    token=(await api('setup',{setupToken:'local',username:'admin',displayName:'Admin',password:'Password123'})).token;
    const group=(await api('groups',{name:'QA'})).group.id;
    await api('storage',{accessKeyId:'test',secretAccessKey:'test',endpoint:'https://'+config.uploadHost,bucket:'test'});
    await api('users',{username:'alpha',displayName:'QA Alpha',password:'Password123',groupIds:[group],permissions:{upload:true,view:true,export:true}});
    let active=0,peak=0,puts=0;
    server=http.createServer(async(req,res)=>{
      try{
        const chunks=[];for await(const chunk of req)chunks.push(chunk);
        const raw=Buffer.concat(chunks);
        if(req.url.startsWith('/put/test/')){
          active++;peak=Math.max(peak,active);puts++;
          try{
            await new Promise(r=>setTimeout(r,200));
            const digest=req.headers['x-amz-checksum-sha256'];
            await bucket.put(decodeURIComponent(req.url.slice('/put/test/'.length)),raw,{
              httpMetadata:{contentType:req.headers['content-type']},...(digest?{sha256:Buffer.from(digest,'base64')}:{})});
            res.end();
          }finally{active--;}
          return;
        }
        const headers=new Headers();for(const name of ['authorization','content-type','x-device-id'])
          if(req.headers[name])headers.set(name,req.headers[name]);
        const remote=await mf.dispatchFetch(config.apiBase+req.url,{method:req.method,headers,body:raw.length?raw:undefined});
        res.writeHead(remote.status,{'Content-Type':remote.headers.get('Content-Type')||'application/json'});
        res.end(Buffer.from(await remote.arrayBuffer()));
      }catch(error){res.writeHead(500);res.end(String(error));}
    });
    await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
    const child=spawn('python',['-B','-X','utf8',path.join(__dirname,'cloud_loopback.py')],{stdio:'inherit',
      env:{...process.env,MOCKUP_QA_PORT:String(server.address().port),MOCKUP_QA_GROUP:group,MOCKUP_NODE:process.env.MOCKUP_QA_DESKTOP||process.execPath,
        NODE_OPTIONS:'--require "'+__filename.replaceAll('\\','/')+'"'}});
    assert.equal(await new Promise(r=>child.once('exit',r)),0);
    const result=await db.prepare('SELECT m.expectedImages,count(f.id) images,sum(f.status=\'success\') confirmed FROM mockup_tasks m LEFT JOIN files f ON f.taskId=m.taskId GROUP BY m.taskId').all();
    assert.equal(result.results.length,2);
    for(const r of result.results)assert.equal(r.expectedImages,r.confirmed);
    if (!process.env.MOCKUP_QA_LEGACY) {
      const tasks = (await db.prepare('SELECT t.id,t.groupId,t.userId,d.deviceId FROM tasks t JOIN mockup_device_tasks d ON d.taskId=t.id').all()).results;
      assert.equal(tasks.length,2);
      assert.ok(tasks.every(t=>t.groupId==='mockup-carousel' && t.userId==='mockup-psd'));
      assert.equal((await db.prepare("SELECT COUNT(*) n FROM upload_pool_members WHERE userId='mockup-psd'").first()).n,0);
      const enter = device => mf.dispatchFetch(config.apiBase+'/api/mockup-entry',{method:'POST',headers:{
        'X-Device-Id':device,'Content-Type':'application/json'},body:JSON.stringify({deviceId:device,deviceProof:'a'.repeat(64)})});
      assert.equal((await enter(tasks[0].deviceId)).status,403);
      const other = await enter('second-proof-test-device');
      assert.equal(other.status,200);
      const headers={'X-Device-Id':'second-proof-test-device',Authorization:'Bearer '+(await other.json()).token};
      assert.equal((await mf.dispatchFetch(config.apiBase+'/api/tasks/'+tasks[0].id,{headers})).status,403);
      assert.equal((await mf.dispatchFetch(config.apiBase+'/api/tasks',{headers})).status,403);
    }
    assert.ok(peak>=2,'must observe concurrent object uploads');assert.ok(puts<result.results.reduce((n,r)=>n+r.images,0));
    const files=(await db.prepare('SELECT taskId,clientId,packLeaderId,packOffset FROM files ORDER BY taskId,packLeaderId,packOffset').all()).results;
    const members=new Map();
    for(const f of files)if(f.packLeaderId){
      const key=f.taskId+'/'+f.packLeaderId;
      if(!members.has(key))members.set(key,[]);
      members.get(key).push(Number(f.clientId));
    }
    let split;
    for(const [key,ids] of members)for(const fifth of ids){
      if((fifth-1)%7!==4 || !ids.includes(fifth-4) || ids.includes(fifth+1))continue;
      for(const [other,next] of members)if(other!==key && other.split('/')[0]===key.split('/')[0] &&
        next.includes(fifth+1)&&next.includes(fifth+2)&&next.some(i=>Math.floor((i-1)/7)!==Math.floor((fifth-1)/7))){
        split={firstPack:ids,secondPack:next,splitSlots:[5,6,7],fifth};break;
      }
      if(split)break;
    }
    assert.ok(split,'must exercise 5+2 split across physical packs with another product');
    console.log(JSON.stringify({source:'mockup',tasks:result.results,puts,peak,split}));
  }finally{if(server)await new Promise(r=>server.close(r));await mf.dispose();}
}

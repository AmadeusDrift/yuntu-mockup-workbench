'use strict';
// Child of the mockup desktop. The only sources are committed rows in its private render ledger.
const fs = require('node:fs');
const path = require('node:path');
const {createHash} = require('node:crypto');
const {DatabaseSync} = require('node:sqlite');
const {createInterface} = require('node:readline');
const {UploadEngine} = require('../src/upload.ts');
const {openCheckpointDb} = require('./checkpoint-db.cjs');
const {createPackSpool} = require('./pack-spool.cjs');
const {createUploadGate,uploadHeaders,uploadNativeFile} = require('./native-upload.cjs');
const {validateUploadTarget} = require('./security.cjs');
const config = require('../server.json');

let activeEngine, pausing=false;
function toMtimeMs(ns) {
  let sec = ns / 1000000000n, nsec = ns % 1000000000n;
  if (nsec < 0n) { sec -= 1n; nsec += 1000000000n; }
  return Number(sec) * 1000 + Number(nsec) / 1e6;
}
function hashFileSync(filename) {
  const hash = createHash('sha256');
  const fd = fs.openSync(filename, 'r');
  try {
    const buf = Buffer.allocUnsafe(256 * 1024);
    let bytesRead;
    while ((bytesRead = fs.readSync(fd, buf, 0, buf.length, null)) > 0) {
      hash.update(buf.subarray(0, bytesRead));
    }
  } finally {
    fs.closeSync(fd);
  }
  return hash.digest('hex');
}
function hashFileAsync(filename) {
  return new Promise((resolve, reject) => {
    const hash = createHash('sha256');
    const stream = fs.createReadStream(filename);
    stream.on('error', reject);
    stream.on('data', chunk => hash.update(chunk));
    stream.on('end', () => resolve(hash.digest('hex')));
  });
}
function writeJsonDurable(tmpPath, targetPath, payload) {
  const content = Buffer.from(JSON.stringify(payload), 'utf8');
  const fd = fs.openSync(tmpPath, 'w');
  try {
    let offset = 0;
    while (offset < content.length) {
      offset += fs.writeSync(fd, content, offset, content.length - offset);
    }
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
  fs.renameSync(tmpPath, targetPath);
}
async function uploadBatch(root, auth) {
  const batch = JSON.parse(fs.readFileSync(path.join(root,'upload-plan.json'),'utf8'));
  if (batch.owner !== auth.owner || !auth.token || batch.exportId !== path.basename(root)) throw Error('云图批次或账号不符');
  const persistent = Object.hasOwn(batch,'localOutput');
  const images = persistent ? path.resolve(batch.localOutput) : path.join(root,'images');
  if (fs.realpathSync.native(images).toLowerCase()!==images.toLowerCase()) throw Error('本批成品目录已移动');
  const render = new DatabaseSync(path.join(root,'spool.sqlite3'),{readOnly:true,timeout:5000});
  const checkpoint = openCheckpointDb(path.join(root,'cloud.sqlite3'));
  const handles = new Map();
  const gate = createUploadGate();
  let progress;
  const query=render.prepare(`SELECT a.seq,f.number,f.size,f.sha,f.file,CAST(f.modified AS TEXT) modified,
    ${persistent?'s.path':'NULL'} AS localPath FROM cloud_arrivals a JOIN files f ON f.number=a.number
    ${persistent?'JOIN cloud_sources s ON s.number=f.number':''} WHERE a.seq>? ORDER BY a.seq LIMIT 240`);
  const source = async id => {
    const file = handles.get(id);
    if (!file) throw Error('本批缺少已登记成品');
    if (persistent && !file.temporaryPack && (await fs.promises.realpath(file.path)).toLowerCase() !== file.path.toLowerCase())
      throw Error('本批成品路径已改变');
    const st = await fs.promises.lstat(file.path);
    if (!st.isFile() || st.size !== file.size) throw Error('成品发生变化，请检查本批记录');
    if (st.mtimeMs !== file.mtimeMs) {
      if (!file.sha256 || (await hashFileAsync(file.path)) !== file.sha256)
        throw Error('成品发生变化，请检查本批记录');
      const after = await fs.promises.lstat(file.path);
      if (!after.isFile() || after.size !== file.size || after.mtimeMs !== st.mtimeMs)
        throw Error('成品发生变化，请检查本批记录');
      file.mtimeMs = st.mtimeMs;
    }
    return file;
  };
  const spool=createPackSpool({directory:path.join(root,'packs'),handles,source});
  const load=()=>{
    const saved=checkpoint.load(auth.owner);
    // Unsaved members are recovered from the append-only render ledger in identical order.
    if(saved)saved.expectedCount=saved.savedCount;
    return saved;
  };
  let engine, reporter;
  try {
    await spool.initialize();
    global.window={desktop:{
      getConfig:async()=>({...config,deviceId:auth.deviceId}),loadManifest:async()=>load(),
      saveManifestPatch:async patch=>checkpoint.save(patch),
      onUploadProgress:fn=>{progress=fn;}, preparePack:(...args)=>spool.prepare(...args),
      releasePack:key=>spool.release(key), abortUpload:async id=>gate.slots.get(id)?.destroy(),
      upload:async({fileId,url,headers,deadlineAt})=>gate.run(fileId,()=>source(fileId),async(file,slot)=>{
        const target=validateUploadTarget(url,config.uploadHost);
        await uploadNativeFile({file,target,headers:uploadHeaders(file,target,headers),deadlineAt,slot,
          onProgress:(loaded,total)=>progress?.({fileId,loaded,total})});
        if(file.temporaryPack)await spool.release(file.packKey,fileId);
      })
    }};
    const {createCounts}=require('./mockup-progress.cjs');
    let total=0;
    const groups=batch.slots.map((width,index)=>{
      const start=total;
      const counts=createCounts([width],batch.groupArtworks?.[index]??batch.artworks);
      total+=counts.total;
      return {start,end:total,counts};
    });
    if(total!==batch.imageCount)throw Error('本批套图数量与图位设置不一致');
    const confirm=id=>{
      const number=Number(id);
      const group=groups.find(group=>number<=group.end);
      if(!group)throw Error('图片编号超出本批范围');
      group.counts.confirm(number-group.start);
    };
    const report=()=>{
      const groupConfirmed=groups.map(g=>g.counts.snapshot());
      const counts=groupConfirmed.reduce((sum,group)=>{
        for(const key of Object.keys(sum))sum[key]+=group[key];
        return sum;
      },{confirmed:0,completeSets:0,partialSets:0});
      console.log(JSON.stringify({...counts,groupConfirmed,telemetry:engine.state.telemetry||null}));
    };
    engine=new UploadEngine(()=>{},{
      getToken:()=>auth.token,
      onMockupConfirmed:confirm
    });
    activeEngine=engine;
    await engine.bindUser(auth.owner);
    if(pausing)throw Error('上传已暂停');
    engine.setOptions({batchUpload:true,packedUpload:true,notify:false});
    const known=new Map(engine.state.items.map(i=>[i.id,i]));
    for(const item of known.values())if(item.status==='success')confirm(item.id);
    reporter=setInterval(report,750);
    let cursor=0;
    function read(){
      const items=[];
      let records;
      do{
        records=query.all(cursor);
        for(const r of records){
          const id=String(r.number);
          const filename=persistent ? path.resolve(r.localPath) : path.join(images,id+'.jpg');
          if(persistent){
            const relative=path.relative(images,filename);
            if(!relative || relative.split(path.sep)[0]==='..' || path.isAbsolute(relative) ||
               path.extname(filename).toLowerCase()!=='.jpg' || fs.realpathSync.native(filename).toLowerCase()!==filename.toLowerCase())
              throw Error('本批 JPG 不在原保存目录内');
          }
          let st = fs.lstatSync(filename, {bigint: true});
          if (!st.isFile() || st.size !== BigInt(r.size)) throw Error('本批文件已缺失或变化');
          if (st.mtimeNs.toString() !== r.modified) {
            if (hashFileSync(filename) !== r.sha) throw Error('本批成品已被替换');
            const after = fs.lstatSync(filename, {bigint: true});
            if (!after.isFile() || after.size !== BigInt(r.size) || after.mtimeNs !== st.mtimeNs)
              throw Error('本批成品已被替换');
            st = after;
          }
          const existing = known.get(id);
          if (existing && (existing.sha256 !== r.sha || existing.size !== r.size || existing.relativePath !== r.file))
            throw Error('断点记录与套图成品不符');
          handles.set(id, {path: filename, size: r.size, mtimeMs: toMtimeMs(st.mtimeNs), sha256: r.sha, contentType: 'image/jpeg'});
          if(!existing){
            const item={id,nativeId:id,name:path.posix.basename(r.file),relativePath:r.file,size:r.size,
              sha256:r.sha,contentType:'image/jpeg',status:'pending',progress:0};
            known.set(id,item);items.push(item);
          }
          cursor=r.seq;
        }
      }while(records.length===240 && !items.length);
      return {items,sealed:known.size===batch.imageCount && fs.existsSync(path.join(root,'items.json'))};
    }
    await engine.streamMockup(batch.groupId,batch.batchId,batch.product,batch.imageCount,read);
    const rows=engine.state.items.map(i=>({number:Number(i.id),file:i.relativePath,sha256:i.sha256,url:i.url,fileId:i.fileId}));
    for(const row of rows)confirm(row.number);
    report();
    writeJsonDurable(path.join(root, 'urls.tmp'), path.join(root, 'urls.json'), {exportId: batch.exportId, rows});
  }finally{
    clearInterval(reporter);
    await spool.clear();
    render.close();checkpoint.close();
  }
}
module.exports = {toMtimeMs, hashFileSync, hashFileAsync, writeJsonDurable, uploadBatch};
if (require.main === module) {
  const input=createInterface({input:process.stdin});
  input.once('line',line=>{
    input.on('line', command=>{
      if(command==='pause'){pausing=true;void activeEngine?.pause();}
    });
    uploadBatch(path.resolve(process.argv[2]),JSON.parse(line)).then(()=>process.exit(0),err=>{
      const event={error:String(err?.message||err)};
      if(typeof err?.status==='number')event.status=err.status;
      if(typeof err?.kind==='string')event.kind=err.kind;
      if(typeof err?.code==='string')event.code=err.code;
      console.log(JSON.stringify(event));process.exit(1);
    });
  });
  input.on('close',()=>process.exit(2));
}

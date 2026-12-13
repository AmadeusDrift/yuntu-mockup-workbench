const renderLabels = {queued:'等待套图', running:'正在套图', complete:'套图完成', interrupted:'套图已中断', paused:'套图已暂停', stopping:'正在停止套图', failed:'套图失败'};
const uploadLabels = {waiting:'等待上传', running:'上传及确认中', ready:'云图已传齐', paused:'上传已暂停', interrupted:'等待续传', failed:'上传待重试', retrying:'等待自动续传', assembling:'云图已传齐'};
const uploadPhases = {preparing:'正在准备图片包', waiting:'等待上传名额', transferring:'正在传输', confirming:'正在确认图片链接', retrying:'连接异常，正在重试'};
const number = new Intl.NumberFormat('zh-CN');
const clock = new Intl.DateTimeFormat('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
const dateTime = new Intl.DateTimeFormat('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
const speedText=speed=>speed>=1024*1024?(speed/(1024*1024)).toFixed(1)+' MB/s':speed>=1024?(speed/1024).toFixed(1)+' KB/s':Math.round(speed)+' B/s';
const formatCount=n=>Number.isFinite(n)?number.format(n):'—';
const displayed=new WeakMap();
const etaTrackers=new Map();

function formatDuration(seconds){
  const total=Math.max(1,Math.round(seconds));
  if(total<60)return `${total} 秒`;
  const hours=Math.floor(total/3600);
  const minutes=Math.floor((total%3600)/60);
  const secs=total%60;
  if(hours>0)return minutes?`${hours} 小时 ${minutes} 分`:`${hours} 小时`;
  if(minutes>=10||secs===0)return `${minutes} 分钟`;
  return `${minutes} 分 ${secs} 秒`;
}

function estimateEta(trackKey, done, total, active){
  if(!active||!Number.isFinite(total)||total<=0||!Number.isFinite(done)||done>=total){
    etaTrackers.delete(trackKey);
    return null;
  }
  const now=Date.now();
  let entry=etaTrackers.get(trackKey);
  if(!entry||done<entry.lastDone||total!==entry.total){
    entry={firstTime:now,lastTime:now,lastDone:done,total,emaRate:0,samples:0,lastEta:null};
    etaTrackers.set(trackKey,entry);
    return {calculating:true,text:'计算中…'};
  }
  const deltaDone=done-entry.lastDone;
  const deltaSec=(now-entry.lastTime)/1000;
  if(deltaDone>0&&deltaSec>=0.35){
    const instantRate=deltaDone/deltaSec;
    entry.emaRate=entry.emaRate>0?(entry.emaRate*0.72+instantRate*0.28):instantRate;
    entry.lastDone=done;
    entry.lastTime=now;
    entry.samples+=1;
  }else if(deltaSec>18&&entry.emaRate>0){
    // Gently decay stale rate if no progress arrived for a while.
    entry.emaRate*=0.85;
    entry.lastTime=now;
  }
  const elapsed=(now-entry.firstTime)/1000;
  if(done<=0||entry.samples<2||elapsed<1.5||entry.emaRate<=0.0001){
    return {calculating:true,text:'计算中…'};
  }
  const rawEta=(total-done)/entry.emaRate;
  const smoothed=entry.lastEta===null?rawEta:(entry.lastEta*0.6+rawEta*0.4);
  entry.lastEta=smoothed;
  return {calculating:false,text:'约 '+formatDuration(smoothed)};
}

function pruneTrackers(validIds){
  for(const key of etaTrackers.keys()){
    const split=key.lastIndexOf(':');
    const id=split>=0?key.slice(0,split):key;
    if(!validIds.has(id))etaTrackers.delete(key);
  }
}

function templateProgress(job, esc){
  if(!job.templates||job.templates.length<2||!job.groupImageCounts)return '';
  const rows=job.templates.map((template,index)=>{
    const total=job.groupImageCounts[index];
    const confirmed=job.groupConfirmed?.[index];
    return '<tr><th scope="row">'+esc(template)+'</th><td>'+formatCount(job.groupGenerated?.[index])+' / '+formatCount(total)+'</td>'+
      '<td>'+formatCount(confirmed?.confirmed)+' / '+formatCount(total)+'</td>'+
      '<td>'+formatCount(confirmed?.completeSets)+' / '+formatCount(job.groupSetCounts?.[index]??job.groupSetCount)+'</td></tr>';
  });
  return '<div class="transfer-templates"><h3>按模板查看进度</h3><table aria-label="按模板查看进度"><thead><tr><th scope="col">PSD 模板</th>'+
    '<th scope="col">已生成（张）</th><th scope="col">云图已确认（张）</th><th scope="col">已传齐（套）</th></tr></thead><tbody>'+rows.join('')+'</tbody></table></div>';
}

function liveUpload(metrics){
  const routes=(used,limit)=>formatCount(used)+' / '+formatCount(limit)+' 路';
  return '<div class="transfer-live" aria-label="上传实时状态">'+
    '<div><small>实时速度</small><strong>'+speedText(metrics.bytesPerSecond||0)+'</strong></div>'+
    '<div><small>本机线路</small><strong>'+routes(metrics.used,metrics.quota)+'</strong></div>'+
    '<div><small>公司线路</small><strong>'+routes(metrics.globalUsed,metrics.globalLimit)+'</strong></div>'+
    '<p>传输 '+formatCount(metrics.transferring)+' 张 · 确认 '+formatCount(metrics.confirming)+' 张'+
    (metrics.retrying?' · '+formatCount(metrics.retrying)+' 张待重试':'')+' <span>每个图片包占用一路</span></p></div>';
}

function progressView(state, selection, esc) {
  const task=state.task||{};
  const jobs=new Map((state.cloudJobs||[]).slice().sort((a,b)=>b.created-a.created).map(j=>[j.exportId,j]));
  for(const q of state.queue?.jobs||[]){
    if(q.nas||jobs.has(q.cloudId))continue;
    const live=q.id===task.queue_id;
    const local=!q.cloudId;
    jobs.set(q.cloudId||q.id,{exportId:q.cloudId||q.id,product:q.product||q.templates.join('、'),local,created:q.created,
      templates:q.templates,render:q.status==='pending'?'queued':q.status==='done'?'complete':q.status,
      upload:local?'':'waiting',imageCount:q.images,generated:q.status==='done'?q.images:0, confirmed:0,
      output:q.results?.at(-1)||q.output, queueId:q.id, live, message:q.message});
  }
  for(const item of state.history||[]){
    if(!item.task_id||item.nas||item.cloudId||item.queue_id||item.task_id===task.task_id)continue;
    let j=jobs.get(item.task_id);
    if(!j){
      j={exportId:item.task_id,local:true,product:'',names:[],render:'complete',output:item.output,archiveDate:item.created_at};
      jobs.set(item.task_id,j);
    }
    j.names.push(item.name);j.product=j.names.join('、');
    if(!['已完成','done','完成'].includes(item.status)||item.counts?.failed)j.render='interrupted';
  }
  if(task.kind==='batch' && !task.nasExportId && !task.cloudExportId && !task.queue_id && task.outputDirectory){
    jobs.set(task.task_id,{exportId:task.task_id,local:true,live:true,product:'先套后传',
      render:task.status==='done'?'complete':task.status,output:task.results?.at(-1)||task.outputDirectory});
  }
  const uploadQueue=state.cloudUploadQueue||{waitingIds:[]};
  const active=jobs.get(uploadQueue.activeId);
  const rendering=['running','paused','stopping'].includes(task.status)?jobs.get(task.cloudExportId||task.queue_id||task.task_id):null;
  const selected=jobs.get(selection)||rendering||active||jobs.values().next().value;
  const pendingRenders=(state.queue?.jobs||[]).filter(j=>j.status==='pending').map(j=>j.cloudId||j.id);
  const positions=new Map(uploadQueue.waitingIds.map((id,index)=>[id,index+1]));
  const isLive=j=>j.exportId===task.cloudExportId || j.live;
  const renderState=j=>isLive(j)&&['paused','stopping'].includes(task.status)?task.status:j.render;
  const isExcelBlocked=j=>j.upload==='failed'&&j.deliveryStage==='excel';
  const isManifestBlocked=j=>j.upload==='failed'&&j.deliveryStage==='manifest';
  const isExporting=j=>j.upload==='assembling'||isExcelBlocked(j)||isManifestBlocked(j);
  const pendingCount=j=>Math.max(0,(j.generated||0)-(j.confirmed||0));
  const stamp=j=>j.created?dateTime.format(j.created*1000):j.archiveDate||'';
  const canStart=j=>j.upload==='waiting'&&j.generated&&['running','complete'].includes(j.render)&&j!==active&&!positions.has(j.exportId);
  pruneTrackers(new Set(jobs.keys()));
  const uploadLabel=j=>{
    if(positions.has(j.exportId))return '上传队列第 '+positions.get(j.exportId)+' 位';
    if(isExporting(j))return '云图已传齐';
    if(j===active&&j.upload==='waiting')return '正在连接云图';
    if(canStart(j))return '待启动上传';
    if(j.upload==='running'&&!pendingCount(j)&&j.render==='running')return '等待下一套成品';
    if(j.upload==='running'&&j.telemetryStale)return '实时状态暂未更新';
    if(j.upload==='running'&&j.telemetry)return uploadPhases[j.telemetry.phase]||uploadLabels.running;
    if(j.upload==='waiting'&&!j.generated)return '等待成品';
    return uploadLabels[j.upload]||'等待上传';
  };
  const label=j=>{
    if(j.render==='queued')return pendingRenders.includes(j.exportId)?'等待套图 · 第 '+(pendingRenders.indexOf(j.exportId)+1)+' 位':'准备套图';
    if(j.local||['queued','interrupted'].includes(j.render))return renderLabels[renderState(j)]||'等待套图';
    if(j.upload==='ready')return j.skipExcelExport?'图链已就绪':'Excel 已就绪';
    if(isManifestBlocked(j))return '结果清单写入失败 · 待重试';
    if(isExcelBlocked(j))return /占用/.test(j.message||'')?'Excel 被占用 · 待重试':'Excel 待重新生成';
    if(isExporting(j))return j.skipExcelExport?'正在校验图链':'正在生成 Excel';
    if(j.upload==='waiting'&&!j.generated&&j.render==='running')return renderLabels[renderState(j)];
    return uploadLabel(j);
  };
  const btn=(action,title,primary=false)=>'<button'+(primary?' class="primary"':'')+' data-transfer-action="'+action+'" data-id="'+esc(selected.exportId)+'">'+title+'</button>';
  function buildNotice(j, context, draining){
    const rState=renderState(j);
    if(isManifestBlocked(j)){
      return {
        tone:'warning',
        title:'结果清单写入失败，可一键重试',
        body:j.message||'批次结果清单 results.json 写入失败，请解除文件占用后点击「重试写入清单」，已上传的云图无需重新传输。'
      };
    }
    if(isExcelBlocked(j)){
      const locked=/占用/.test(j.message||'');
      return {
        tone:'warning',
        title:locked?'Excel 文件被占用，可一键重试':'Excel 生成未完成，可一键重试',
        body:j.message||'目标表格可能正被 WPS / Excel 打开，请关闭后点击「仅重新生成表格」，已上传的云图无需重新传输。'
      };
    }
    if(j.upload==='retrying'){
      const attempt=j.retryAttempt?`第 ${j.retryAttempt} 次自动重连`:'自动重连中';
      let timing='';
      const retryTs=Number(j.retryAt);
      if(Number.isFinite(retryTs)&&retryTs>0){
        const remain=Math.max(0,Math.ceil(retryTs-Date.now()/1000));
        timing=remain>0?`约 ${formatDuration(remain)}后自动续传（${clock.format(retryTs*1000)}）`:'即将自动续传…';
      }
      return {
        tone:'warning',
        title:[attempt,timing].filter(Boolean).join(' · '),
        body:j.message||'网络连接波动，系统正在等待自动续传，无需重新生成套图。'
      };
    }
    if(j.upload==='failed'||['failed','interrupted'].includes(rState)){
      return {
        tone:'danger',
        title:rState==='failed'?'套图处理失败':rState==='interrupted'?'任务已中断':'上传失败',
        body:j.message||'处理未能完成，请查看原因后重试。'
      };
    }
    if(j.upload==='ready'||(j.local&&rState==='complete')){
      return {
        tone:'ready',
        title:j.upload==='ready'?(j.skipExcelExport?'本批已就绪（已跳过 Excel）':'本批已就绪，可直接打开 Excel'):'本批套图已完成',
        body:j.message||(j.upload==='ready'?'全部图片已传齐并完成云图校验。':'全部图片已导出至本地输出目录。')
      };
    }
    const infoBody=j.message||context||(draining?'正在保存上传断点，保存完成后可继续。':j.upload==='assembling'?(j.skipExcelExport?'云图已全部确认，正在校验最终图链回执。':'云图已全部确认，正在生成最终 Excel 链接表。'):'');
    if(infoBody){
      return {
        tone:'info',
        title:draining?'正在暂停上传':j.upload==='assembling'?(j.skipExcelExport?'正在校验图链':'正在生成 Excel'):rState==='queued'?'排队等待中':rState==='paused'?'任务已暂停':'进度提示',
        body:infoBody
      };
    }
    return null;
  }
  function detail(j){
    if(!j)return {header:'',body:'<p class="transfer-empty">提交导出后，可在这里查看套图、上传和 Excel 交付进度。</p>',actions:''};
    const bar=(name,stage,count,total,unit,eta=null)=>{
      const meta=[stage?esc(stage):'',eta?`<span class="transfer-eta${eta.calculating?' is-calculating':''}">预计剩余：${esc(eta.text)}</span>`:''].filter(Boolean).join(' · ');
      return '<div class="transfer-meter"><div><b>'+name+'</b><span>'+formatCount(count)+' / '+formatCount(total)+' '+unit+'</span></div><progress aria-label="'+name+'" value="'+esc(count||0)+'" max="'+esc(total||1)+'"></progress>'+(meta?'<p>'+meta+'</p>':'')+'</div>';
    };
    const position=positions.get(j.exportId);
    const draining=j===active&&j.upload==='paused';
    const rState=renderState(j);
    let actions='', context='';
    if(j.render==='queued'){
      context=state.queue?.running?'轮到本批时自动开始套图。':'队列已暂停，可在任务队列中开始。';
      actions='<button data-page="queue">查看任务队列</button>';
    }else if(!j.local){
      if(position){
        context=active?'当前批结束或暂停后，本批按队列顺序自动开始。':'本批将按队列顺序自动开始。';
        if(position>1)actions+=btn('prioritize','排到上传队首',true);
        if(active)actions+='<button'+(position===1?' class="primary"':'')+' data-transfer-id="'+esc(active.exportId)+'">查看当前批</button>';
        actions+=btn('pause','暂缓本批');
      }else if(canStart(j))actions+=btn('start','开始上传',true);
      if(j.upload==='ready'&&!j.skipExcelExport)actions+=btn('open','打开本批 Excel',true);
      if(draining)context='正在保存上传断点，保存完成后可继续。';
      if(!draining&&['paused','interrupted','failed','retrying'].includes(j.upload))actions+=btn('retry',
        j.render==='interrupted'?'继续套图和上传':isManifestBlocked(j)?'重试写入清单':isExcelBlocked(j)?'仅重新生成表格':isExporting(j)?'重试生成 Excel':j.upload==='retrying'?'立即重试':'继续上传',true);
      if(!position&&(j===active&&['running','waiting'].includes(j.upload)||j.upload==='retrying'))actions+=btn('pause','暂停上传');
      for(const path of (j.resultDirectories||[]))actions+='<button data-result-path="'+esc(path)+'">打开成品目录 · '+esc(path.split(/[\\/]/).at(-1))+'</button>';
    }else if(j.render==='complete')actions+='<button data-result-path="'+esc(j.output)+'">打开输出文件夹</button>';
    if(j===rendering&&['running','paused'].includes(task.status))actions+=btn(task.status==='paused'?'resume-render':'pause-render',task.status==='paused'?'继续套图':'暂停套图');
    const renderLabel=renderLabels[rState]||'等待套图';
    const pending=pendingCount(j);
    const delivery=isManifestBlocked(j)?'结果清单写入失败，等待重试':j.skipExcelExport
      ?(j.upload==='ready'?'已跳过 Excel（图链回执已就绪）':j.upload==='assembling'?'正在校验图链回执':'已配置跳过生成 Excel')
      :(j.upload==='ready'?'Excel 已就绪':j.upload==='assembling'?'正在生成 Excel':isExcelBlocked(j)?'表格被占用，等待重新生成':isExporting(j)?'出表待重试':'云图确认全部图片后自动生成');
    const output=(j.upload==='ready'&&j.workbookPath)||j.output||[j.operatorId,j.groupLabel,j.archiveDate].filter(Boolean).join(' · ');
    const renderEta=estimateEta(j.exportId+':render',j.local&&j.live?task.progress||0:j.generated||0,j.local&&j.live?task.total||0:j.imageCount||0,rState==='running');
    const uploadEta=estimateEta(j.exportId+':upload',j.confirmed||0,j.imageCount||0,!j.local&&j.upload==='running');
    const notice=buildNotice(j,context,draining);
    const noticeHtml=notice?`<div class="transfer-notice" data-notice-tone="${notice.tone}" role="${notice.tone==='danger'?'alert':'status'}"><div class="transfer-notice-head"><span class="transfer-notice-dot" aria-hidden="true"></span><b>${esc(notice.title)}</b></div>${notice.body?'<p>'+esc(notice.body)+'</p>':''}</div>`:'';
    const header='<div><h2 tabindex="-1" data-transfer-heading>'+esc(j.product)+'</h2>'+
      (output?'<p class="transfer-path" title="'+esc(output)+'">'+esc(output)+'</p>':'')+'</div>'+
      (stamp(j)?'<small class="transfer-ref">'+esc(stamp(j))+'</small>':'');
    const body=
      (j.render==='queued'?'<p>'+esc(label(j))+'</p>':j.local?(j.live?bar('套图进度',renderLabel,task.progress||0,task.total||0,'套',renderEta):'<p>'+esc(renderLabel)+'</p>'):
        '<div class="transfer-overview"><div><small>上传状态</small><strong>'+esc(draining?'正在暂停':label(j))+'</strong></div>'+
        '<div><small>已生成待确认</small><strong>'+number.format(pending)+' <small>张</small></strong></div>'+
        '<div><small>整套已传齐</small><strong>'+number.format(j.completeSets||0)+' / '+number.format(j.setCount||0)+' <small>套</small></strong></div></div>'+
        bar('本机已生成',renderLabel,j.generated,j.imageCount,'张',renderEta)+
        bar('云图已确认',j.partialSets?number.format(j.partialSets)+' 套部分传齐':'',j.confirmed,j.imageCount,'张',uploadEta)+
        (j.upload==='running'&&j.telemetry?liveUpload(j.telemetry):'')+templateProgress(j,esc)+
        '<div class="transfer-delivery"><b>Excel 交付</b><span>'+esc(delivery)+'</span></div>')+
      noticeHtml;
    return {header,body,actions};
  }
  const row=j=>{
    let count='';
    if(!j.local&&j.imageCount){
      const total=formatCount(j.imageCount);
      count=j.confirmed===j.imageCount?total+' 张已确认'
        :'生成 '+formatCount(j.generated)+' / '+total+' · 确认 '+formatCount(j.confirmed)+' / '+total;
    }
    const tone=isExcelBlocked(j)||isManifestBlocked(j)||j.upload==='retrying'?'warning'
      :j.upload==='failed'||['failed','interrupted'].includes(j.render)?'attention'
      :j.upload==='ready'||(j.local&&j.render==='complete')?'ready'
      :j===active||j===rendering?'live':'normal';
    return {id:j.exportId,name:j.product,status:label(j),stamp:stamp(j),count,tone,selected:j===selected};
  };
  const waiting=uploadQueue.waitingIds.map(id=>jobs.get(id)).filter(Boolean);
  const others=[...jobs.values()].filter(j=>j!==active&&!positions.has(j.exportId));
  const group=(title,items)=>({title,rows:items.map(row)});
  const option=j=>{
    const roles=[j===rendering?'当前套图':'',j===active?'当前上传':''].filter(Boolean);
    const text=[j.product,...roles,stamp(j)||j.exportId.slice(-8)].filter(Boolean).join(' · ');
    return '<option value="'+esc(j.exportId)+'">'+esc(text)+'</option>';
  };
  return {
    selectedId:selected?.exportId||'',
    options:[...jobs.values()].map(option).join('')||'<option value="">暂无导出批次</option>',
    detail:detail(selected),
    groups:[group('当前上传',active?[active]:[]),group('等待上传 · '+waiting.length+' 批',waiting),
      group(active||waiting.length?'其他批次':'批次记录',others)]
  };
}

function renderRow(row,esc){
  return '<button type="button" class="transfer-row" title="'+esc(row.name)+'" data-transfer-id="'+esc(row.id)+
    '" aria-pressed="'+row.selected+'" data-tone="'+row.tone+'"><strong>'+esc(row.name)+'</strong>'+
    '<small class="transfer-row-meta"><b>'+esc(row.status)+'</b><span>'+esc(row.stamp)+'</span></small>'+
    '<span class="transfer-row-count"'+(row.count?'':' hidden')+'>'+esc(row.count)+'</span></button>';
}

function sameRow(row,other){
  return other&&row.id===other.id&&row.name===other.name&&row.status===other.status&&row.stamp===other.stamp&&
    row.count===other.count&&row.tone===other.tone&&row.selected===other.selected;
}

function refreshGroup(section,next,previous,esc){
  const heading=section.firstElementChild, list=section.lastElementChild;
  if(next.title!==previous.title)heading.textContent=next.title;
  if(next.rows.length===previous.rows.length&&next.rows.every((row,index)=>sameRow(row,previous.rows[index])))return;
  section.hidden=next.rows.length===0;
  const oldRows=new Map(previous.rows.map((row,index)=>[row.id,{row,button:list.children[index]}]));
  let cursor=list.firstElementChild;
  for(const row of next.rows){
    const entry=oldRows.get(row.id);
    let button=entry?.button;
    if(!button){
      const fragment=section.ownerDocument.createElement('template');
      fragment.innerHTML=renderRow(row,esc);
      button=fragment.content.firstElementChild;
    }else if(!sameRow(row,entry.row)){
      if(row.name!==entry.row.name){button.title=row.name;button.firstElementChild.textContent=row.name;}
      if(row.status!==entry.row.status)button.querySelector('.transfer-row-meta b').textContent=row.status;
      if(row.stamp!==entry.row.stamp)button.querySelector('.transfer-row-meta span').textContent=row.stamp;
      if(row.count!==entry.row.count){
        button.lastElementChild.textContent=row.count;
        button.lastElementChild.hidden=!row.count;
      }
      if(row.tone!==entry.row.tone)button.dataset.tone=row.tone;
      if(row.selected!==entry.row.selected)button.setAttribute('aria-pressed',String(row.selected));
    }
    if(button!==cursor)list.insertBefore(button,cursor);
    cursor=button.nextElementSibling;
    oldRows.delete(row.id);
  }
  for(const {button} of oldRows.values())button.remove();
}

export function updateExportProgress(host,state,selection,esc){
  const next=progressView(state,selection,esc), previous=displayed.get(host);
  const empty=!next.selectedId;
  if(!previous||!host.querySelector('.transfer-page')){
    const groups=next.groups.map(group=>'<section class="transfer-group"'+(group.rows.length?'':' hidden')+
      '><h3>'+esc(group.title)+'</h3><div>'+group.rows.map(row=>renderRow(row,esc)).join('')+'</div></section>').join('');
    host.innerHTML='<section class="transfer-page"><div class="transfer-title"><h1 tabindex="-1">导出进度</h1><button data-page="draft">配置下一批</button></div>'+
      '<label class="transfer-picker"><span>查看批次</span><select data-transfer-select aria-label="查看批次">'+next.options+'</select></label>'+
      '<div class="transfer-grid"><article class="card transfer-detail"><header'+(next.detail.header?'':' hidden')+'>'+next.detail.header+
      '</header><div class="transfer-content">'+next.detail.body+'</div><footer'+(next.detail.actions?'':' hidden')+'>'+next.detail.actions+
      '</footer></article><aside class="card" aria-labelledby="transfer-queue-title"'+(empty?' hidden':'')+
      '><h2 id="transfer-queue-title">批次队列</h2>'+groups+'</aside></div></section>';
  }else{
    const focus=host.contains(host.ownerDocument.activeElement)?host.ownerDocument.activeElement:null;
    const aside=host.querySelector('.transfer-grid aside');
    if(aside.hidden!==empty)aside.hidden=empty;
    const groups=aside.querySelectorAll('.transfer-group');
    next.groups.forEach((group,index)=>refreshGroup(groups[index],group,previous.groups[index],esc));
    const detail=host.querySelector('.transfer-detail');
    for(const [key,selector] of [['header','header'],['body','.transfer-content'],['actions','footer']]){
      if(next.detail[key]===previous.detail[key])continue;
      const region=detail.querySelector(selector);
      region.innerHTML=next.detail[key];
      region.hidden=!next.detail[key];
    }
    const picker=host.querySelector('[data-transfer-select]');
    if(next.options!==previous.options)picker.innerHTML=next.options;
    if(focus&&!host.contains(host.ownerDocument.activeElement)){
      const matchingRow=focus.matches('.transfer-row')&&[...aside.querySelectorAll('.transfer-row')]
        .find(row=>row.dataset.transferId===focus.dataset.transferId);
      (focus.isConnected?focus:matchingRow||detail.querySelector('[data-transfer-heading]'))?.focus({preventScroll:true});
    }
  }
  const picker=host.querySelector('[data-transfer-select]');
  if(picker){
    if(picker.value!==next.selectedId)picker.value=next.selectedId;
    if(picker.disabled!==empty)picker.disabled=empty;
  }
  displayed.set(host,next);
}

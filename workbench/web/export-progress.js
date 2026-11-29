const renderLabels = {queued:'等待套图', running:'正在套图', complete:'套图完成', interrupted:'套图已中断'};
const uploadLabels = {waiting:'等待上传', running:'云图上传中', ready:'Excel 已就绪', paused:'上传已暂停', interrupted:'等待续传', failed:'上传待重试'};

export function exportProgress(state, selection, esc) {
  const task=state.task||{};
  const jobs=new Map((state.cloudJobs||[]).slice().sort((a,b)=>b.created-a.created).map(j=>[j.exportId,j]));
  for(const q of state.queue?.jobs||[]){
    if(q.nas||jobs.has(q.cloudId))continue;
    const live=q.id===task.queue_id;
    const local=!q.cloudId;
    jobs.set(q.cloudId||q.id,{exportId:q.cloudId||q.id,product:q.templates.join('、'),local,
      templates:q.templates,render:q.status==='pending'?'queued':q.status==='done'?'complete':q.status,
      upload:local?'':'waiting',imageCount:q.images,generated:q.status==='done'?q.images:0, confirmed:0,
      output:q.results.at(-1)||q.output, queueId:q.id, live, message:q.message});
  }
  if(task.kind==='batch' && !task.nasExportId && !task.cloudExportId && !task.queue_id && task.outputDirectory){
    jobs.set(task.task_id,{exportId:task.task_id,local:true,live:true,product:'先套后传',
      render:task.status==='done'?'complete':task.status,output:task.results?.at(-1)||task.outputDirectory});
  }
  const selected=jobs.get(selection)||jobs.get(task.cloudExportId||task.queue_id||task.task_id)||jobs.values().next().value;
  const label=j=>j.local?(renderLabels[j.render]||({done:'完成',paused:'已暂停',failed:'处理失败'}[j.render])||j.render)
    :j.render==='queued'||j.render==='interrupted'?renderLabels[j.render]:j.upload==='ready'||j.render==='complete'||['failed','paused'].includes(j.upload)?uploadLabels[j.upload]||'等待上传':'正在套图';
  const btn=(action,title)=>'<button data-transfer-action="'+action+'" data-id="'+esc(selected.exportId)+'">'+title+'</button>';
  function detail(j){
    if(!j)return '<p>开始批量导出后可在这里查看进度。</p>';
    const bar=(name,count,total,unit)=>'<div class="transfer-meter"><div><b>'+name+'</b><span>'+esc(count)+' / '+esc(total)+' '+unit+'</span></div><progress aria-label="'+name+'" value="'+esc(count)+'" max="'+esc(total||1)+'"></progress></div>';
    const isRender=j.exportId===task.cloudExportId || j.live;
    let actions='';
    if(!j.local){
      for(const path of (j.resultDirectories||[]))actions+='<button data-result-path="'+esc(path)+'">打开成品目录 · '+esc(path.split(/[\\/]/).at(-2))+'</button>';
      if(j.upload==='ready')actions+=btn('open','打开本批 Excel');
      if(['paused','interrupted','failed'].includes(j.upload))actions+=btn('retry','继续本批');
      if(j.render!=='queued'&&['running','waiting'].includes(j.upload))actions+=btn('pause','暂停上传');
    }else if(j.render==='complete')actions+='<button data-result-path="'+esc(j.output)+'">打开输出文件夹</button>';
    if(isRender&&['running','paused'].includes(task.status))actions+=btn(task.status==='paused'?'resume-render':'pause-render',task.status==='paused'?'继续套图':'暂停套图');
    return '<header><div><h2>'+esc(j.product)+'</h2><p>'+esc(j.workbookPath||j.output||[j.operatorId,j.groupLabel,j.archiveDate].filter(Boolean).join(' · '))+'</p></div><b>'+esc(label(j))+'</b></header>'+
      (j.local?(j.live?bar('套图进度',task.progress||0,task.total||0,'套'):''):bar('本机已生成',j.generated,j.imageCount,'张')+bar('云图已确认',j.confirmed,j.imageCount,'张')+(j.setCount?'<p>已传齐 '+j.completeSets+' / '+j.setCount+' 套'+(j.partialSets?' · '+j.partialSets+' 套已传部分图片':'')+'</p>':''))+
      (j.message?'<p role="status">'+esc(j.message)+'</p>':'')+'<footer>'+actions+'</footer>';
  }
  return '<section class="transfer-page"><div class="transfer-title"><h1>导出进度</h1><button data-page="workbench">配置下一批</button></div><div class="transfer-grid"><aside class="card"><h2>批次</h2>'+
    [...jobs.values()].map(j=>'<button class="transfer-row" data-transfer-id="'+esc(j.exportId)+'" aria-pressed="'+(j===selected)+'"><strong>'+esc(j.product)+'</strong><small>'+esc(label(j))+'</small></button>').join('')+
    '</aside><article class="card transfer-detail">'+detail(selected)+'</article></div></section>';
}

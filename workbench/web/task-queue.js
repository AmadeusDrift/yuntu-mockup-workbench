import {splitNotice} from './nas-export.js';

const statusText = {pending:'等待中', running:'运行中', done:'已完成', partial:'部分失败',
  failed:'失败', stopped:'已停止', interrupted:'已中断', uploading:'本机已出图', delivery_stopped:'交付待继续',
  waiting_excel:'等待本批 Excel', delivery_error:'交付需核对'};

export function queueDisplayStatus(job) {
  if (job.status !== 'done' || !job.nas) return job.status;
  if (['awaiting_result','waiting_for_images','read_error'].includes(job.nas.status)) return 'waiting_excel';
  if (['batch_mismatch','invalid_request','request_conflict','verification_failed'].includes(job.nas.status)) return 'delivery_error';
  return job.status;
}
const filename = path => String(path).split(/[\\/]/).filter(Boolean).pop() || path;

export function preflightMarkup(report, esc) {
  if (!report) return '';
  const {counts, issues, errorCount, warningCount} = report;
  const heading = errorCount ? `预检发现 ${errorCount} 个问题` : warningCount ? '预检完成，有待核对项' : '预检通过';
  const line = (item) => `<li><b>${item.severity === 'error' ? '需修复' : '需核对'} · ${esc(item.subject)}</b>　${esc(item.message)} ${esc(item.action)}</li>`;
  return `<div class="notice batch-preflight-report ${errorCount || warningCount ? 'warning' : ''}"><strong>${heading}</strong>
    <p>${counts.templates} 个模板 · ${counts.artworks} 张印花 · 预计导出 ${counts.images} 张图片</p>
    ${issues.length ? `<ul class="warning-list">${issues.slice(0,4).map(line).join('')}</ul>` : ''}
    ${issues.length>4 ? `<details><summary>查看其余 ${issues.length-4} 条</summary><ul class="warning-list">${issues.slice(4).map(line).join('')}</ul></details>` : ''}
    ${errorCount + warningCount > issues.length ? `<small>已列出前 ${issues.length} 条。</small>` : ''}</div>`;
}

export function createTaskQueue({state, current, locked, request, choose, refresh, notify, escapeHTML:esc, icon, nasExport, renderPage, showProgress, batchDeletion}) {
  const draft = {template:null, input:'', files:[], output:null};
  let busy = false, error = '', signature = '', lastRequest = null;
  let checked = null;
  const queue = () => state().queue || {running:false, jobs:[]};
  const el = id => document.getElementById(id);
  const waiting = () => queue().jobs.filter(job => job.status === 'pending');
  const chosenOutput = () => draft.output ?? current().output;
  const templateId = () => draft.template ?? (current().id || '');
  const templatesForDraft = () => state().templates.filter(template=>template.id===templateId());

  function batchBody() {
    const settings=structuredClone(current().settings);
    settings.selected_artworks=[...draft.files];
    settings.export_scope=draft.files.length?'selected':'all';
    if(draft.files.length)settings.input_exclude=[];
    const destination=nasExport.selection('queue',templatesForDraft());
    return {ids:templateId()?[templateId()]:[],input:draft.input.trim(),settings,limit:0,output:chosenOutput().trim(),...destination};
  }

  async function enqueue(body) {
    const key = JSON.stringify(body);
    if (lastRequest?.key !== key) lastRequest = {key, id:crypto.randomUUID()};
    const job=await request('/api/queue/add', {...body, request_id:lastRequest.id});
    lastRequest = null;
    return job;
  }

  function render() {
    signature = '';
    const templates = state().templates;
    const settings = current().settings;
    const size = settings.width ? `${settings.width} × ${settings.height} px` : 'PSD 原尺寸';
    return `<div class="queue-page">
      <div class="page-heading"><div><h1>任务队列</h1><p>每组单独指定 PSD 和印花，按列表顺序连续导出。</p></div></div>
      <div class="queue-layout"><section class="queue-composer" aria-labelledby="queue-compose-title">
        <header><h2 id="queue-compose-title">添加一组配对</h2></header>
        <form id="queue-form" class="v15-form">
          <div class="queue-field"><div class="queue-field-label"><label for="queue-template">PSD 模板</label><button type="button" class="text" data-action="import" data-edit>导入 PSD</button></div>
            <select id="queue-template" data-queue-field="template"><option value="">选择模板</option>
              ${templates.map(t=>`<option value="${esc(t.id)}" ${t.id===templateId()?'selected':''}>${esc(t.name)}</option>`).join('')}</select>
          </div>
          <div class="queue-field"><label for="queue-input">配套印花</label>
            <input id="queue-input" data-queue-field="input" placeholder="选择图片或填写印花文件夹">
            <div class="queue-source-actions"><button type="button" data-queue="images">${icon('image')} 选择图片</button><button type="button" data-queue="folder">${icon('folder')} 选文件夹</button></div></div>
          <div class="queue-destination">${nasExport.controls('queue',templatesForDraft(),`<div class="queue-field"><label for="queue-output">输出文件夹</label><div class="queue-path">
            <input id="queue-output" data-queue-field="output" value="${esc(chosenOutput())}" placeholder="选择保存位置">
            <button type="button" data-queue="output">浏览</button></div></div>`)}</div>
          <div class="queue-prefs"><span>${nasExport.enabled?'JPG':esc(settings.format.toUpperCase())} · ${esc(size)} · 全部可导出场景</span>
          <button type="button" data-page="workbench" class="text">调整参数</button></div>
          <p id="queue-error" role="alert" hidden></p>
          <div id="queue-preflight" aria-live="polite"></div>
          <div class="queue-submit-row">
            <button type="button" data-queue="preflight">导出预检</button>
            <button type="submit" class="queue-add primary" data-queue="add">${icon('plus')} 加入队列</button>
          </div>
        </form>
      </section><section class="queue-board" aria-label="运行顺序"><div id="queue-list"></div></section></div></div>`;
  }

  function isCloudActive(job) {
    if (!job.cloudId) return false;
    const uploadQueue = state().cloudUploadQueue || {};
    if (uploadQueue.activeId === job.cloudId) return true;
    if ((uploadQueue.waitingIds || []).includes(job.cloudId)) return true;
    const cloud = (state().cloudJobs || []).find(item => item.exportId === job.cloudId);
    return Boolean(cloud && ['waiting', 'running', 'retrying', 'assembling'].includes(cloud.upload));
  }

  function row(job, rank, pending, task, entry) {
    const active = job.status === 'running';
    const ordered = job.status === 'pending';
    const live = active && task.queue_id === job.id;
    const cloudBusy = isCloudActive(job);
    const display = queueDisplayStatus(job);
    const status = live && task.status === 'paused' ? '已暂停' : live && task.status === 'stopping' ? '正在停止' : statusText[display];
    const names = job.templates.join('、');
    const samples = job.samples.join('、') + (job.count > job.samples.length ? ' 等' : '');
    const title = esc(names);
    const cleanup = !active && !cloudBusy && !job.nas && !job.exportId ? batchDeletion.button(entry||{path:'queue:'+job.id}) : '';
    const button = (action, label, text, disabled=false) => `<button type="button" data-queue="${action}" data-job="${esc(job.id)}" title="${esc(label)}" aria-label="${esc(label+' · '+names)}" ${disabled?'data-unavailable disabled':''}>${text}</button>`;
    let actions = '';
    if (ordered) actions = button('up','上移','↑',job.id===pending[0]?.id) + button('down','下移','↓',job.id===pending.at(-1)?.id) + button('remove','移除配对','移除');
    else if (live) {
      if (task.status !== 'stopping') actions = button(task.status==='paused'?'resume-job':'pause-job',task.status==='paused'?'继续本组':'暂停本组',task.status==='paused'?'继续':'暂停') + button('stop-job','停止本组并保存进度','停止');
    } else {
      if (job.retryFailedCount) actions += button('retry_failed',`仅重跑 ${job.retryFailedCount} 个失败项`,'仅重跑失败项',
        ['running','paused','stopping'].includes(task.status));
      if (!['done','uploading','delivery_stopped'].includes(job.status) && (!job.retryFailedCount || ['stopped','interrupted'].includes(job.status)))
        actions += button('retry','重新排队并继续本组','重新排队');
      if (!job.nas && job.results.length) actions += button('open','打开输出文件夹','打开结果');
      if (job.status !== 'uploading' && !cloudBusy) actions += button('remove','移除队列记录','移除记录');
    }
    if(job.cloudId)actions+='<button data-transfer-id="'+esc(job.cloudId)+'">查看进度</button>';
    if(job.nas)actions += nasExport.actions(job.nas);
    const cloudHint = cloudBusy && !active && job.status !== 'uploading' ? '<small>云图上传/重连中，请先在导出进度暂停后再移除</small>' : '';
    return `<article class="queue-row" data-job-row="${esc(job.id)}" data-status="${esc(display)}">
      <span class="queue-rank" aria-label="${ordered?'等待顺序 '+rank:esc(status)}">${ordered?String(rank).padStart(2,'0'):active?'▶':display==='done'?'✓':'·'}</span>
      <div class="queue-pair"><strong title="${title}">${title}</strong>
        <span title="${esc(samples)}">${icon('image')} ${esc(samples)}</span>
        <small title="${esc(job.input)}">${esc(filename(job.input))} · ${job.count} 张印花 · 导出 ${job.images} 张</small>
        ${job.nas?`<p class="queue-nas-path"><b>${job.nas.directoryReserved?'本批目录':'预计目录'}</b> ${esc(job.nas.sourceDirectory)}</p>`:''}
        <details class="queue-details"><summary>${cleanup?'批次详情':'文件位置'}</summary><p>印花　${esc(job.input)}</p><p>输出　${esc(job.output)}</p>${cleanup}</details>
        ${live?`<div class="queue-progress"><progress max="${task.total||1}" ${task.total?`value="${task.progress}"`:''} aria-label="本组进度"></progress><small>${esc(task.message)}</small></div>`:''}
        ${job.message?`<p class="queue-message">${esc(job.message)}</p>`:''}
        ${job.failureSamples?.length?`<details class="queue-failures"><summary>失败原因 · ${job.retryFailedCount} 项</summary><ul>${job.failureSamples.map(f=>`<li>${esc([f.template,f.source].filter(Boolean).join(' / '))}　${esc(f.error)}</li>`).join('')}</ul>${job.retryFailedCount>job.failureSamples.length?'<small>完整清单见处理记录.csv。</small>':''}</details>`:''}</div>
      <div class="queue-row-tools"><span class="queue-status">${esc(status)}</span>${job.nas?`<small>${esc(nasExport.label(job.nas))}</small>`:cloudHint}<div>${actions}</div></div></article>`;
  }

  function paintList() {
    const host = el('queue-list');
    if (!host) return;
    const q = queue(), task = state().task;
    const cloudSig = [state().cloudUploadQueue, (state().cloudJobs||[]).map(j=>[j.exportId,j.upload])];
    const key = JSON.stringify([q,task.queue_id,task.status,task.progress,task.total,task.message,cloudSig]);
    if (key === signature) return;
    signature = key;
    const open = [...host.querySelectorAll('.queue-details[open]')].map(d=>d.closest('[data-job-row]').dataset.jobRow);
    const shownFailures = [...host.querySelectorAll('.queue-failures[open]')].map(d=>d.closest('[data-job-row]').dataset.jobRow);
    const focus = host.contains(document.activeElement) ? document.activeElement : null;
    const focusedJob = focus?.closest('[data-job-row]')?.dataset.jobRow;
    const pending = waiting(), active = q.jobs.find(j=>j.status==='running');
    const historyByJob = new Map((state().history||[]).filter(entry=>entry.queue_id).map(entry=>[entry.queue_id,entry]));
    const drawRow = (job,rank=0)=>row(job,rank,pending,task,historyByJob.get(job.id));
    const delivering = q.jobs.filter(j=>['uploading','waiting_excel'].includes(queueDisplayStatus(j)));
    const finished = q.jobs.filter(j=>!['pending','running','uploading','waiting_excel'].includes(queueDisplayStatus(j))).reverse();
    const waitingOnOther = q.running && !active && pending.length;
    host.innerHTML = `<header class="queue-head"><div><h2>运行顺序</h2>
      <p aria-live="polite">${waitingOnOther?'当前任务结束后启动 · ':active&&!q.running?'本组结束后暂停 · ':active?'运行中 1 组 · ':''}待运行 ${pending.length} 组</p></div>
      ${q.running?`<button data-queue="hold">${active?'本组后暂停':'暂停队列'}</button>`:`<button class="primary" data-queue="start" ${pending.length?'':'data-unavailable disabled'}>${active?'继续队列':'开始队列'}</button>`}</header>
      ${active?drawRow(active):''}${pending.map((j,i)=>drawRow(j,i+1)).join('')}
      ${delivering.length?`<div class="queue-finished-title">待交付 · ${delivering.length} 组</div>${delivering.map(j=>drawRow(j)).join('')}`:''}
      ${!active&&!pending.length&&!delivering.length?`<div class="queue-empty">${icon('queue')}<strong>${finished.length?'待运行队列已空':'还没有待运行的配对'}</strong><p>${finished.length?'可以继续添加下一组配对。':'选好第一组模板和印花，点击「加入队列」。'}</p></div>`:''}
      ${finished.length?`<div class="queue-finished-title">已结束 · ${finished.length} 组</div>${finished.map(j=>drawRow(j)).join('')}`:''}`;
    for (const details of host.querySelectorAll('.queue-details')) details.open = open.includes(details.closest('[data-job-row]').dataset.jobRow);
    for (const details of host.querySelectorAll('.queue-failures')) details.open = shownFailures.includes(details.closest('[data-job-row]').dataset.jobRow);
    if (focus) {
      const owner = [...host.querySelectorAll('[data-job-row]')].find(r=>r.dataset.jobRow===focusedJob) || host;
      const target = focus.tagName==='SUMMARY' ? owner.querySelector('summary') : [...owner.querySelectorAll('[data-queue]')].find(b=>b.dataset.queue===focus.dataset.queue && !b.disabled);
      (target || owner.querySelector('summary,button:not(:disabled)'))?.focus({preventScroll:true});
    }
  }

  function sync() {
    if (!document.querySelector('.queue-page')) return;
    paintList();
    const input = el('queue-input');
    const value = draft.files.length ? draft.files.map(filename).join('、') : draft.input;
    if (input.value !== value) input.value = value;
    input.title = draft.files.length ? draft.files.join('\n') : draft.input;
    input.readOnly = Boolean(draft.files.length);
    const message = el('queue-error');
    message.hidden = !error;
    if (message.textContent !== error) message.textContent = error;
    for (const control of document.querySelectorAll('.queue-page [data-queue], .queue-page [data-queue-field], .queue-page [data-queue-destination]')) {
      control.disabled = busy || locked() || control.hasAttribute('data-unavailable');
    }
    const add = document.querySelector('[data-queue="add"]');
    const sourceReady=el('queue-template').value && draft.input.trim();
    if (!sourceReady || !chosenOutput().trim()) add.disabled = true;
    const region = el('queue-preflight');
    if (checked && checked.key !== JSON.stringify(batchBody())) checked = null;
    if (region.shownReport !== checked) {
      region.innerHTML = checked ? preflightMarkup(checked.report, esc) : '';
      region.shownReport = checked;
    }
    if(nasExport.enabled)nasExport.preview(sourceReady&&chosenOutput().trim()?batchBody():null);
  }

  function field(name, value) {
    if(name==='template' && draft.template!==value) {
      draft.template=value;
      error='';
      renderPage();
      el('queue-template')?.focus();
      return;
    }
    draft[name] = value;
    error = '';
    sync();
  }

  async function act(action, id) {
    if (busy || locked()) return;
    busy = true; error = ''; sync();
    try {
      if (['images','folder','output'].includes(action)) {
        const paths = await choose(action==='images'?'images':'folder');
        if (!paths.length) return;
        if (action === 'output') { draft.output = paths[0]; el('queue-output').value = paths[0]; }
        else {
          draft.files = action==='images' ? paths : [];
          draft.input = action==='images' ? paths[0].slice(0, Math.max(paths[0].lastIndexOf('/'),paths[0].lastIndexOf('\\'))+1) : paths[0];
        }
      } else if (action === 'preflight') {
        const body = batchBody();
        checked = {key:JSON.stringify(body), report:await request('/api/batch/preflight', body)};
      } else if (action === 'add') {
        const job=await enqueue(batchBody());
        draft.input = ''; draft.files = [];
        nasExport.resetProduct('queue');
        renderPage();
        notify(splitNotice(job.partCount)||'配对已加入队列');
        await refresh();
      } else if (action === 'open') {
        const job = queue().jobs.find(j=>j.id===id);
        if (job) await request('/api/open-output',{path:job.results.length===1?job.results[0]:job.output});
      } else if (['pause-job','resume-job','stop-job'].includes(action)) {
        await request('/api/control',{action:action.split('-')[0], queue_id:id});
        await refresh();
      } else {
        await request('/api/queue/control',{action,id});
        await refresh();
        if(action==='start')showProgress(state().task.cloudExportId||state().task.queue_id);
        if(action==='retry_failed')notify('正在原批次重跑失败项');
      }
    } catch (err) {
      error = err.message;
      notify(error,true);
    } finally {
      busy = false; sync();
      if (action==='add' && !error) el('queue-template')?.focus();
    }
  }

  return {render, sync, field, act, enqueue};
}


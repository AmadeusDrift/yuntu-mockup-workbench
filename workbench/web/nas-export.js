const deliveryLabels = {
  queued:'已入队', prepared:'准备套图', rendering:'正在套图', publishing:'正在写入 NAS', submitting:'正在提交清单',
  settling_upload:'正在完成已开始的写入', staged:'本机成品已生成，等待上传', waiting_connection:'等待 NAS 连接恢复', upload_paused:'上传已暂停',
  awaiting_result:'等待 NAS 生成 Excel', waiting_for_images:'等待 NAS 收齐图片', ready:'链接表已就绪',
  stopped:'已停止', interrupted:'已中断', render_incomplete:'套图未完成', transfer_failed:'写入 NAS 失败',
  read_error:'暂时无法读取回执', batch_mismatch:'图片与清单不符', invalid_request:'清单无效',
  request_conflict:'清单编号冲突', verification_failed:'回执校验失败'
};
const publicImage = /^https:\/\/images\.htcerp\.app\/asset\/v2\/[a-f0-9]{32}\.jpg$/;
const retryable = ['stopped','interrupted','render_incomplete','transfer_failed'];
const stem = t => (t?.path || t?.name || '').split(/[\\/]/).pop().replace(/\.ps[db]$/i,'');
const $ = selector => document.querySelector(selector);
export const splitNotice = count => count > 1 ? `NAS 将自动分 ${count} 批交付，完成后合并为一份 Excel。` : '';

export function createNasExport({state, request, renderPage, sync, refresh, notify, escapeHTML:esc, icon}) {
  let mode = 'cloud';
  let tab = 'images', submitted = null, modalId = '', modalSequence = 0, resultPage = 0, modalResult = null;
  const drafts = {workbench:{}, queue:{}};
  let previewKey = '', previewTimer, previewValue = null, previewError = '';
  let lastReady = null, resultKey = '', detailSequence = 0, resultError = '';

  function restore(preferences) {
    mode = preferences.export_destination === 'local' ? 'local' : 'cloud';
  }
  function defaultProduct(scope, templates) {
    const draft = drafts[scope], key = JSON.stringify(templates.map(t=>t.id));
    if (draft.key !== key) {
      draft.key = key;
      draft.product = templates.map(stem).filter(Boolean).join('、');
    }
    return draft.product || '';
  }
  function selection(scope, templates) {
    if (mode === 'local') return {};
    return {cloud:{product:defaultProduct(scope,templates).trim()}};
  }
  function controls(scope, templates, local) {
    const lock = scope==='workbench' ? 'data-edit' : 'data-queue-destination';
    const choice = (value,label,hint,symbol) => `<button type="button" data-nas-mode="${value}" aria-pressed="${mode===value}" ${lock}>${icon(symbol)}<span><b>${label}</b><small>${hint}</small></span></button>`;
    const product = mode==='cloud' ? `<div class="nas-fields form-grid"><label class="span-two">产品名称<input data-nas-product="${scope}" value="${esc(defaultProduct(scope,templates))}" placeholder="沿用 PSD 文件名" maxlength="150" ${lock}></label></div>` : '';
    return `<div class="destination-choices" role="group" aria-label="导出模式">${choice('cloud','边套边传','每套保存后自动上传云图','cloud')}${choice('local','先套后传','整批保存后，可手动上传','folder')}</div>${local}${product}`;
  }
  function groupLinks(items) {
    const bySku = new Map();
    let slots = 0;
    for (const item of items) {
      if (!bySku.has(item.sku)) bySku.set(item.sku, new Map());
      bySku.get(item.sku).set(item.slot,item);
      slots = Math.max(slots,item.slot);
    }
    return {rows:[...bySku],slots};
  }
  function table(items, example=false, page=0) {
    if (!items?.length) return '';
    const {rows,slots} = groupLinks(items), size = 30;
    const body = rows.slice(page*size,(page+1)*size).map(([sku,columns],row)=>`<tr><th scope="row">${esc(sku)}</th>${Array.from({length:slots},(_,i)=>{
      const item = columns.get(i+1);
      if (!item) return '<td>—</td>';
      if (example) {
        const url = 'https://images.example/img/'+(row*slots+i+1).toString(16).padStart(32,'0');
        return `<td><a href="#nas-example" data-example-url="${url}" data-example-file="${esc(item.file)}" title="${url}">${url}</a></td>`;
      }
      return publicImage.test(item.url) ? `<td><a href="${esc(item.url)}" target="_blank" rel="noopener noreferrer" title="${esc(item.url)}">${esc(item.url)}</a></td>` : '<td>待校验</td>';
    }).join('')}</tr>`).join('');
    const paging = rows.length>size ? `<div class="nas-paging"><button data-nas-page="-1" ${page?'':'disabled'}>上一页</button><small>${page+1} / ${Math.ceil(rows.length/size)}</small><button data-nas-page="1" ${(page+1)*size<rows.length?'':'disabled'}>下一页</button></div>` : '';
    return `<div class="nas-sheet-scroll"><table class="nas-sheet"><thead><tr><th scope="col">产品 / SKU</th>${Array.from({length:slots},(_,i)=>`<th scope="col">图片 ${i+1}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table></div>${paging}`;
  }
  function label(info) {
    const split=info?.partCount>1 ? ` · NAS 分 ${info.partCount} 批${info.readyParts==null?'':`（${info.readyParts}/${info.partCount} 批就绪）`}` : '';
    const stage=(deliveryLabels[info?.status] || '等待交付')+split;
    if(!Number.isInteger(info?.localImageCount)||!info.imageCount)return stage;
    const cleanup = {pending:'等待核对本地成品', checking:'正在核对本地成品', waiting_verification:'正在等待 NAS 复核',
      cleaning:'正在清理本机临时图', cleaned:'本机临时图已清理', blocked:'本机临时图待复核', interrupted:'本地清理待继续'};
    const suffix = info.status==='ready' && cleanup[info.cleanupStatus] ? ` · ${cleanup[info.cleanupStatus]}` : '';
    return `${stage} · 本机已生成 ${info.localImageCount}/${info.imageCount} 张 · NAS 已写入 ${info.writtenImageCount||0}/${info.imageCount} 张${suffix}`;
  }
  const button = (action,id,text) => `<button type="button" data-nas-action="${action}" data-export-id="${esc(id)}">${text}</button>`;
  function transferActions(info) {
    const id=info.exportId;
    if(info.status==='upload_paused')return button('resume',id,'继续上传');
    if(info.backgroundUpload&&['publishing','staged','waiting_connection'].includes(info.status))
      return button('pause',id,'暂停上传')+button('stop',id,'停止上传');
    return retryable.includes(info.status)?button('retry',id,'继续本批交付'):'';
  }
  function readyActions(info) {
    const retry = ['blocked','interrupted'].includes(info.cleanupStatus) ? button('retry-cleanup',info.exportId,'重新核对并清理') : '';
    return button('save-workbook',info.exportId,'导出 Excel') + retry;
  }
  function actions(info) {
    if (!info?.exportId) return '';
    return button('result',info.exportId,'查看本批') + (info.status==='ready'?readyActions(info):transferActions(info));
  }
  function previewTabs() {
    return `<div class="nas-tabs" role="group" aria-label="本批预览">${[['images','成品图'],['links','链接表']].map(([value,title])=>`<button type="button" data-nas-tab="${value}" aria-pressed="${tab===value}">${title}</button>`).join('')}</div>`;
  }
  function paintPreview() {
    const panel = $('#nas-links');
    if (!panel || tab!=='links') return;
    let markup;
    const id = submitted?.key===previewKey && submitted.id;
    if (id) {
      const info = state().history.find(h=>h.nas?.exportId===id)?.nas || {exportId:id,status:'rendering'};
      markup = `<h3>本批产品图片链接</h3><p>${esc(label(info))} · ${esc(info.sourceDirectory||info.product||'正在准备')}</p>${actions(info)}`;
      if (info.status==='ready') {
        if (lastReady?.exportId===id) markup += table(lastReady.items?.slice(0,9));
        else if (resultError) markup += `<p role="alert">${esc(resultError)}</p>`;
        if (resultKey!==id) {
          resultKey=id;
          const sequence=++detailSequence;
          request('/api/nas/status',{exportId:id,includeItems:true}).then(result=>{
            if(sequence!==detailSequence)return;
            lastReady=result.status==='ready'?result:null;
            if(!lastReady)resultError=label(result);
            paintPreview();
          }).catch(error=>{if(sequence===detailSequence){resultError=error.message;paintPreview();}});
        }
      } else { lastReady=null; resultKey=''; resultError=''; ++detailSequence; }
    } else if (previewValue) {
      markup=`<h3>产品图片链接 <small>示例</small></h3><p>${previewValue.skuCount} 款产品 · ${previewValue.imageCount} 张图片。点击示例可查看链接格式，云图确认上传后可打开本批 Excel。</p>${table(previewValue.examples,true)}`;
    } else {
      markup=`<h3>产品图片链接</h3><p>${esc(previewError || (previewKey?'正在读取本批命名…':'选择模板、印花和保存位置后，可查看示例链接。'))}</p>`;
    }
    if (panel.dataset.markup!==markup) { panel.innerHTML=markup; panel.dataset.markup=markup; }
  }
  function preview(body) {
    const key=body && tab==='links' ? JSON.stringify(body) : '';
    if (key!==previewKey) {
      clearTimeout(previewTimer); previewKey=key; previewValue=null; previewError='';
      if (key) previewTimer=setTimeout(async()=>{
        try {
          const value=await request('/api/cloud/preview',body);
          if(previewKey===key)previewValue=value;
        } catch(error) { if(previewKey===key)previewError=error.message; }
        if(previewKey===key)paintPreview();
      },300);
    }
    paintPreview();
  }
  function submittedBatch(body,id) {
    submitted={key:JSON.stringify(body),id};
    resultKey=''; resultError=''; lastReady=null; ++detailSequence;
  }
  function modal() { return $('#nas-result-dialog'); }
  function drawModal(info) {
    const panel=modal().querySelector('[data-nas-detail]');
    const directory=info.sourceDirectory ? `<p class="nas-detail-path">${esc(info.sourceDirectory)}</p>` : '';
    const issue=info.cleanupMessage||info.message||[info.missingCount?`缺少 ${info.missingCount} 张图片`:'',info.mismatchedCount?`${info.mismatchedCount} 张图片校验不符`:''].filter(Boolean).join(' · ');
    panel.innerHTML=`<h3>${esc(info.product||'本批交付')}</h3>${directory}<p role="status">${esc(label(info))}${issue?' · '+esc(issue):''}</p>
      <div class="nas-result-actions">${button('result',info.exportId,'刷新状态')}${info.directoryReserved||info.status==='ready'?button('open-folder',info.exportId,'打开成品目录'):''}${info.status==='ready'?readyActions(info):transferActions(info)}</div>
      ${info.status==='ready'?table(info.items,false,resultPage):''}`;
  }
  async function openResult(id) {
    const sequence=++modalSequence;
    modalId=id; modalResult=null; resultPage=0;
    const dialog=modal(), panel=dialog.querySelector('[data-nas-detail]');
    dialog.querySelector('h2').textContent='本批交付';
    panel.textContent='正在核对本批清单和 Excel…';
    if(!dialog.open)dialog.showModal();
    try {
      const info=await request('/api/nas/status',{exportId:id,includeItems:true});
      if(sequence!==modalSequence || !dialog.open)return;
      modalResult=info; drawModal(info);
      if(submitted?.id===id){lastReady=info.status==='ready'?info:null;resultKey='';resultError='';}
      await refresh();
    } catch(error) {
      if(sequence===modalSequence)panel.innerHTML=`<p role="alert">${esc(error.message)}</p>${button('result',id,'重新读取')}`;
    }
  }
  async function click(event) {
    const el=event.target.closest('[data-nas-mode],[data-nas-tab],[data-nas-action],[data-example-url],[data-nas-page]');
    if(!el||el.disabled)return false;
    event.preventDefault();
    if(el.dataset.nasMode) { mode=el.dataset.nasMode; renderPage(); return true; }
    if(el.dataset.nasTab) { tab=el.dataset.nasTab; renderPage(); return true; }
    if(el.dataset.exampleUrl) {
      const dialog=modal(); ++modalSequence; modalId=''; modalResult=null;
      dialog.querySelector('h2').textContent='示例链接';
      dialog.querySelector('[data-nas-detail]').innerHTML=`<p>${esc(el.dataset.exampleFile)}</p><code>${esc(el.dataset.exampleUrl)}</code><p>导出完成后，在本批 Excel 中取得正式图片链接。</p>`;
      dialog.showModal(); return true;
    }
    if(el.dataset.nasPage && modalResult){
      resultPage+=Number(el.dataset.nasPage);drawModal(modalResult);return true;
    }
    const act=el.dataset.nasAction, id=el.dataset.exportId;
    try {
      if(act==='result')await openResult(id);
      else if(id && ['pause','resume','stop'].includes(act)){
        el.disabled=true;
        await request('/api/nas/control',{exportId:id,action:act});
        await refresh();
        if(modal().open&&modalId===id)await openResult(id);
      }
      else if(id && ['retry','retry-cleanup','open-folder','save-workbook'].includes(act)){
        el.disabled=true;
        const result=await request('/api/nas/'+act,{exportId:id});
        if(act==='save-workbook'&&result.path)notify('Excel 已导出到 '+result.path);
        if(act==='retry'||act==='retry-cleanup'){notify(act==='retry'?'已继续原批次':'正在重新核对本批');await refresh();if(modal().open&&modalId===id)await openResult(id);}
      }
    } catch(error){notify(error.message,true);}
    finally{if(el.isConnected)el.disabled=false;}
    return true;
  }
  return {restore,controls,selection,preview,previewTabs,submittedBatch,label,actions,click,
    get enabled(){return mode==='cloud';}, get tab(){return tab;},
    preferences:()=>({export_destination:mode}),
    setProduct(scope,value){drafts[scope].product=value;sync();},
    resetProduct(scope){drafts[scope]={};}
  };
}

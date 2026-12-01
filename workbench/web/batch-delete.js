export function createBatchDeletion({request, refresh, notify, escapeHTML:esc}) {
  function button(entry) {
    if (!entry?.path || entry.nas || (entry.kind && entry.kind !== 'flat_batch')) return '';
    return '<button type="button" class="text error-text" data-delete-batch="'+esc(entry.path)+'">删除本批…</button>';
  }

  function summary(report) {
    const {paths,deleteCount,keepCount,missingCount,cloud,uploadedCount} = report;
    const examples = report.retainedExamples || [];
    const locations = (paths.length?paths:[report.outputDirectory].filter(Boolean)).map(path=>'<li>'+esc(path)+'</li>').join('');
    const protectedExamples = examples.map(item=>'<li>'+esc(item.path)+' · '+esc(item.reason)+'</li>').join('');
    return '<p id="batch-cleanup-message">将移除「'+esc(report.name)+'」的本机批次记录，并删除已核实属于本批的 '+deleteCount+' 张本地成品。</p>'+
      (report.historyCount>1?'<p>同一批次关联了 '+report.historyCount+' 条记录，将一并移除。</p>':'')+
      (locations?'<h3>保存位置</h3><ul class="cleanup-paths">'+locations+'</ul>':'')+
      (keepCount?'<p>另有 '+keepCount+' 个文件会保留。</p>':'')+
      (examples.length?'<details><summary>查看保留文件示例</summary><ul>'+protectedExamples+'</ul></details>':'')+
      (missingCount?'<p>'+missingCount+' 张已登记成品在原位置已找不到。</p>':'')+
      (cloud?'<p>本批后续上传将停止。已确认的 '+uploadedCount+' 个云图链接会保留。</p>':'')+
      (paths.length?'<p>本地运行记录和已有的 Excel 可在原目录查看。</p>':'');
  }

  async function open(path) {
    if (document.getElementById('batch-cleanup-dialog')) return;
    const dialog = document.createElement('dialog');
    dialog.id = 'batch-cleanup-dialog';
    dialog.setAttribute('aria-labelledby','batch-cleanup-title');
    dialog.setAttribute('aria-describedby','batch-cleanup-message');
    dialog.innerHTML = '<h2 id="batch-cleanup-title">删除本批</h2><div data-body aria-live="polite"></div>'+
      '<footer><button type="button" data-cancel autofocus>取消</button><button type="button" data-confirm hidden></button></footer>';
    const body = dialog.querySelector('[data-body]');
    const cancel = dialog.querySelector('[data-cancel]');
    const confirm = dialog.querySelector('[data-confirm]');
    let report = null, deleting = false;
    dialog.addEventListener('close',()=>dialog.remove(),{once:true});
    dialog.addEventListener('cancel',event=>{ if (deleting) event.preventDefault(); });
    cancel.onclick = ()=>dialog.close();
    document.body.append(dialog);
    dialog.showModal();

    function errorView(message) {
      report = null;
      body.innerHTML = '<p id="batch-cleanup-message" role="alert">'+esc(message)+'</p>';
      confirm.className = '';
      confirm.textContent = '重新核对';
      confirm.hidden = false;
    }
    async function inspect() {
      confirm.hidden = true;
      body.innerHTML = '<p id="batch-cleanup-message">正在核对本批记录和本地成品…</p>';
      try {
        const result = await request('/api/batch/delete-preview',{path});
        if (!dialog.open) return;
        report = result;
        body.innerHTML = summary(result);
        confirm.className = 'cleanup-confirm';
        confirm.textContent = result.deleteCount ? '删除 '+result.deleteCount+' 张本地成品及记录' : '仅删除本批记录';
        confirm.hidden = false;
      } catch (error) { if (dialog.open) errorView(error.message); }
    }
    confirm.onclick = async ()=>{
      if (!report) { await inspect(); return; }
      if (deleting) return;
      deleting = true;
      confirm.disabled = true;
      cancel.disabled = true;
      try {
        const result = await request('/api/batch/delete',{path,token:report.token});
        dialog.close();
        notify('已移除本批记录，删除 '+result.deletedCount+' 张本地成品');
        await refresh();
      } catch (error) {
        if (dialog.open) errorView(error.message);
        else notify(error.message,true);
      } finally {
        deleting = false;
        confirm.disabled = false;
        cancel.disabled = false;
      }
    };
    await inspect();
  }
  return {button,open};
}

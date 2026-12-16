const defaults = {trim:'transparent',padding:0,size_mode:'original',unit:'px',width:0,height:0,fit:'contain',ppi:300,quality:100,format:'png',sharpen:0,input_layout:'flat',input_exclude:[],naming:{folder:'{name}',image:'{name}',start:1}};
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const options = (rows, value) => rows.map(([key,label]) => `<option value="${key}" ${key===value?'selected':''}>${label}</option>`).join('');
const active = task => ['running','paused','stopping'].includes(task?.status);

export function createArtworkAdjust({request, choose, notify, refresh, state, connected}) {
  let pref={input:'',output:'',preview_source:'',limit:0,settings:structuredClone(defaults)};
  let loaded=false, busy=false, preview=null, previewKey='', flight=null, background='checker', files=[], total=0, offset=0;
  let listing=0, saveTimer, saveChain=Promise.resolve(), latestResult='';
  const root=()=>document.querySelector('.adjust-page');
  const source=()=>pref.preview_source||pref.input;
  const key=()=>JSON.stringify([source(),pref.settings]);
  const locked=()=>busy||!connected()||active(state().task)||!!window.workbenchUpdateInstalling;
  const pathField=(field,label,action,button)=>`<label>${label}<div class="adjust-path"><input data-adjust-pref="${field}" value="${esc(pref[field])}" placeholder="${label}" data-adjust-edit><button data-adjust-action="${action}" data-adjust-edit>${button}</button></div></label>`;
  const numberField=(name,label,min,max,step=1)=>`<label ${(name==='height'&&pref.settings.size_mode==='width')||(name==='width'&&pref.settings.size_mode==='height')?'hidden':''}>${label}<input type="number" data-adjust-setting="${name}" min="${min}" max="${max}" step="${step}" value="${esc(pref.settings[name])}" data-adjust-edit></label>`;

  function render() {
    const s=pref.settings;
    return `<section class="adjust-page">
      <div class="page-heading"><div><h1>印花调整</h1><p>裁去多余边缘，设置印花尺寸，单张或批量导出。</p></div><span class="badge">独立处理 · 无需 PSD</span></div>
      <div class="adjust-layout">
        <section class="adjust-settings card" aria-label="印花调整参数">
          <div class="adjust-section"><h2><span>01</span> 选择印花</h2>
            ${pathField('input','印花文件夹','input','选择文件夹')}
            ${pathField('preview_source','当前印花','source','选择图片')}
            <div id="adjust-file-list"></div>
          </div>
          <div class="adjust-section"><h2><span>02</span> 裁切与尺寸</h2><button data-adjust-action="cutout-preset" data-adjust-edit>一键去白底并贴边</button>
            <div class="form-grid"><label>自动裁边<select data-adjust-setting="trim" data-adjust-edit>${options([['cutout','去白底并裁至贴边'],['transparent','裁去透明边缘'],['white','裁去外围白边'],['none','保留原画布']],s.trim)}</select></label>
            ${numberField('padding','裁后留边 · 原图 px',0,1000)}</div>
            <p class="field-help">去白底会移除与外围连通的近白色区域，保留封闭的白色细节。白色主体与背景相连时可能误删，请检查深色预览。裁白边仅缩小画布。</p>
            <label>尺寸方式<select data-adjust-setting="size_mode" data-adjust-edit>${options([['original','自动 · 使用裁后尺寸'],['width','自定义宽度 · 高度等比'],['height','自定义高度 · 宽度等比'],['box','自定义宽高画布']],s.size_mode)}</select></label>
            <div class="form-grid adjust-dimensions" ${s.size_mode==='original'?'hidden':''}>
              <label>尺寸单位<select data-adjust-setting="unit" data-adjust-edit>${options([['px','像素 px'],['cm','厘米 cm'],['mm','毫米 mm']],s.unit)}</select></label>
              <div class="adjust-ratio">${s.size_mode==='box'?'按下方方式适配':'锁定印花比例'}</div>
              ${numberField('width',`宽度 · ${s.unit}`,0,8192,s.unit==='px'?1:0.01)}
              ${numberField('height',`高度 · ${s.unit}`,0,8192,s.unit==='px'?1:0.01)}
            </div>
            <label ${s.size_mode==='box'?'':'hidden'}>放入画布<select data-adjust-setting="fit" data-adjust-edit>${options([['tight','等比贴边 · 宽高为上限，不加边'],['contain','完整放入 · 可能保留透明边'],['cover','等比铺满 · 会裁掉超出部分'],['stretch','拉伸填满 · 会改变图案比例']],s.fit)}</select></label>
            <p id="adjust-size-hint" class="field-help"></p>
          </div>
          <div class="adjust-section"><h2><span>03</span> 导出设置</h2>
            <div class="form-grid">
              ${numberField('ppi','分辨率 · DPI / PPI',1,2400)}
              <label>导出格式<select data-adjust-setting="format" data-adjust-edit>${options([['png','PNG · 保留透明'],['jpg','JPG · 白色底']],s.format)}</select></label>
              ${numberField('sharpen','轻度锐化 · 0–100',0,100)}
              ${numberField('quality',s.format==='png'?'PNG · 无损保存':'JPG 质量 · 1–100',1,100)}
            </div>
            <p class="field-help">DPI 决定印刷尺寸；提高数值不会恢复细节。锐化改善边缘观感，不等同于高清修复。</p>
            <p class="adjust-jpg-note" ${s.format==='jpg'?'':'hidden'}>JPG 不支持透明，透明区域会保存为白色。</p>
            ${pathField('output','保存文件夹','output','选择位置')}
            <details class="adjust-naming"><summary>批量命名与数量</summary><div class="form-grid">
              <label>图片规则 · 不含后缀<input data-adjust-naming="image" value="${esc(s.naming.image)}" data-adjust-edit></label>
              <label>产品文件夹规则<input data-adjust-naming="folder" value="${esc(s.naming.folder)}" data-adjust-edit></label>
              <label>起始编号<input type="number" min="1" max="999999" data-adjust-naming="start" value="${s.naming.start}" data-adjust-edit></label>
              <label>处理上限 · 0 为全部<input type="number" min="0" data-adjust-pref="limit" value="${pref.limit}" data-adjust-edit></label>
            </div><p class="field-help">{name} 原名 · {index:03} 三位编号。子目录图片也会读取，重名时可使用编号规则。</p></details>
          </div>
        </section>
        <section class="adjust-preview card" aria-label="印花调整预览">
          <header><div><h2>印花预览</h2><small>检查边缘、比例和透明区域</small></div><button data-adjust-action="preview" data-adjust-edit>更新预览</button></header>
          <div class="adjust-backgrounds" role="group" aria-label="预览背景">${[['checker','透明格'],['dark','深色'],['white','白色']].map(([id,label])=>`<button data-adjust-background="${id}" aria-pressed="${background===id}">${label}</button>`).join('')}</div>
          <div id="adjust-preview-content"></div>
        </section>
      </div>
      <footer class="adjust-footer"><div><strong id="adjust-summary">${pref.preview_source?'已选择当前印花':'选择印花后开始调整'}</strong><small>新建导出批次，保留原始图片</small></div><div class="actions"><button data-adjust-action="export-one" data-adjust-edit>导出当前印花</button><button class="primary" data-adjust-action="batch" data-adjust-edit>批量导出文件夹</button></div></footer>
    </section>`;
  }

  function repaint() {
    const host=document.querySelector('#page-content');
    if(!root()||!host)return;
    const scroll=root().querySelector('.adjust-settings')?.scrollTop||0;
    host.innerHTML=render();
    root().querySelector('.adjust-settings').scrollTop=scroll;
    mount();
  }

  function paintFiles() {
    const host=document.querySelector('#adjust-file-list');if(!host)return;
    host.innerHTML=files.length?`<div class="adjust-file-heading"><small>文件夹 ${total} 张 · 选择预览样本</small><div><button data-adjust-action="previous" ${offset===0?'disabled':''}>←</button><button data-adjust-action="next" ${offset+12>=total?'disabled':''}>→</button></div></div><div class="adjust-files">${files.map(file=>`<button data-adjust-source="${esc(file.path)}" title="${esc(file.name)}" class="${file.path===pref.preview_source?'selected':''}"><img src="${esc(file.url)}" alt="${esc(file.name)}" loading="lazy" decoding="async"><span>${esc(file.name)}</span></button>`).join('')}</div>`:'';
  }

  async function loadFiles(newOffset=0) {
    const token=++listing, folder=pref.input.trim();
    if(!folder){files=[];total=0;paintFiles();return;}
    try {
      const result=await request('/api/artworks',{folder,offset:newOffset,limit:12,exclude:[]});
      if(token!==listing||folder!==pref.input.trim())return;
      files=result.files||[];total=result.total||0;offset=newOffset;
      if(!pref.preview_source&&files.length){pref.preview_source=files[0].path;repaint();scheduleSave();}
      paintFiles();paint();locks();
    } catch(error){if(token===listing){files=[];total=0;paintFiles();notify(error.message,true);}}
  }

  function paint() {
    const container=document.querySelector('#adjust-preview-content');if(!container)return;
    const stale=previewKey!==key();
    if(!preview) container.innerHTML='<div class="adjust-empty"><span>↔</span><h3>先选一张印花</h3><p>点击「更新预览」，查看裁切和尺寸调整结果。</p></div>';
    else {
      const pair=(size)=>`${size[0]} × ${size[1]} px`;
      const signature=JSON.stringify([preview.url,background,stale]);
      if(container.dataset.signature!==signature){
        container.dataset.signature=signature;
        container.innerHTML=`<p class="adjust-preview-status ${stale?'stale':''}" role="status">${stale?'参数已改变，点击更新预览':'预览与当前参数一致'}</p><div class="adjust-comparison preview-grid" data-background="${background}"><figure><figcaption>原图 <small>${pair(preview.source_size)}</small></figcaption><button data-image="${esc(preview.original_url)}" data-title="原始印花"><img src="${esc(preview.original_url)}" alt="原始印花"></button></figure><figure><figcaption>处理后 <small>${pair(preview.output_size)}</small></figcaption><button data-image="${esc(preview.url)}" data-title="调整后印花"><img src="${esc(preview.url)}" alt="调整后印花"></button></figure></div><div class="adjust-result-details"><div><small>裁切后</small><b>${pair(preview.cropped_size)}</b></div><div><small>输出尺寸</small><b>${pair(preview.output_size)}</b></div><div><small>分辨率</small><b>${preview.ppi} DPI</b></div><div><small>印刷尺寸</small><b>${(preview.output_size[0]/preview.ppi*2.54).toFixed(2)} × ${(preview.output_size[1]/preview.ppi*2.54).toFixed(2)} cm</b></div></div>`;
      }
    }
    const s=pref.settings, hint=document.querySelector('#adjust-size-hint');
    if(hint)hint.textContent=s.size_mode==='original'?'裁边后保留实际像素，主体不拉伸。':s.unit==='px'?'最大边长 8192 px，总像素不超过 3200 万。':`按 ${s.ppi} DPI 换算像素；调整 DPI 会改变输出像素数。`;
    const summary=document.querySelector('#adjust-summary');
    if(summary)summary.textContent=`${pref.preview_source?pref.preview_source.split(/[\\/]/).pop():'未选当前印花'}${total?' · 文件夹 '+total+' 张':''}`;
  }

  function locks() {
    if(!root())return;
    const disabled=locked(),s=pref.settings;
    root().querySelectorAll('[data-adjust-edit],[data-adjust-source]').forEach(el=>{
      const name=el.dataset.adjustSetting,action=el.dataset.adjustAction;
      el.disabled=disabled||(name==='quality'&&s.format==='png')||(name==='width'&&s.size_mode==='height')||(name==='height'&&s.size_mode==='width')||(['preview','export-one'].includes(action)&&!source())||(action==='batch'&&!pref.input);
    });
  }

  function scheduleSave(){clearTimeout(saveTimer);saveTimer=setTimeout(()=>persist().catch(error=>notify(error.message,true)),700);}
  function persist() {
    clearTimeout(saveTimer);
    const payload=structuredClone(pref);
    saveChain=saveChain.catch(()=>{}).then(()=>request('/api/adjust/preferences',payload));
    return saveChain;
  }

  async function perform(action) {
    if(locked())return;
    busy=true;locks();
    try {
      if(action==='cutout-preset'){
        Object.assign(pref.settings,{trim:'cutout',padding:0,fit:'tight',format:'png'});
        repaint();await persist();notify('已设置去白底、零边距和等比贴边，点击更新预览检查效果');return;
      }
      if(['input','output','source'].includes(action)){
        const paths=await choose(action==='source'?'image':'folder');if(!paths.length)return;
        if(action==='input'){pref.input=paths[0];pref.preview_source='';files=[];total=0;await loadFiles();}
        else if(action==='source')pref.preview_source=paths[0];
        else pref.output=paths[0];
        repaint();await persist();return;
      }
      if(action==='previous'||action==='next'){await loadFiles(Math.max(0,offset+(action==='next'?12:-12)));return;}
      await persist();
      if(action==='preview'){
        const requestedKey=key();
        const response=await request('/api/adjust/preview',{source:source(),settings:structuredClone(pref.settings)});
        flight={id:response.task_id,key:requestedKey};
      } else if(action==='export-one'){
        if(!pref.output)throw new Error('请选择保存文件夹');
        await request('/api/adjust/export',{source:source(),output:pref.output,settings:structuredClone(pref.settings)});
        notify('正在导出当前印花');
      } else if(action==='batch'){
        if(!pref.output)throw new Error('请选择保存文件夹');
        await request('/api/adjust/batch',{input:pref.input,output:pref.output,settings:structuredClone(pref.settings),limit:pref.limit});
        notify('印花批量导出已开始');
      }
      await refresh();
    } catch(error){notify(error.message,true);}
    finally{busy=false;locks();paint();}
  }

  function sync(next) {
    if(!loaded&&next.adjust_preferences){pref={...pref,...next.adjust_preferences,settings:{...defaults,...next.adjust_preferences.settings,naming:{...defaults.naming,...next.adjust_preferences.settings?.naming}}};loaded=true;}
    const task=next.task;
    if(task?.kind==='adjust_preview'&&task.status==='done'&&task.adjust_preview&&task.task_id===flight?.id&&task.task_id!==latestResult){
      preview=task.adjust_preview;previewKey=flight.key;latestResult=task.task_id;flight=null;
    }
    paint();locks();
  }

  function mount(){paintFiles();paint();locks();if(pref.input&&!files.length)loadFiles(offset);}

  document.addEventListener('click',event=>{
    const button=event.target.closest('.adjust-page button');if(!button||button.disabled)return;
    if(button.dataset.adjustAction)perform(button.dataset.adjustAction);
    else if(button.dataset.adjustSource&&!locked()){pref.preview_source=button.dataset.adjustSource;repaint();scheduleSave();}
    else if(button.dataset.adjustBackground){background=button.dataset.adjustBackground;root().querySelectorAll('[data-adjust-background]').forEach(el=>el.setAttribute('aria-pressed',String(el.dataset.adjustBackground===background)));paint();}
  });
  document.addEventListener('input',event=>{
    const field=event.target;if(!field.closest('.adjust-page')||locked())return;
    const name=field.dataset.adjustSetting,model=field.dataset.adjustPref,naming=field.dataset.adjustNaming;
    if(name){
      const oldUnit=pref.settings.unit;
      pref.settings[name]=field.type==='number'?Number(field.value):field.value;
      if(name==='unit'&&oldUnit!==field.value){
        const perPixel={px:1,cm:2.54/pref.settings.ppi,mm:25.4/pref.settings.ppi};
        for(const dimension of ['width','height'])pref.settings[dimension]=Number((pref.settings[dimension]/perPixel[oldUnit]*perPixel[field.value]).toFixed(field.value==='px'?0:2));
      }
      if(name==='size_mode'&&field.value!=='original'){
        for(const [dimension,index] of [['width',0],['height',1]])if(!pref.settings[dimension]){
          const pixels=preview?.padded_size?.[index]||1024;
          pref.settings[dimension]=Number((pixels*(pref.settings.unit==='px'?1:(pref.settings.unit==='cm'?2.54:25.4)/pref.settings.ppi)).toFixed(pref.settings.unit==='px'?0:2));
        }
      }
    }
    if(model)pref[model]=field.type==='number'?Number(field.value):field.value;
    if(naming)pref.settings.naming[naming]=field.type==='number'?Number(field.value):field.value;
    paint();locks();
  });
  document.addEventListener('change',event=>{
    const field=event.target;if(!field.closest('.adjust-page')||locked())return;
    if(field.dataset.adjustPref==='input'){pref.preview_source='';loadFiles();}
    if(['size_mode','unit','format'].includes(field.dataset.adjustSetting))repaint();
    scheduleSave();
  });
  return {render,mount,sync,locks,openOutput:async()=>{const folder=state().task?.results?.[0]||pref.output;if(folder)await request('/api/open-output',{path:folder});}};
}

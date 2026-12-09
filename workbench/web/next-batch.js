// The draft belongs to the next queue entry and survives navigation within this window.
export function createNextBatch({snapshot, templates, choose, request, refresh, render, submitted, esc}) {
  let draft, busy='', error='', result=null;
  const checked=b=>b?'checked':'';
  const option=(key,label,value)=>`<option value="${esc(key)}" ${key===value?'selected':''}>${esc(label)}</option>`;
  function open(){
    if(draft)return;
    const body=structuredClone(snapshot());
    draft={...body, request_id:crypto.randomUUID(), mode:body.cloud?'cloud':'local', product:body.cloud?.product||'',
      sample:'', template:body.ids[0]||'', scene:''};
    delete draft.cloud;
    error='';result=null;
  }
  const selectedTemplates=()=>templates().filter(t=>draft.ids.includes(t.id));
  const available=t=>(t?.scenes||[]).filter(s=>s.mode!=='skip');
  const selectedScenes=t=>available(t).filter(s=>!draft.scene_selection[t.id]||draft.scene_selection[t.id].includes(s.id));
  function previewTemplate(){
    const selected=selectedTemplates();
    return selected.find(t=>t.id===draft.template)||selected[0];
  }
  function invalidate(){
    draft.request_id=crypto.randomUUID();result=null;error='';
    document.querySelector('[data-draft-result]')?.replaceChildren();
    document.querySelector('[data-draft-error]')?.replaceChildren();
  }
  function input(key,title,value,type='text',extra=''){
    return `<label>${title}<input data-draft-field="${key}" type="${type}" value="${esc(value)}" ${extra}></label>`;
  }
  function options(key,title,values,value){
    return `<label>${title}<select data-draft-field="${key}">${values.map(([k,v])=>option(k,v,value)).join('')}</select></label>`;
  }
  function pathControl(key,title,value,placeholder){
    return `<label>${title}<span class="draft-path"><input data-draft-field="${key}" value="${esc(value)}" placeholder="${placeholder}"><button type="button" data-draft-action="pick-${key}">选择</button></span></label>`;
  }
  function markup(){
    open();
    const s=draft.settings, t=previewTemplate(), scenes=selectedScenes(t);
    const scene=scenes.find(x=>x.id===draft.scene)||scenes[0];
    const subset=s.export_scope==='selected', count=s.selected_artworks?.length||0;
    const cards=templates().map(t=>{
      const selected=draft.ids.includes(t.id);
      return `<div class="draft-template"><label><input type="checkbox" data-draft-template="${esc(t.id)}" ${checked(selected)}>${esc(t.name)}</label>${selected?`<div class="draft-scenes">${available(t).map(scene=>`<label><input type="checkbox" data-draft-scene="${esc(scene.id)}" data-template="${esc(t.id)}" ${checked(selectedScenes(t).includes(scene))}>${esc(scene.name)}</label>`).join('')}</div>`:''}</div>`;
    }).join('');
    return `<section class="draft-page"><div class="transfer-title"><div><h1>配置下一批</h1><p class="draft-subtitle">复用当前套图参数，独立配置模板、印花与输出目录后直接排入队列。</p></div><button data-page="progress">返回导出进度</button></div>
    <fieldset class="draft-grid" ${busy?'disabled':''}><section class="card draft-config v15-form">
    <div class="v15-form-group"><h2 class="v15-form-group-title">PSD 与导出场景</h2>
    <div class="draft-templates">${cards||'<p class="draft-empty">请先在模板管理中导入 PSD。</p>'}</div></div>
    <div class="v15-form-group"><h2 class="v15-form-group-title">印花与输出</h2>
    ${pathControl('input','印花文件夹',draft.input,'选择印花所在文件夹')}
    <div class="draft-scope">${options('scope','套图范围',[['all','全部印花'],['selected','仅选中的印花']],subset?'selected':'all')}
    ${subset?`<button type="button" data-draft-action="subset">选择印花（${count}）</button>`:''}</div>
    ${pathControl('output','成品保存到',draft.output,'选择输出文件夹')}
    <div class="form-grid">${options('mode','交付方式',[['cloud','边套边传'],['local','先套后传']],draft.mode)}
    ${draft.mode==='cloud'?input('product','云图产品名称',draft.product,'text','placeholder="沿用 PSD 文件名" maxlength="150"'):options('format','成品格式',[['jpg','JPG'],['png','PNG']],s.format)}</div></div>
    <div class="v15-form-group"><h2 class="v15-form-group-title">命名与画质参数</h2>
    <div class="form-grid">
    ${options('layout','输出目录',[['folders','按模板和印花分文件夹'],['flat','集中到同一文件夹']],s.output_layout||'folders')}
    ${input('folder','产品 / SKU 命名',s.naming.folder)}
    ${s.output_layout==='flat'?input('flat','图片命名',s.flat_naming||'','text','placeholder="留空按顺序编号"'):input('image','图片命名',s.naming.image)}
    ${input('start','起始编号',s.naming.start,'number','min="1"')}
    ${input('width','宽度（像素）',s.width,'number','min="0" max="8192"')}
    ${input('height','高度（像素）',s.height,'number','min="0" max="8192"')}
    ${input('quality','JPG 质量',s.quality,'number','min="1" max="100"')}
    ${input('ppi','分辨率（PPI）',s.ppi,'number','min="1" max="2400"')}
    ${input('limit','处理印花上限',draft.limit,'number','min="0"')}
    </div><p class="field-help">宽高均填 0 沿用 PSD 尺寸。处理上限填 0 套用全部所选印花。</p></div></section>
    <section class="card draft-sample v15-form"><h2 class="v15-form-group-title">导出预览</h2>
    ${pathControl('sample','预览印花',draft.sample,'默认使用本批第一款印花')}
    <div class="form-grid">
    ${options('template','预览模板',selectedTemplates().map(t=>[t.id,t.name]),t?.id)}
    ${options('scene','预览场景',scenes.map(s=>[s.id,s.name]),scene?.id)}</div>
    <div class="actions"><button type="button" data-draft-action="single" ${scene?'':'disabled'}>单张预览</button><button type="button" data-draft-action="overview" ${scene?'':'disabled'}>整套总览</button></div>
    <div data-draft-result class="draft-preview-canvas" aria-live="polite">${busy==='preview'?'<p class="draft-empty">正在生成预览…</p>':result?`<figure><img src="${esc(result.url)}" alt="${esc(result.source)} 套图预览"><figcaption>${esc(result.source)} · ${result.count} 个场景</figcaption></figure>`:'<p class="draft-empty">点击「单张预览」或「整套总览」验证本批构图与命名效果。</p>'}</div>
    </section></fieldset><footer class="draft-footer"><span role="alert" data-draft-error>${esc(error)}</span>
    <button class="primary" data-draft-action="submit" ${busy?'disabled':''}>${busy==='submit'?'正在加入队列…':'加入套图队列'}</button></footer></section>`;
  }
  function edit(el){
    if(!draft||busy)return;
    const key=el.dataset.draftField, val=el.value, s=draft.settings;
    invalidate();
    if(el.hasAttribute('data-draft-template')){
      const id=el.dataset.draftTemplate;
      draft.ids=el.checked?[...new Set([...draft.ids,id])]:draft.ids.filter(i=>i!==id);
      if(!el.checked)delete draft.scene_selection[id];
      draft.product='';render();return;
    }
    if(el.hasAttribute('data-draft-scene')){
      const t=templates().find(t=>t.id===el.dataset.template);
      draft.scene_selection[t.id]=available(t).filter(scene=>scene.id===el.dataset.draftScene?el.checked:selectedScenes(t).includes(scene)).map(s=>s.id);
      render();return;
    }
    if(key==='input'&&draft.input!==val){s.selected_artworks=[];s.skipped_artworks=[];draft.sample='';}
    if(['input','output','sample','mode','product','template','scene'].includes(key))draft[key]=val;
    else if(key==='limit')draft.limit=Number(val);
    else if(['width','height','quality','ppi'].includes(key))s[key]=Number(val);
    else if(key==='scope')s.export_scope=val;
    else if(key==='format')s.format=val;
    else if(key==='layout')s.output_layout=val;
    else if(key==='flat'){if(val)s.flat_naming=val;else delete s.flat_naming;}
    else if(['folder','image','start'].includes(key))s.naming[key]=key==='start'?Number(val):val;
    if(el.tagName==='SELECT')render();
  }
  async function act(action){
    if(!draft||busy)return;
    try{
      if(action.startsWith('pick-')||action==='subset'){
        const key=action.slice(5);
        const paths=await choose(action==='subset'?'images':key==='sample'?'image':'folder');
        if(paths.length){
          invalidate();
          if(action==='subset'){draft.settings.selected_artworks=paths;draft.settings.export_scope='selected';}
          else {
            if(key==='input'&&draft.input!==paths[0]){draft.settings.selected_artworks=[];draft.settings.skipped_artworks=[];draft.sample='';}
            draft[key]=paths[0];
          }
          render();
        }
        return;
      }
      if(!draft.ids.length)throw Error('请先选择一个 PSD 模板。');
      if(selectedTemplates().some(t=>!selectedScenes(t).length))throw Error('请为每个模板至少选择一个导出场景。');
      error='';
      if(action==='submit'){
        busy='submit';render();
        const {ids,input,output,settings,scene_selection,limit,request_id}=draft;
        const body={ids,input:input.trim(),output:output.trim(),settings,scene_selection,limit,request_id,auto_start:true};
        if(draft.mode==='cloud')body.cloud={product:draft.product.trim()};
        const job=await request('/api/queue/add',body);
        draft=null;result=null;busy='';submitted(job);await refresh();
      }else{
        const t=previewTemplate(), scenes=selectedScenes(t);
        const ids=action==='single'?[(scenes.find(s=>s.id===draft.scene)||scenes[0]).id]:scenes.map(s=>s.id);
        busy='preview';result=null;render();
        result=await request('/api/queue/preview',{id:t.id,scenes:ids,mode:action,settings:draft.settings,
          source:draft.sample.trim(),input:draft.input.trim()});
      }
    }catch(e){error=e.message;}
    finally{busy='';if(draft)render();}
  }
  return {markup,edit,act};
}

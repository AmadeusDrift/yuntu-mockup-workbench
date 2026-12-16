import {updateExportProgress} from './export-progress.js';
import {createBatchDeletion} from './batch-delete.js';
import {createSceneEditing} from './scene-quality.js';
import {createNextBatch} from './next-batch.js';
import {createArtworkAdjust} from './artwork-adjust.js';
import {createTaskQueue, queueDisplayStatus, preflightMarkup} from './task-queue.js';
import {createNasExport, splitNotice} from './nas-export.js';
import {createNamingGuard, DEFAULT_JUNK_DIR_KEYWORDS, folderRuleWarning} from './naming-guard.js';
const app = document.querySelector('#app');
const $ = (selector) => document.querySelector(selector);
const escapeHTML = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
const attr = escapeHTML;
const bytes = (value) => { const n = Number(value) || 0; return n >= 1073741824 ? `${(n / 1073741824).toFixed(2)} GB` : `${(n / 1048576).toFixed(1)} MB`; };
const activeStatuses = ['running', 'paused', 'stopping'];
let state = {templates:[],task:{status:'idle'},cache:{},history:[],preferences:{}};
let workflowStep=1, templateSearch='';
let overviewSelected=new Set(), overviewScene=0, overviewOpen=false, artworkExcluded=[];
const overviewAdded=new Set();
let page = 'workbench', selectedId = '', selectedIds = new Set(), sceneDraft = new Map(), dirty = new Set();
const batchSceneSelection = new Map();
let batchSceneOpen = false;
let importOptionsOpen = false;
let input = '', output = '', source = '', settings = {width:0,height:0,ppi:72,quality:100,fit:'auto',format:'jpg',trim:false,fit_policy:2,orientation:'original',rotation:0,brightness:0,scale:100,offset_x:0,offset_y:0,input_layout:'flat',input_exclude:[],input_recursive:true,exclude_junk_dirs:true,junk_dir_keywords:[...DEFAULT_JUNK_DIR_KEYWORDS],prefer_png_over_jpg:true,restored_duplicate_artworks:[],engine_mode:'auto',performance_mode:'balanced',naming:{folder:'{name}',image:'{scene:02}',start:1,auto_dedupe:true}}, limit = 0;
let tempConflictExcluded = [], tempNameOverrides = {}, submitInFlight = false;
let rememberOutput = true, outputPathEdited = false;
let placementScope='all';
const artworkKey=path=>String(path||'').replaceAll('/',String.fromCharCode(92)).toLowerCase();
const pickedArtworks=()=>settings.selected_artworks||[];
const isPicked=path=>pickedArtworks().some(p=>artworkKey(p)===artworkKey(path));
const skippedArtworks=()=>settings.skipped_artworks||[];
const skippedKeys=()=>new Set(skippedArtworks().map(artworkKey));
const pickedForExport=()=>{const skipped=skippedKeys();return pickedArtworks().filter(path=>!skipped.has(artworkKey(path)));};
const templateQualityRequests = new Map();
function templateQualitySignature(template){
  if(!template)return '';
  const scenes=(template.scenes||[]).map(s=>`${s.id}:${s.mode}:${(s.targets||[]).join(',')}`).join('|');
  return `${template.id}:${template.digest||''}:${scenes}`;
}
function isTemplateQualityLoading(template){
  return Boolean(template && templateQualityRequests.get(templateQualitySignature(template))==='loading');
}
async function ensureTemplateQuality(templateId){
  const template=state.templates.find(t=>t.id===templateId);
  if(!template||!connected)return;
  if(template.compatibility?.scene_quality&&typeof template.compatibility.scene_quality==='object')return;
  const sig=templateQualitySignature(template);
  if(templateQualityRequests.has(sig))return;
  templateQualityRequests.set(sig,'loading');
  if(selectedId===template.id)paintQualityFields();
  try{
    const result=await request('/api/template/quality',{id:template.id});
    templateQualityRequests.set(sig,'done');
    const latest=state.templates.find(t=>t.id===template.id);
    if(latest&&templateQualitySignature(latest)===sig&&result?.compatibility){
      latest.compatibility=result.compatibility;
      if(page==='workbench'||page==='templates')catalogSignature=stateSignature();
      if(selectedId===latest.id)paintQualityFields();
    }
  }catch(_){
    templateQualityRequests.delete(sig);
    if(selectedId===template.id)paintQualityFields();
  }
}
const sceneEditing=createSceneEditing(()=>{
  const template=currentTemplate(), scene=editorScenes()[editorSceneIndex];
  const insp=state.task?.preview_acrylic_inspection;
  const samePreviewSource=insp&&(!state.task?.preview_source||state.task.preview_source===source||state.task.preview_source===input);
  return {settings,scope:placementScope,art:artworkKey(source),get selected(){return pickedArtworks().map(artworkKey);},
    sceneKey:template&&scene?[template.id,template.digest,scene.id].join('/'):'',
    fixed:scene?.mode==='fixed',get url(){return samplePage().files.find(item=>item.path===source)?.url;},
    capabilities:template?.compatibility?.scene_quality?.[scene?.id],
    capabilitiesLoading:isTemplateQualityLoading(template),
    acrylicInspection:samePreviewSource?insp:null};
});
const placement=new Proxy({}, {
  get(_,key){return sceneEditing.editingValue(key);},
  set(_,key,value){
    if(!sceneEditing.write(key,value))notify('请先选择要调整的印花和可换图的场景',true);
    return true;
  }
});
let qualityScopeMarkup='', qualityFieldsMarkup='';
function paintQualityFields(focusSelector){
  const scope=$('#scene-scope-fields'),element=$('#scene-quality-fields');
  if(!element||!scope)return;
  if(!focusSelector&&(scope.contains(document.activeElement)||element.contains(document.activeElement))&&document.activeElement?.matches?.('input,select,textarea'))return;
  const nextScope=sceneEditing.scopeFields();
  if(scope.dataset.markup!==nextScope&&!(scope.dataset.markup===undefined&&qualityScopeMarkup===nextScope)){
    scope.innerHTML=nextScope;
  }
  scope.dataset.markup=nextScope;
  qualityScopeMarkup=nextScope;
  const nextFields=sceneEditing.fields(escapeHTML);
  if(element.dataset.markup!==nextFields&&!(element.dataset.markup===undefined&&qualityFieldsMarkup===nextFields)){
    element.innerHTML=nextFields;
  }
  element.dataset.markup=nextFields;
  qualityFieldsMarkup=nextFields;
  if(focusSelector)(scope.querySelector(focusSelector)||element.querySelector(focusSelector))?.focus({preventScroll:true});
}
function pickToolbar(){
  return `<div class="selection-toolbar"><strong>已勾选 ${pickedArtworks().length} 张</strong><button data-action="pick-page" data-edit>勾选当前页</button><button data-action="pick-clear" data-edit>清空勾选</button></div>`;
}
function exportScope(){
  return `<label class="export-scope">套图范围<select data-setting="export_scope" data-edit>${options([['all','全部印花'],['selected',`仅勾选的印花（${pickedForExport().length} 张）`]],settings.export_scope||'all')}</select></label>`;
}
function selectionControls(){
  return `<div class="selection-controls">${pickToolbar()}${renderOverviewQuickControls()}</div>`;
}
let customSize = {width:1254,height:1254}, lastTaskSignature = '';
let initialized = false, busyRequest = false, connected = false, catalogSignature = '', previewSignature = '', toastTimer;
let artworkFiles = [], artworkTotal = 0, artworkOffset = 0, artworkFolder = '', artworkLoading = false, artworkError = '', artworkRequest = 0, artworkThumbEpoch = 0;
let artworkMatched=0, artworkSkipped=0, artworkSearch='', artworkSearchTimer;
let artworkExcludedTotal = 0, artworkExcludedDirs = {dir_count:0, image_count:0, dirs:[]}, artworkFilteredDuplicates = [], artworkFilteredDuplicatesTotal = 0;
const artworkPageSize=()=>settings.artwork_page_size||40;
const pausedBatch=()=>state.task?.kind==='batch'&&state.task.status==='paused';
const canImportPSD=()=>pausedBatch() ? connected&&!busyRequest&&!window.workbenchUpdateInstalling : !blocked();
const activeOutput=()=>state.task?.kind==='batch'&&activeStatuses.includes(state.task.status) ? state.task.outputDirectory||'' : '';
let artworkPages=new Map(), artworkIndices=new Map(), sampleIndex=-1, sampleTargetIndex=-1, sampleRequest=0, sampleLoading=false;
let editorEnabled=false, editorSceneIndex=0, editorBase=null, editorImage=null, editorBaseKey='', editorAttemptKey='', editorObservedKey='', editorPending=false, editorTimer, editorDrag=null, editorFlight=null;
let editorDesired=null, editorSettleTimer, editorRangePointer=null, editorPixels=null, editorToneCanvas=null, editorToneAmount=null;
let editorRecovering=false, editorRecoveryVersion=0;
let displayedPreview=null, previewLoadToken=0, previewSequence=0, latestSnapshot=-1, taskPollTimer, taskPolling=false;
let previewAllScenes=false;
let previewView='scenes';
let sceneSettingsOpen = false, advancedOpen = false, preferenceTimer, preferenceRequest=Promise.resolve();
let customFolderRule = false, customImageRule = false, draggedScene = null, imageItems = [], imageIndex = 0;
let imageZoomMode = 'fit', imageZoom = 1, imageDrag = null;
let snapFlashTimer = null, historyMenuState = null;
let progressSelection = '';
const pendingTransferActions=new Set();
let pollTimer, pollController, latestStateSnapshot=-1;
function navigate(nextPage){
  closeHistoryMenu();
  const changedPoll=(page==='progress')!==(nextPage==='progress');
  page=nextPage;
  renderShell();
  if(nextPage==='progress'){
    const selected=$('[data-transfer-select]')?.value;
    (progressSelection&&selected===progressSelection?$('[data-transfer-heading]'):$('.transfer-title h1'))?.focus({preventScroll:true});
  }
  if(changedPoll){
    clearTimeout(pollTimer);
    pollController?.abort();
    void poll();
  }
}
function showProgress(id=''){progressSelection=id;navigate('progress');}
const transferActionKey=button=>button.dataset.id+':'+button.dataset.transferAction;
function paintProgress(){
  const host=$('#page-content');
  updateExportProgress(host,state,progressSelection,escapeHTML);
  for(const button of host.querySelectorAll('[data-transfer-action]')){
    const pending=pendingTransferActions.has(transferActionKey(button));
    if(button.disabled!==pending)button.disabled=pending;
  }
}
const titles = {draft:'配置下一批',progress:'导出进度',workbench:'套图工作台', queue:'任务队列', adjust:'图片处理', templates:'模板管理', history:'批次记录', cache:'缓存管理'};
const nextBatch=createNextBatch({snapshot:batchBody,templates:()=>state.templates,choose,request,refresh,esc:escapeHTML,
  render:()=>{if(page==='draft')renderPage();},
  submitted:job=>{notify('已加入套图队列');showProgress(job.cloudId||job.id);}});
const nasExport = createNasExport({state:()=>state, request, renderPage, refresh, notify, escapeHTML, icon,
  sync:()=>page==='queue'?taskQueue.sync():updateLocks()});
const batchDeletion = createBatchDeletion({request,refresh,notify,escapeHTML});
const taskQueue = createTaskQueue({state:()=>state, current:()=>({id:selectedId,output,settings}), nasExport, renderPage,
  locked:()=>!connected||busyRequest||!!window.workbenchUpdateInstalling,
  choose, request, refresh, notify, escapeHTML, icon, showProgress, batchDeletion});
const artworkAdjust = createArtworkAdjust({request,choose,notify,refresh,state:()=>state,connected:()=>connected&&!busyRequest&&!editorFlight&&!editorRecovering,
  useForMockup:async folder=>{
    if(!folder)return;
    if(input!==folder){
      settings.selected_artworks=[];settings.skipped_artworks=[];settings.restored_duplicate_artworks=[];
      tempConflictExcluded=[];tempNameOverrides={};settings.export_scope='all';
      artworkSearch='';clearTimeout(artworkSearchTimer);namingGuard.reset();
    }
    input=folder; source=''; workflowStep=2;
    navigate('workbench');
    savePreferences();
    await loadArtworks(0,true,false,true);
    notify('已将处理结果目录填回套图印花文件夹');
  }});
function paintNamingGuardBanners(){
  const s2=$('#naming-guard-banner-step2');
  if(s2){
    const html=namingGuard.renderBanner('step2');
    if(s2.innerHTML!==html)s2.innerHTML=html;
  }
  const s4=$('#naming-guard-banner-step4');
  if(s4){
    const html=namingGuard.renderBanner('step4');
    if(s4.innerHTML!==html)s4.innerHTML=html;
  }
  updateNamingRuleWarning();
}
function updateNamingRuleWarning(){
  const el=$('#naming-rule-warning');
  if(!el)return;
  const activeCount=settings.export_scope==='selected'?pickedForExport().length:Math.max(0,artworkTotal-artworkSkipped);
  const count=limit>0?Math.min(activeCount,limit):activeCount;
  const warn=folderRuleWarning(settings,count);
  el.textContent=warn;
  el.hidden=!warn;
}
const namingGuard = createNamingGuard({
  request,
  notify,
  escapeHTML,
  getInput:()=>input,
  getSettings:()=>settings,
  getTempResolution:()=>({excluded_paths:[...tempConflictExcluded], name_overrides:{...tempNameOverrides}}),
  getBatchBody:()=>batchBody(),
  applyResolution:async ({excluded_paths, name_overrides})=>{
    // Keep conflict overrides strictly in memory for this batch; never pollute preferences.json.
    tempConflictExcluded = Array.isArray(excluded_paths) ? [...excluded_paths] : [];
    tempNameOverrides = name_overrides && typeof name_overrides === 'object' ? {...name_overrides} : {};
    renderPage();
  },
  switchToGroupedLayout:async ()=>{
    settings.input_layout='folders';
    tempConflictExcluded=[];
    tempNameOverrides={};
    savePreferences();
    renderPage();
    await namingGuard.runPreflightNow(true);
    notify('已切换为「按子文件夹分款」');
  },
  openPreviewImage:(url,title)=>{
    imageItems=[{url,title}];
    showImage(0);
    $('#image-dialog').showModal();
  },
  onReportChange:()=>paintNamingGuardBanners(),
});
const blocked = () => !!window.workbenchUpdateInstalling || !connected || activeStatuses.includes(state.task?.status) || busyRequest || submitInFlight || !!editorFlight || editorRecovering;
const artworkBlocked = () => !!window.workbenchUpdateInstalling || !connected || busyRequest || (activeStatuses.includes(state.task?.status)&&!['editor','preview'].includes(state.task?.kind));
const editorBlocked = () => artworkBlocked() || compatibilityBlocked(currentTemplate());
const currentTemplate = () => state.templates.find((t) => t.id === selectedId);
const scenesFor = (template) => sceneDraft.get(template.id) || template.scenes || [];
const chosenTemplates = () => [...selectedIds].map(id=>state.templates.find(t=>t.id===id)).filter(Boolean);
const exportableScenes = template => scenesFor(template).filter(scene=>scene.mode!=='skip');
function batchScenes(template){
  const selected=batchSceneSelection.get(template.id);
  return exportableScenes(template).filter(scene=>!selected||selected.has(scene.id));
}
function batchCompatibilityBlocked(template){
  if(!batchSceneSelection.has(template.id))return compatibilityBlocked(template);
  const chosen=new Set(batchScenes(template).map(scene=>scene.id));
  return template.stale||template.compatibility?.issues?.some(issue=>!issue.scene||chosen.has(issue.scene));
}
function compatibilityBlocked(template){return !!template&&(!!template.stale||template.compatibility?.status==='blocked');}
function renderCompatibility(template){
  if(!template)return '';
  if(template.stale)return `<div class="notice warning compatibility-report" role="alert"><div><strong>PSD 文件已变化或无法访问</strong><p>预览已暂停。请确认原 PSD 已保存、所在磁盘或网络目录可以访问，然后重新检查；文件已移动时，请重新选择 PSD。</p><p class="path-text">${escapeHTML(template.path)}</p><button data-action="refresh-template" data-edit>重新检查原文件</button> <button data-action="import" data-edit>重新选择 PSD</button></div></div>`;
  if(!template.scenes?.some(scene=>scene.mode==='replace'&&scene.targets?.length)){
    return '<div class="notice warning compatibility-report" role="alert"><div><strong>没有换图场景</strong><p>请重新识别模板，或在「场景与导出顺序」中选择换图和印花图层。</p><button data-action="refresh-template" data-edit>重新识别模板</button></div></div>';
  }
  const report=template.compatibility;
  if(report?.status==='blocked')return `<div class="notice warning compatibility-report" role="alert"><div><strong>此模板暂不能套图</strong><p>请处理下面列出的图层后重新导入，或在场景设置中跳过对应场景。</p><ul class="warning-list">${(report.issues||[]).map(issue=>`<li>${escapeHTML(issue.message)}</li>`).join('')}</ul><button data-action="refresh-template" data-edit>重新检查模板</button></div></div>`;
  if(!report||report.status==='pending')return '<p class="preview-scope">首次使用前会自动检查模板兼容性，完成后复用缓存。</p>';
  if(report.warnings?.length)return `<div class="notice warning compatibility-report"><div><strong>可以套图，请先核对以下效果</strong><ul class="warning-list">${report.warnings.map(message=>`<li>${escapeHTML(message)}</li>`).join('')}</ul></div></div>`;
  return '';
}
function notify(message, error = false) {
  clearTimeout(toastTimer);
  $('#toast').className = `toast${error ? ' error' : ''}`;
  $('#toast').textContent = message;
  toastTimer = setTimeout(() => { $('#toast').className = ''; $('#toast').textContent = ''; }, error ? 7000 : 3500);
}
const DESKTOP_RECONNECT_COOLDOWN_MS = 4000;
let lastDesktopReconnectAt = 0, desktopReconnectInFlight = false;
function isNetworkDisconnectError(error) {
  if (!error || typeof error.status === 'number' || error.name === 'AbortError') return false;
  const message = String(error.message || '');
  return error instanceof TypeError
    || error.name === 'TimeoutError'
    || /failed to fetch|networkerror|load failed|fetch failed|econnrefused|err_connection|connection refused/i.test(message);
}
function requestDesktopReconnect(error) {
  const reconnect = window.desktop?.reconnectBackend || window.workbenchDesktop?.reconnectBackend;
  if (typeof reconnect !== 'function') return false;
  if (window.workbenchUpdateInstalling || !isNetworkDisconnectError(error)) return false;
  const now = Date.now();
  if (desktopReconnectInFlight || (lastDesktopReconnectAt > 0 && now - lastDesktopReconnectAt < DESKTOP_RECONNECT_COOLDOWN_MS)) return false;
  lastDesktopReconnectAt = now;
  desktopReconnectInFlight = true;
  Promise.resolve(reconnect()).catch(() => {}).finally(() => { desktopReconnectInFlight = false; });
  return true;
}
async function request(path, body, signal) {
  const response = await fetch(path, body === undefined ? {cache:'no-store',signal} : {method:'POST',headers:{'Content-Type':'application/json','X-Workbench':'1'},body:JSON.stringify(body)});
  let data;
  try { data = await response.json(); } catch { const err = new Error(`读取数据失败（${response.status}）`); err.status = response.status; throw err; }
  if (!response.ok || data.error) {
    const err = new Error(data.error || `请求失败（${response.status}）`);
    err.status = response.status;
    if (data.code) err.code = data.code;
    if (data.conflicts) err.conflicts = data.conflicts;
    throw err;
  }
  return data;
}
async function action(path, body, message) {
  if (busyRequest) return;
  busyRequest = true;
  updateLocks();
  try { if(body?.settings)await persistPreferences(); const result=await request(path, body); if (message) notify(message); await refresh(); return result; }
  catch (error) { notify(error.message, true); return false; }
  finally { busyRequest = false; updateLocks(); }
}
function heading(title, subtitle, tools = '') {
  return `<div class="page-heading"><div><h1>${title}</h1><p>${subtitle}</p></div>${tools ? `<div class="page-tools">${tools}</div>` : ''}</div>`;
}
function empty(title, description, actionHTML = '') {
  return `<div class="empty compact"><h3>${title}</h3><p>${description}</p>${actionHTML}</div>`;
}
function icon(name) {
  const shapes={grid:'<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',layers:'<path d="m12 3 10 5-10 5L2 8Z"/><path d="m2 12 10 5 10-5M2 16l10 5 10-5"/>',history:'<path d="M3 11a9 9 0 1 1 2.6 7M3 4v7h7m2-4v5l3 2"/>',cache:'<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v7c0 4 18 4 18 0V5M3 12v7c0 4 18 4 18 0v-7"/>',folder:'<path d="M3 7V5a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v11H3Z"/>',image:'<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8" cy="8" r="1.5"/><path d="m3 17 5-5 4 4 4-6 5 7"/>',check:'<path d="m5 12 4 4L19 6"/>',arrow:'<path d="M4 12h16m-6-6 6 6-6 6"/>',plus:'<path d="M12 5v14M5 12h14"/>',search:'<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',download:'<path d="M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5"/>',chevron:'<path d="m9 5 7 7-7 7"/>'};
  shapes.cloud = '<path d="M7 18a5 5 0 0 1-1-10 7 7 0 0 1 13-1 5.5 5.5 0 0 1 0 11M12 20V10m-4 4 4-4 4 4"/>';
  shapes.queue = '<path d="M9 6h12M9 12h12M9 18h12"/><circle cx="4" cy="6" r="1"/><circle cx="4" cy="12" r="1"/><circle cx="4" cy="18" r="1"/>';
  return `<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${shapes[name]||shapes.grid}</svg>`;
}
function engineStatusInfo() {
  const re = state.renderEngine && typeof state.renderEngine === 'object' ? state.renderEngine : null;
  const mode = initialized
    ? (settings.engine_mode || re?.mode || 'auto')
    : (re?.mode || settings.engine_mode || 'auto');
  const perf = initialized
    ? (settings.performance_mode || re?.performanceMode || 'balanced')
    : (re?.performanceMode || settings.performance_mode || 'balanced');
  const perfLabel = perf === 'turbo' ? '极速全速' : '均衡推荐';
  const perfShort = perf === 'turbo' ? '全速' : '均衡';
  let label = '本地引擎', tone = 'auto', version = '';
  if (re) {
    const rustActive = Boolean(re.available) && mode !== 'python';
    label = rustActive ? 'Rust 极速' : '兼容模式';
    tone = rustActive ? 'rust' : 'compat';
    version = re.version ? `v${re.version}` : '';
  } else {
    const compat = mode === 'python';
    label = compat ? '兼容模式' : '自动引擎';
    tone = compat ? 'compat' : 'auto';
  }
  const modeDesc = mode === 'python' ? '兼容 Python' : '自动优先 Rust';
  const tooltip = connected
    ? `服务已连接 · 当前引擎：${label}${version ? ' ' + version : ''}（${modeDesc} · ${perfLabel}）· 点击调整引擎设置`
    : '正在重新连接本地服务…';
  return {re, mode, perf, perfLabel, perfShort, label, tone, version, tooltip};
}
function engineDetailLine() {
  const info = engineStatusInfo();
  if (info.re) {
    return `当前生效：${info.label}${info.version ? ' ' + info.version : ''} · ${info.perfLabel}${info.re.available === false ? '（未检测到原生加速模块，已自动回退兼容模式）' : ''}`;
  }
  return `已选策略：${info.mode === 'python' ? '兼容 Python 模式' : '自动优先 Rust 极速'} · ${info.perfLabel}`;
}
function renderServiceStatus() {
  const info = engineStatusInfo();
  return `<div class="service-main"><i class="${connected?'green':'red'}"></i><span>${connected?'服务已连接':'正在重新连接'}</span></div><button type="button" class="engine-pill" data-engine-tone="${connected?info.tone:'offline'}" data-action="open-engine-settings" title="${attr(info.tooltip)}" aria-label="${attr(info.tooltip)}"><span class="engine-pill-dot" aria-hidden="true"></span><span class="engine-pill-label">${escapeHTML(connected?info.label:'等待连接')}</span>${connected?`<span class="engine-pill-perf">${escapeHTML(info.perfShort)}</span>`:''}</button>`;
}
function paintServiceStatus() {
  const host = $('.sidebar .service');
  if (host) {
    const next = renderServiceStatus();
    if (host.dataset.serviceMarkup !== next) {
      const hadFocus = host.contains(document.activeElement);
      host.innerHTML = next;
      host.dataset.serviceMarkup = next;
      if (hadFocus) host.querySelector('.engine-pill')?.focus({preventScroll:true});
    }
  }
  const inline = $('#engine-inline-status');
  if (inline) {
    const line = engineDetailLine();
    if (inline.textContent !== line) inline.textContent = line;
  }
  const info = engineStatusInfo();
  const chip = $('.v15-engine-chip');
  if (chip) {
    if (chip.textContent !== info.label) chip.textContent = info.label;
    if (chip.dataset.engineTone !== info.tone) chip.dataset.engineTone = info.tone;
  }
  const curMode = settings.engine_mode === 'python' ? 'python' : 'auto';
  const curPerf = settings.performance_mode === 'turbo' ? 'turbo' : 'balanced';
  document.querySelectorAll('[data-engine-choice]').forEach(btn => {
    const on = btn.dataset.engineChoice === curMode;
    btn.classList.toggle('selected', on);
    btn.setAttribute('aria-pressed', String(on));
  });
  document.querySelectorAll('[data-perf-choice]').forEach(btn => {
    const on = btn.dataset.perfChoice === curPerf;
    btn.classList.toggle('selected', on);
    btn.setAttribute('aria-pressed', String(on));
  });
}
function stateSignature() {
  return JSON.stringify(
    page==='queue'?state.templates.map(t=>[t.id,t.name])
    :page==='workbench'||page==='templates'?state.templates
    :page==='history'?state.history
    :page==='cache'?state.cache
    :[state.templates,state.history,state.cache]
  );
}
function renderShell() {
  closeHistoryMenu();
  app.innerHTML = `<div class="app"><aside class="sidebar"><div class="brand"><span class="brand-mark">${icon('grid')}</span><b>套图工作台</b></div><nav aria-label="主导航">${[['workbench','grid'],['queue','queue'],['progress','download'],['adjust','image'],['templates','layers'],['history','history'],['cache','cache']].map(([key,symbol]) => `<button type="button" data-page="${key}" class="${page===key?'active':''}" title="${titles[key]}" aria-label="${titles[key]}" ${page===key?'aria-current="page"':''}><span class="nav-symbol" aria-hidden="true">${icon(symbol)}</span><span class="nav-text">${titles[key]}</span>${key==='queue'?'<small data-queue-count hidden></small>':''}</button>`).join('')}</nav><div class="service"></div></aside><div class="workspace"><header class="topbar"><span>套图工具 <em>/</em> <strong>${titles[page]}</strong></span><div class="top-actions"></div></header><main data-surface="${page}"><div id="connection"></div><div id="task-panel"></div><div id="page-content"></div></main></div></div>`;
  paintServiceStatus();
  updateQueueCount();
  renderPage(); renderTask();
  catalogSignature = stateSignature();
}
function renderPage() {
  if (!$('#page-content')) return;
  closeHistoryMenu();
  if(page==='progress'){paintProgress();return;}
  const sameStep=$('.workbench-page')?.dataset.workflowStep===String(workflowStep);
  const scrollSelectors=['.preview-gallery',...(sameStep?['.editor-panel','.batch-scenes-list']:[])];
  const scrollPositions=scrollSelectors.map(selector=>[selector,$(selector)?.scrollTop||0]);
  const sampleScrollLeft=$('#sample-navigator .sample-strip')?.scrollLeft||0;
  const active=document.activeElement;
  const templateAnchorTop=sameStep&&sceneSettingsOpen&&active?.closest('.template-card')?active.getBoundingClientRect().top:null;
  const focusAttribute=['data-select-template','data-configure-template','data-target-scene','data-scene-mode','data-batch-scene-mode','data-output-layout','data-flat-name-mode','data-pick-artwork','data-skip-artwork','data-overview-artwork','data-placement-scope','data-setting','data-remember-output'].find(name=>active?.hasAttribute(name));
  const focusPanel=active?.closest?.('[data-step-panel]')?.dataset.stepPanel;
  const focusValue=focusAttribute?active.getAttribute(focusAttribute):null;
  let replacement;
  $('#page-content').innerHTML = ({draft:nextBatch.markup,workbench:renderWorkbench,queue:taskQueue.render,adjust:artworkAdjust.render,templates:renderTemplates,history:renderHistory,cache:renderCache}[page])();
  if(page==='adjust')artworkAdjust.mount();
  if(page==='workbench'&&workflowStep===3&&selectedId)void ensureTemplateQuality(selectedId);
  updateLocks(); filterTemplates(); updateQueueCount();
  paintEditor(); observeEditor();paintPreviewStatus();
  if(focusAttribute){
    const scope=focusPanel?`[data-step-panel="${focusPanel}"] `:'';
    replacement=[...document.querySelectorAll(`${scope}[${focusAttribute}]`)].find(el=>el.getAttribute(focusAttribute)===focusValue&&(!active.value||el.value===active.value));
    replacement?.focus({preventScroll:true});
  }
  for(const [selector,top] of scrollPositions)if($(selector))$(selector).scrollTop=top;
  if(templateAnchorTop!==null&&replacement&&$('.template-editor')){
    $('.template-editor').scrollTop+=replacement.getBoundingClientRect().top-templateAnchorTop;
  }
  const sampleStrip=$('#sample-navigator .sample-strip');if(sampleStrip)sampleStrip.scrollLeft=sampleScrollLeft;
  revealSampleThumbnail();
}
function templateName(template) {
  const name=template.name.replace(/\.psd$/i,'').replace(/^\d+[_-]/,'');
  const parts=name.split(/[_-]+/).filter(part=>!/(?:七图联动|母版|定稿|修正版|修复版)|^v\d+$/i.test(part)).map(part=>part==='轮廓适配版'?'轮廓版':part);
  return parts.slice(0,3).join(' · ') || name;
}
function renderTemplateCards() {
  return `<div class="template-cards" aria-label="选择套图模板">${state.templates.map(t=>{
    const thumb=t.scenes?.find(scene=>scene.thumbnail)?.thumbnail;
    return `<article data-template-name="${attr(t.name.toLowerCase())}" class="template-card ${selectedIds.has(t.id)?'selected':''} ${selectedId===t.id?'current':''}"><button class="template-card-cover" data-configure-template="${attr(t.id)}" data-edit aria-label="预览 ${attr(t.name)}" ${selectedId===t.id?'aria-current="true"':''}>${thumb?`<img src="${attr(thumb)}" alt="${attr(t.name)}" loading="lazy">`:'<span>PSD 模板</span>'}${selectedId===t.id?'<span class="configuring">当前预览</span>':''}</button><label title="${attr(t.name)}"><input type="checkbox" data-select-template="${attr(t.id)}" ${selectedIds.has(t.id)?'checked':''} data-edit><strong>${escapeHTML(templateName(t))}</strong></label><small>${t.scenes?.length||0} 个场景${dirty.has(t.id)?' · 未保存':''}</small></article>`;
  }).join('')}</div>`;
}
function artworkThumbSrc(file, {withEpoch=true}={}) {
  if (!file?.url) return '';
  if (file.thumb_ready || file.url.startsWith('/media/')) return file.url;
  if (file.thumb_key) {
    return withEpoch && artworkThumbEpoch
      ? `/api/artwork-thumb?key=${encodeURIComponent(file.thumb_key)}&epoch=${artworkThumbEpoch}`
      : `/api/artwork-thumb?key=${encodeURIComponent(file.thumb_key)}`;
  }
  return file.url;
}
function renderScanDiagnostics() {
  const parts = [];
  if (artworkExcludedDirs?.dir_count > 0) {
    const dirs = artworkExcludedDirs.dirs || [];
    const countNote = artworkExcludedDirs.image_count > 0
      ? `（共 ${artworkExcludedDirs.image_count} 张图片）`
      : '（已跳过扫描）';
    parts.push(`<details class="guard-scan-notice"><summary>已自动跳过 ${artworkExcludedDirs.dir_count} 个杂项目录${countNote}</summary><div class="guard-scan-detail"><ul class="guard-scan-list">${dirs.map(d => `<li><span>${escapeHTML(d.rel_path)}</span><small>命中「${escapeHTML(d.keyword)}」${d.image_count > 0 ? ` · ${d.image_count} 张` : ''}</small></li>`).join('')}</ul><div class="guard-scan-actions"><button type="button" data-action="disable-junk-dirs" data-edit>关闭杂项目录排除并重扫</button></div></div></details>`);
  }
  const restoredList = settings.restored_duplicate_artworks || [];
  const dupTotal = Math.max(artworkFilteredDuplicatesTotal || 0, artworkFilteredDuplicates.length);
  if (dupTotal > 0 || restoredList.length > 0) {
    const summaryText = dupTotal > 0
      ? `已自动忽略 ${dupTotal} 张同名 JPG 预览副本（保留同名 PNG）${restoredList.length ? ` · 已恢复 ${restoredList.length} 张` : ''}`
      : `已恢复 ${restoredList.length} 张同名 JPG 预览副本纳入本次任务`;
    const capHint = dupTotal > artworkFilteredDuplicates.length
      ? `<small class="guard-cap-hint">仅列出前 ${artworkFilteredDuplicates.length} 条，共 ${dupTotal} 张。</small>`
      : '';
    parts.push(`<details class="guard-scan-notice"><summary>${summaryText}</summary><div class="guard-scan-detail">${artworkFilteredDuplicates.length ? `<ul class="guard-scan-list">${artworkFilteredDuplicates.map(d => `<li><span>${escapeHTML(d.rel_path)} <small>→ 已保留 ${escapeHTML(d.kept_name)}</small></span><button type="button" class="text" data-restore-duplicate="${attr(d.path)}" data-edit>恢复纳入</button></li>`).join('')}</ul>${capHint}` : ''}<div class="guard-scan-actions">${restoredList.length ? '<button type="button" data-action="clear-restored-duplicates" data-edit>重新忽略已恢复的 JPG</button>' : ''}<button type="button" data-action="disable-prefer-png" data-edit>关闭 PNG 优先并重扫</button></div></div></details>`);
  }
  return parts.join('');
}
function renderArtworks() {
  if(artworkLoading) return '<div class="artwork-empty" role="status">正在读取印花列表…</div>';
  if(artworkError) return `<div class="notice danger" role="alert">${escapeHTML(artworkError)}<button data-action="reload-artworks" data-edit>重试</button></div>`;
  if(!input.trim()) return '<div class="artwork-empty">选择文件夹后自动读取子目录；支持任意名称、任意数量的印花，可按子文件夹分款。</div>';
  const scanNotices = renderScanDiagnostics();
  const guardBanner = `<div id="naming-guard-banner-step2">${namingGuard.renderBanner('step2')}</div>`;
  const excludedTotal = Math.max(artworkExcludedTotal || 0, artworkExcluded.length);
  if(!artworkFiles.length) return `${scanNotices}${guardBanner}<div class="artwork-empty">${artworkSearch.trim()?'没有匹配的印花，试试其他关键词。':`没有可用图片${excludedTotal||artworkExcludedDirs?.dir_count?'，请检查排除关键词或杂项目录设置':'，请选择其他印花文件夹'}。`} <button type="button" class="text artwork-refresh-btn" data-action="reload-artworks" data-edit>刷新目录</button></div>${artworkPagination()}`;
  const skipped=skippedKeys();
  return `<div class="artwork-summary"><span>${artworkSearch.trim()?`找到 <strong>${artworkMatched}</strong> / ${artworkTotal} 项印花`:`共 <strong>${artworkTotal}</strong> 项印花`}${artworkSkipped?` · 已跳过 ${artworkSkipped} 张`:''}</span><div class="artwork-summary-actions"><small>点图预览 · 左上角勾选 · 右上角设总览或跳过</small><button type="button" class="text artwork-refresh-btn" data-action="reload-artworks" data-edit title="重新扫描硬盘文件夹">刷新目录</button></div></div>${scanNotices}${excludedTotal?`<details class="excluded-artworks"><summary>已按关键词排除 ${excludedTotal} 张图片</summary><p>${artworkExcluded.map(escapeHTML).join('<br>')}</p><small>${excludedTotal>artworkExcluded.length?`仅列出前 ${artworkExcluded.length} 条，共 ${excludedTotal} 张。`:''}若有需要处理的图片，请修改上方排除关键词。</small></details>`:''}${guardBanner}<div class="artwork-select-tools">${pickToolbar()}${exportScope()}</div><div class="artwork-grid">${artworkFiles.map(file=>{const picked=isPicked(file.path), inOverview=overviewSelected.has(file.path), isSkipped=skipped.has(artworkKey(file.path)), active=file.path===source, pendingThumb=Boolean(file.thumb_key && file.thumb_ready===false), src=artworkThumbSrc(file);return `<div class="artwork-choice${isSkipped?' artwork-skipped':''}${picked?' is-picked':''}${inOverview?' is-overview':''}"><label class="artwork-flag artwork-flag-pick" title="${picked?'取消选中印花':'选中印花'}"><input type="checkbox" data-pick-artwork="${attr(file.path)}" ${picked?'checked':''} aria-label="选中印花 ${attr(file.name)}" data-edit></label><div class="artwork-corner-actions"><label class="overview-check artwork-flag-pill${inOverview?' is-active':''}" title="${inOverview?'移出总览':'加入总览'}"><input type="checkbox" data-overview-artwork="${attr(file.path)}" ${inOverview?'checked':''} aria-label="加入总览 ${attr(file.name)}" data-edit><span>总览</span></label><label class="artwork-skip artwork-flag-pill${isSkipped?' is-active':''}" title="${isSkipped?'取消跳过':'跳过套图'}"><input type="checkbox" data-skip-artwork="${attr(file.path)}" ${isSkipped?'checked':''} aria-label="跳过套图 ${attr(file.name)}" data-edit><span>跳过</span></label></div><button class="artwork-tile ${active?'selected':''}" data-artwork="${attr(file.path)}" data-edit aria-pressed="${active}" title="${attr(file.name)}"><span class="artwork-image${pendingThumb?' is-loading':''}${file.error?' is-error':''}">${src?`<img src="${attr(src)}" alt="${attr(file.name)}" loading="lazy" decoding="async" ${file.thumb_key?`data-thumb-key="${attr(file.thumb_key)}"`:''}>`:''}${active?'<span class="artwork-check" aria-hidden="true">✓</span>':''}</span><span class="artwork-name">${escapeHTML(file.name)}${file.kind==='triptych'?'<small>左 · 中 · 右（一套）</small>':''}</span></button></div>`;}).join('')}</div>${artworkPagination()}`;
}
function artworkPagination(){
  const size=artworkPageSize(), end=Math.min(artworkOffset+size,artworkMatched);
  return `<div class="artwork-pagination"><button data-action="artworks-prev" ${artworkOffset===0?'disabled':''} data-edit>上一页</button><small>${end?artworkOffset+1:0}–${end} / ${artworkMatched}</small><button data-action="artworks-next" ${end>=artworkMatched?'disabled':''} data-edit>下一页</button><label>每页 <input type="number" min="1" max="100" step="1" value="${size}" id="artwork-page-size" aria-label="每页印花数量" data-edit> 张</label></div>`;
}
function samplePage(){
  const size=artworkPageSize(), offset=Math.floor(Math.max(0,sampleIndex)/size)*size;
  return {offset,files:artworkPages.get(offset)||artworkFiles};
}
function renderSampleNavigator(){
  const {offset,files}=samplePage();
  const filename=source.split(/[\\/]/).pop()||'请选择印花';
  return `<section id="sample-navigator" class="sample-navigator" aria-label="切换预览印花"><div class="sample-heading"><div><small>预览样本 · 支持单独调整</small><strong title="${attr(source)}">${escapeHTML(filename)}</strong></div><span id="sample-position">${sampleIndex<0?'外部图片':sampleIndex+1} / ${artworkMatched}</span></div><div class="sample-navigation"><button data-sample-step="-1" data-edit aria-label="上一张印花">← 上一张</button><p>${sampleLoading?'正在读取下一页印花…':'点击缩略图切换，勾选后可单独调整位置。'}</p><button data-sample-step="1" data-edit aria-label="下一张印花">下一张 →</button></div><div class="sample-strip" role="group" aria-label="印花缩略图">${files.map((file,i)=>{const pendingThumb=Boolean(file.thumb_key && file.thumb_ready===false), src=artworkThumbSrc(file,{withEpoch:false});return `<div class="sample-choice"><label><input type="checkbox" data-pick-artwork="${attr(file.path)}" ${isPicked(file.path)?'checked':''} data-edit>选中</label><button class="sample-thumb ${file.path===source?'selected':''}${pendingThumb?' is-loading':''}" data-sample-artwork="${attr(file.path)}" data-sample-index="${artworkIndices.get(file.path)??offset+i}" data-edit aria-pressed="${file.path===source}" title="${attr(file.name)}">${src?`<img src="${attr(src)}" alt="${attr(file.name)}" loading="lazy" decoding="async" ${file.thumb_key?`data-thumb-key="${attr(file.thumb_key)}"`:''}>`:''}<span>${(artworkIndices.get(file.path)??offset+i)+1}</span></button></div>`;}).join('')}</div>${selectionControls()}</section>`;
}
function paintSampleNavigator(){
  const section=$('#sample-navigator');if(!section)return;
  const panel=$('.editor-panel'),top=panel?.scrollTop;
  const strip=section.querySelector('.sample-strip'),left=strip?.scrollLeft||0;
  section.outerHTML=renderSampleNavigator();const replacement=$('#sample-navigator .sample-strip');if(replacement)replacement.scrollLeft=left;
  revealSampleThumbnail();
  if(panel)panel.scrollTop=top;
  updateLocks();
}
function revealSampleThumbnail(){
  const strip=$('#sample-navigator .sample-strip'),selected=$('#sample-navigator .sample-thumb.selected');
  if(!strip?.clientWidth||!selected)return;
  const viewport=strip.getBoundingClientRect(),thumb=selected.getBoundingClientRect();
  const left=viewport.left+(strip.clientLeft||0),right=left+strip.clientWidth;
  if(thumb.left<left)strip.scrollLeft+=thumb.left-left;
  else if(thumb.right>right)strip.scrollLeft+=thumb.right-right;
}
function updateSampleSelection(){
  const label=$('.preview-selected strong');if(label){label.textContent=source.split(/[\\/]/).pop()||'还没有选择印花';label.title=source;}
  document.querySelectorAll('[data-artwork]').forEach(button=>{const selected=button.dataset.artwork===source;button.classList.toggle('selected',selected);button.setAttribute('aria-pressed',String(selected));const check=button.querySelector('.artwork-check');if(check&&!selected)check.remove();});
  paintSampleNavigator();paintQualityFields();paintEditor();paintPreviewStatus();updateWorkflow();
}
function selectSample(path,index=artworkIndices.get(path)??-1){
  const changed=source!==path;
  if(changed)sceneEditing.closePicker();
  source=path;sampleIndex=index;sampleTargetIndex=index;sampleRequest++;sampleLoading=false;
  if(changed)showPreviewView('scenes');
  updateSampleSelection();observeEditor();
}
async function stepSample(delta){
  if(artworkBlocked()||!artworkMatched)return;
  const size=artworkPageSize();
  const index=Math.max(0,Math.min(artworkMatched-1,(sampleTargetIndex<0?-1:sampleTargetIndex)+delta)),offset=Math.floor(index/size)*size,token=++sampleRequest,folder=input.trim();
  sampleTargetIndex=index;sampleLoading=!artworkPages.has(offset);paintSampleNavigator();
  try{
    let files=artworkPages.get(offset);
    if(!files){
      const query=artworkSearch.trim();
      const data=await request('/api/artworks',{
        folder,offset,limit:size,exclude:settings.input_exclude,query,
        recursive:settings.input_recursive!==false,
        exclude_junk_dirs:settings.exclude_junk_dirs!==false,
        junk_dir_keywords:settings.junk_dir_keywords,
        prefer_png_over_jpg:settings.prefer_png_over_jpg!==false,
        restored_duplicates:settings.restored_duplicate_artworks||[],
      });
      if(token!==sampleRequest||folder!==input.trim()||query!==artworkSearch.trim())return;
      if(Number.isFinite(data.thumb_epoch)&&data.thumb_epoch>artworkThumbEpoch)artworkThumbEpoch=data.thumb_epoch;
      files=data.files||[];artworkPages.set(offset,files);files.forEach((file,i)=>artworkIndices.set(file.path,offset+i));artworkMatched=data.total||0;
    }
    if(token!==sampleRequest)return;
    const file=files[index-offset];if(!file)throw new Error('这张印花已不在列表中，请重新读取文件夹。');
    artworkFiles=files;artworkOffset=offset;
    if($('#artwork-browser'))$('#artwork-browser').innerHTML=renderArtworks();
    selectSample(file.path,index);
  }catch(error){if(token===sampleRequest){sampleTargetIndex=sampleIndex;sampleLoading=false;paintSampleNavigator();notify(error.message,true);}}
}
function renderEngineSection() {
  const engineMode=settings.engine_mode==='python'?'python':'auto';
  const perfMode=settings.performance_mode==='turbo'?'turbo':'balanced';
  const re=state.renderEngine;
  const rustReady=re?Boolean(re.available):true;
  const rustTag=rustReady?'提速 3–6×':'未检测到原生库';
  return `<section class="v15-engine-panel" id="engine-performance-panel" aria-label="渲染引擎与性能">
    <div class="v15-engine-head">
      <h3>渲染引擎与速度</h3>
      <span class="v15-engine-chip" data-engine-tone="${attr(engineStatusInfo().tone)}">${escapeHTML(engineStatusInfo().label)}</span>
    </div>
    <select class="sr-only" tabindex="-1" aria-hidden="true" data-setting="engine_mode" data-edit>${options([['auto','自动优先 Rust 极速'],['python','兼容 Python 模式']],engineMode)}</select>
    <select class="sr-only" tabindex="-1" aria-hidden="true" data-setting="performance_mode" data-edit>${options([['balanced','均衡推荐（不卡办公）'],['turbo','极速全速']],perfMode)}</select>
    <div class="v15-seg-group">
      <span class="v15-seg-label">套图引擎</span>
      <div class="v15-seg-grid" role="group" aria-label="套图引擎">
        <button type="button" class="v15-seg-card ${engineMode==='auto'?'selected':''}" data-engine-choice="auto" aria-pressed="${engineMode==='auto'}" data-edit>
          <span class="v15-seg-title"><b>Rust 极速</b><em class="v15-seg-tag ${rustReady?'is-rust':''}">${rustTag}</em></span>
          <small>自动优先原生渲染，特殊图层无感回退</small>
        </button>
        <button type="button" class="v15-seg-card ${engineMode==='python'?'selected':''}" data-engine-choice="python" aria-pressed="${engineMode==='python'}" data-edit>
          <span class="v15-seg-title"><b>Python 兼容</b><em class="v15-seg-tag">原版兜底</em></span>
          <small>强制使用原版纯 Python 渲染管线</small>
        </button>
      </div>
    </div>
    <div class="v15-seg-group">
      <span class="v15-seg-label">CPU 负载档位</span>
      <div class="v15-seg-grid" role="group" aria-label="CPU 负载档位">
        <button type="button" class="v15-seg-card ${perfMode==='balanced'?'selected':''}" data-perf-choice="balanced" aria-pressed="${perfMode==='balanced'}" data-edit>
          <span class="v15-seg-title"><b>均衡推荐</b><em class="v15-seg-tag">不卡办公</em></span>
          <small>低优先级后台并发，边出图边修图顺滑</small>
        </button>
        <button type="button" class="v15-seg-card ${perfMode==='turbo'?'selected':''}" data-perf-choice="turbo" aria-pressed="${perfMode==='turbo'}" data-edit>
          <span class="v15-seg-title"><b>极速全速</b><em class="v15-seg-tag">满载提速</em></span>
          <small>全速多线程并发，追求极限批量吞吐</small>
        </button>
      </div>
    </div>
    <p class="field-help engine-inline-status" id="engine-inline-status">${escapeHTML(engineDetailLine())}</p>
  </section>`;
}
function advancedSummaryText() {
  const original=settings.width===0&&settings.height===0;
  const format=nasExport.enabled?'JPG（云图）':String(settings.format||'jpg').toUpperCase();
  const scope=settings.export_scope==='selected'?'勾选印花':'全部印花';
  const w=Number.isFinite(settings.width)&&settings.width>0?settings.width:'—';
  const h=Number.isFinite(settings.height)&&settings.height>0?settings.height:'—';
  return `${scope} · ${original?'原尺寸':`${w} × ${h}`} · ${format}`;
}
function updateAdvancedSummary() {
  const summary=$('#advanced-settings > summary small');
  if(summary){
    const text=advancedSummaryText();
    if(summary.textContent!==text)summary.textContent=text;
  }
}
function renderAdvanced() {
  const original=settings.width===0&&settings.height===0;
  const widthVal=original?customSize.width:(Number.isFinite(settings.width)?settings.width:'');
  const heightVal=original?customSize.height:(Number.isFinite(settings.height)?settings.height:'');
  const qualityVal=Number.isFinite(settings.quality)?settings.quality:'';
  const ppiVal=Number.isFinite(settings.ppi)?settings.ppi:'';
  return `<details class="advanced-settings" id="advanced-settings" ${advancedOpen?'open':''}>
    <summary>范围与高级设置 <small>${escapeHTML(advancedSummaryText())}</small></summary>
    <div class="v15-advanced-group">
      <h4 class="v15-form-group-title">数量与画质</h4>
      <div class="form-grid export-settings">${exportScope()}
        <label>处理上限（0 为全部）<input type="number" min="0" data-model="limit" value="${attr(limit)}" data-edit></label>
        <label>导出格式${nasExport.enabled?'<select aria-label="云图导出格式" disabled><option>JPG（云图）</option></select>':`<select data-setting="format" data-edit>${options([['jpg','JPG'],['png','PNG']],settings.format)}</select>`}</label>
        <label>图片质量（1–100）<input type="number" min="1" max="100" data-setting="quality" value="${attr(qualityVal)}" data-edit></label></div>
      <label class="check-label"><input type="checkbox" data-original-size ${original?'checked':''} data-edit>沿用 PSD 原始尺寸与比例</label>
      <div class="form-grid export-settings"><label>导出宽度（px）<input type="number" min="16" max="8192" data-setting="width" data-dimension value="${attr(widthVal)}" data-edit></label>
        <label>导出高度（px）<input type="number" min="16" max="8192" data-setting="height" data-dimension value="${attr(heightVal)}" data-edit></label>
        <label>分辨率（PPI）<input type="number" min="1" max="2400" data-setting="ppi" value="${attr(ppiVal)}" data-edit></label></div>
    </div>
  </details>`;
}
function namingExample() {
  const format=nasExport.enabled?'jpg':settings.format;
  if(settings.output_layout==='flat'){
    if(settings.flat_naming===undefined)return `1.${format}、2.${format}、3.${format}`;
    const values={template:'模板示例',artwork:'印花示例',scene:1,index:1};
    const name=settings.flat_naming.replace(/\{\{|\}\}|\{(template|artwork|scene|index)(?::0([1-6])d?)?\}/g,
      (match,key,width)=>key?String(values[key]).padStart(Number(width)||0,'0'):match[0]);
    return `${name}.${format}`;
  }
  const rules=settings.naming, values={name:'印花示例',artwork:'印花示例',template:'模板示例',index:rules.start,scene:1};
  const fill=pattern=>pattern.replace(/\{(name|index|scene|folder|template|artwork)(?::0([1-6])d?)?\}/g,(_match,key,width)=>String(values[key]??'').padStart(Number(width)||0,'0'));
  values.folder=fill(rules.folder);
  return `${values.folder}/${fill(rules.image)}.${format}`;
}
function renderBatchScenes() {
  const templates=chosenTemplates();
  if(!templates.length)return '';
  return `<details class="scene-settings batch-scenes" id="batch-scenes" ${batchSceneOpen?'open':''}>
    <summary>本次套图场景 <small id="batch-scenes-summary"></small></summary>
    <div class="batch-scenes-list">${templates.map(template=>{
      const scenes=exportableScenes(template);
      const selected=batchSceneSelection.get(template.id);
      return `<fieldset><legend>${escapeHTML(templateName(template))}</legend>
        <label>场景范围<select data-batch-scene-mode="${attr(template.id)}" data-edit>${options([['all','全部可导出场景（默认）'],['custom','自定义场景']],selected?'custom':'all')}</select></label>
        ${selected?`<div class="batch-scene-options">${scenes.map((scene,i)=>`<label class="check-label"><input type="checkbox" data-batch-scene="${attr(template.id)}" value="${attr(scene.id)}" ${selected.has(scene.id)?'checked':''} data-edit><span>${String(i+1).padStart(2,'0')} · 场景 ${escapeHTML(scene.name)}</span></label>`).join('')||'<small>该模板没有可导出场景。</small>'}</div>`:''}
      </fieldset>`;
    }).join('')}</div>
  </details>`;
}
function skuRule(){
  const rule=settings.naming.folder, custom=customFolderRule||!['{name}','{index:03}'].includes(rule);
  return `<label>链接表产品 / SKU<select data-naming-mode="folder" data-edit>${options([['{name}','使用印花原名'],['{index:03}','顺序编号 · 001、002'],['custom','自定义规则']],custom?'custom':rule)}</select></label>${custom?`<label>产品规则<input data-naming="folder" value="${attr(rule)}" data-edit></label>`:''}${rule.includes('{index')?`<label>起始编号<input type="number" min="1" max="999999" data-naming="start" value="${attr(settings.naming.start)}" data-edit></label>`:''}`;
}
function renderNaming() {
  const flat=settings.output_layout==='flat';
  const layout=`<label>输出目录<select data-output-layout data-edit>${options([['folders','按模板和印花分文件夹（默认）'],['flat','输出到同一个文件夹']],flat?'flat':'folders')}</select></label>`;
  const layoutHeader='<h3>输出与命名</h3>';
  const autoDedupeChecked = settings.naming?.auto_dedupe !== false;
  const dedupeToggle=`<label class="check-label naming-dedupe-toggle"><input type="checkbox" data-naming-dedupe ${autoDedupeChecked?'checked':''} data-edit><span>遇到重名自动补后缀（_2、_3）<small>未撞名的正常图保持原名不变</small></span></label>`;
  const activeCount=settings.export_scope==='selected'?pickedForExport().length:Math.max(0,artworkTotal-artworkSkipped);
  const effectiveCount=limit>0?Math.min(activeCount,limit):activeCount;
  const ruleWarn=folderRuleWarning(settings,effectiveCount);
  const ruleWarnMarkup=`<p id="naming-rule-warning" class="field-help naming-rule-warning" ${ruleWarn?'':'hidden'}>${escapeHTML(ruleWarn)}</p>`;
  const guardBanner=`<div id="naming-guard-banner-step4">${namingGuard.renderBanner('step4')}</div>`;
  if(flat){
    const custom=settings.flat_naming!==undefined;
    return `<section class="naming-settings" aria-label="导出命名">${layoutHeader}<div class="form-grid">${layout}
      <label>图片命名<select data-flat-name-mode data-edit>${options([['sequence','顺序编号 · 1、2、3'],['custom','自定义规则']],custom?'custom':'sequence')}</select></label>
      ${custom?`<label class="span-two">图片规则 · 不含后缀<input data-flat-name maxlength="150" value="${attr(settings.flat_naming)}" data-edit></label>`:''}${nasExport.enabled?skuRule():''}</div>
      ${dedupeToggle}${nasExport.enabled?ruleWarnMarkup:''}
      <p class="field-help">示例：<strong id="naming-example">${escapeHTML(namingExample())}</strong></p>
      ${custom?'<p class="field-help">{template} 模板名 · {artwork} 印花文件名 · {scene:02} 模板中的场景序号 · {index} 全批图片序号。变量可以任意排列，<code>:02</code> 表示补零到两位。</p>':''}${guardBanner}</section>`;
  }
  const rules=settings.naming;
  const folderCustom=customFolderRule||!['{name}','{index:03}'].includes(rules.folder);
  const imageCustom=customImageRule||!['{scene:02}','{name}_{scene:02}'].includes(rules.image);
  return `<section class="naming-settings" aria-label="导出命名">${layoutHeader}<div class="form-grid"><div class="span-two">${layout}</div><label>产品文件夹命名<select data-naming-mode="folder" data-edit>${options([['{name}','使用印花原名'],['{index:03}','顺序编号 · 001、002、003'],['custom','自定义规则']],folderCustom?'custom':rules.folder)}</select></label><label>图片命名<select data-naming-mode="image" data-edit>${options([['{scene:02}','仅序号 · 01、02、03'],['{name}_{scene:02}','印花原名＋序号'],['custom','自定义规则']],imageCustom?'custom':rules.image)}</select></label>${folderCustom?`<label class="span-two">文件夹规则<input data-naming="folder" value="${attr(rules.folder)}" placeholder="商品_{index:03}" data-edit></label>`:''}${imageCustom?`<label class="span-two">图片规则 · 不含后缀<input data-naming="image" value="${attr(rules.image)}" placeholder="{scene:02}" data-edit></label>`:''}${/\{index/.test(rules.folder+rules.image)?`<label>起始编号<input type="number" min="1" max="999999" data-naming="start" value="${attr(rules.start)}" data-edit></label>`:''}</div>${ruleWarnMarkup}${dedupeToggle}<p class="field-help">示例：<strong id="naming-example">${escapeHTML(namingExample())}</strong></p>${folderCustom||imageCustom?'<p class="field-help">{name} 印花原名 · {index:03} 产品编号补零到3位 · {scene:02} 导出图片序号补零到2位。图片规则还可使用 {folder} 产品文件夹名、{template} 模板名、{artwork} 印花文件名。</p>':''}${guardBanner}</section>`;
}
function pathPicker(id,model,value,placeholder,action) {
  return `<div class="path-picker">${icon('folder')}<input id="${id}" data-model="${model}" value="${attr(value)}" placeholder="${placeholder}" aria-label="${placeholder}" data-edit><button data-action="${action}" data-edit>选择文件夹</button></div>`;
}
function fitControls() {
  const fitCards=[
    ['auto','自动适配','满版图铺满，透明图完整放入'],
    ['contain','完整放入','保留全部画面，边缘可能留空'],
    ['cover','等比铺满','铺满印区，超出部分居中裁切'],
    ['cover_bleed','去白边铺满','适合拱形和带白色补边的印花'],
    ['stretch','拉伸填满','强行填满印区，会改变原图比例']
  ];
  return `<div class="setting-section"><h3>怎样放入印区</h3><select class="sr-only" tabindex="-1" aria-hidden="true" data-setting="fit" data-edit>${options([['auto','自动 · 满版铺满 / 透明图完整'],['contain','完整放入 · 比例不同会留白'],['cover','等比铺满 · 居中裁切'],['cover_bleed','去白边铺满 · 拱形 / 补边图'],['stretch','拉伸填满 · 会改变比例']],settings.fit)}</select><div class="fit-options" role="group" aria-label="印花适配">${fitCards.map(([value,label,help])=>`<button type="button" class="fit-option ${value==='stretch'?'fit-option-wide ':''}${settings.fit===value?'selected':''}" data-fit-choice="${value}" aria-pressed="${settings.fit===value}" data-edit><span class="option-indicator"></span><span><b>${label}</b><small>${help}</small></span></button>`).join('')}</div><p class="field-help">方向和适配以印区自身为准，样机的位置、轮廓和透视固定。</p></div><div id="placement-fields" class="form-grid"><label>印花方向<select data-setting="orientation" data-edit>${options([['auto','自动匹配 · 横竖方向'],['original','保持原方向'],['cw90','顺时针 90°'],['ccw90','逆时针 90°'],['rotate180','旋转 180°']],settings.orientation)}</select></label><label>角度微调 · °<input type="number" min="-180" max="180" step="any" data-setting="rotation" value="${attr(settings.rotation)}" data-edit></label><label class="check-label"><input type="checkbox" data-setting="trim" ${settings.trim?'checked':''} data-edit>替换前裁去印花透明边缘</label></div>`
    + `<div class="setting-section"><label for="artwork-brightness"><b>印花亮度</b> <output id="artwork-brightness-value" for="artwork-brightness">${attr(settings.brightness)}</output></label><input type="range" id="artwork-brightness" data-setting="brightness" min="-30" max="30" step="1" value="${attr(settings.brightness)}" data-edit><p class="field-help">0 为原亮度。调整印花的中间调，对本批次每款的整套图片生效。</p></div>`;
}
const clampPlacement=(key,value)=>Math.round(Math.max(key==='scale'?10:-100,Math.min(key==='scale'?300:100,value))*100)/100;
function editorScenes(){return currentTemplate()?scenesFor(currentTemplate()).filter(scene=>scene.mode!=='skip'):[];}
function editorKey(){
  const scenes=editorScenes();if(editorSceneIndex>=scenes.length)editorSceneIndex=0;
  return JSON.stringify([templateIdentity(),source.trim()||input.trim(),editorSceneIndex,scenes,['fit','fit_policy','orientation','rotation','trim'].map(key=>settings[key])]);
}
function previewSceneSettings(){return currentTemplate()?scenesFor(currentTemplate()).map(({id,mode,targets,artwork_roles})=>({id,mode,targets,artwork_roles:artwork_roles||{}})):[];}
function templateIdentity(){const template=currentTemplate();return [selectedId,template?.digest,template?.signature,previewSceneSettings()];}
function previewSettings(){const {output_layout,flat_naming,...renderSettings}=settings;return renderSettings;}
const NON_PREVIEW_SETTINGS = new Set([
  'naming','input_layout','input_exclude','input_recursive','exclude_junk_dirs',
  'junk_dir_keywords','prefer_png_over_jpg','restored_duplicate_artworks',
  'name_overrides','skipped_artworks','artwork_placements','selected_artworks',
  'export_scope','engine_mode','performance_mode','width','height','quality','ppi',
]);
function pixelSettings(value=previewSettings()){
  const art=artworkKey(source), scenes=value.artwork_scene_placements?.[art];
  value={...value,...value.artwork_placements?.[art]};
  delete value.artwork_scene_placements;
  if(scenes&&Object.keys(scenes).length)value.artwork_scene_placements=scenes;
  // The renderer enforces this policy independently of the preview request.
  delete value.normal_print_blend;
  return Object.fromEntries(Object.keys(value).sort().filter(key=>!NON_PREVIEW_SETTINGS.has(key)).map(key=>[key,value[key]]));
}
function currentPreviewKey(allScenes=false){return JSON.stringify([templateIdentity(),source.trim()||input.trim(),allScenes?null:editorSceneIndex,pixelSettings()]);}
function makeEditorDesired(interactive=false,allScenes=false){
  const body={id:selectedId,source:source.trim()||input.trim(),settings:structuredClone(previewSettings()),draft:interactive};
  if(!allScenes)body.scene=editorSceneIndex;
  return {key:currentPreviewKey(allScenes),baseKey:editorKey(),quality:interactive?'draft':'full',allScenes,body};
}
function renderPlacementEditor(){
  const scenes=editorScenes();if(editorSceneIndex>=scenes.length)editorSceneIndex=0;
  const autoReady=editorEnabled||(workflowStep===3&&Boolean(selectedId&&(source.trim()||input.trim())));
  qualityScopeMarkup=sceneEditing.scopeFields();
  qualityFieldsMarkup=sceneEditing.fields(escapeHTML);
  return `<section class="placement-editor" aria-label="印花位置编辑"><div class="placement-editor-heading"><h3>拖动与缩放印花</h3><button data-action="load-editor" data-edit>${autoReady?'重新加载母稿':'加载印花编辑'}</button></div><p class="field-help">左侧方框用于定位印花，成品构图以右侧场景预览为准。</p><div class="quality-context"><label>编辑场景<select id="editor-scene" data-edit>${scenes.map((scene,i)=>`<option value="${i}" ${i===editorSceneIndex?'selected':''}>${escapeHTML(scene.name)}${scene.mode==='fixed'?' · 固定场景':''}</option>`).join('')}</select></label><div id="scene-scope-fields">${qualityScopeMarkup}</div></div><div id="placement-stage" class="placement-stage" tabindex="0" role="group" aria-label="拖动印花调整位置，双击居中复位，方向键微调"><canvas id="placement-canvas"></canvas><span class="placement-center" aria-hidden="true"></span><span id="placement-snap-x" class="placement-snap-line snap-vertical" hidden aria-hidden="true"></span><span id="placement-snap-y" class="placement-snap-line snap-horizontal" hidden aria-hidden="true"></span><div id="placement-bounds" class="placement-bounds" hidden></div><button type="button" class="placement-resize" data-resize-artwork aria-label="拖动等比缩放印花" title="拖动等比缩放" data-edit hidden></button><p id="placement-placeholder">${autoReady?'正在准备母稿…':'选择印花后将自动加载母稿编辑器'}</p></div><p id="placement-status" class="field-help" role="status"></p><div class="placement-controls">${[['scale','缩放',10,300],['offset_x','水平位置',-100,100],['offset_y','垂直位置',-100,100]].map(([key,label,min,max])=>`<label>${label} · %<div><input type="range" min="${min}" max="${max}" step="0.1" value="${placement[key]}" data-placement="${key}" aria-label="${label}" data-edit><input type="number" min="${min}" max="${max}" step="0.1" value="${placement[key]}" data-placement="${key}" aria-label="${label}百分比" data-edit></div></label>`).join('')}</div><div class="placement-actions"><button data-action="placement-center" data-edit>居中</button><button data-action="placement-reset" data-edit>重置位置与缩放</button></div><p class="field-help">拖动移动（靠近中心 ±1.5% 自动磁吸对齐），双击画布居中复位，拖动右下角等比缩放。</p><div id="scene-quality-fields">${qualityFieldsMarkup}</div></section>`;
}
function paintEditor(activeField=document.activeElement){
  document.querySelectorAll('[data-placement]').forEach(field=>{if(field!==activeField)field.value=placement[field.dataset.placement];});
  const stage=$('#placement-stage'),canvas=$('#placement-canvas');if(!stage||!canvas)return;
  const ready=editorBase&&editorImage?.complete&&editorImage.naturalWidth&&editorBaseKey===editorKey();
  stage.classList.toggle('ready',!!ready);stage.classList.toggle('locked',editorBlocked());
  $('#placement-placeholder').hidden=!!ready;
  $('#placement-placeholder').textContent=editorScenes()[editorSceneIndex]?.mode==='fixed'?'这是固定场景，没有可移动的印花层':!editorEnabled?'加载印花后，可直接拖动调整位置':editorAttemptKey===editorKey()&&!editorFlight&&!ready?'母稿暂不可编辑，请重新加载':'正在准备母稿…';
  const reload=$('[data-action="load-editor"]');if(reload)reload.textContent=editorEnabled?'重新加载母稿':'加载印花编辑';
  $('#placement-bounds').hidden=!ready;
  $('[data-resize-artwork]').hidden=!ready;
  $('#placement-status').textContent=editorScenes()[editorSceneIndex]?.mode==='fixed'?'固定场景 · 没有可移动的印花层':editorPending||editorFlight?'正在更新效果 · 可继续拖动、缩放和切换印花':ready?sceneEditing.scopeLabel()+' · 停止拖动后自动精修':'';
  if(!ready)return;
  const b=editorBase,w=b.stage_width,h=b.stage_height,s=placement.scale/100;
  stage.style.aspectRatio=`${w} / ${h}`;stage.style.width=`min(100%, ${400*w/h}px)`;
  // Keep canvas memory bounded while preserving native stage coordinates.
  const ratio=Math.min(1,1400/Math.max(w,h));canvas.width=Math.max(1,Math.round(w*ratio));canvas.height=Math.max(1,Math.round(h*ratio));
  const ctx=canvas.getContext('2d');ctx.scale(canvas.width/w,canvas.height/h);
  ctx.translate(w/2+placement.offset_x*w/100,h/2+placement.offset_y*h/100);ctx.scale(s,s);ctx.translate(-w/2,-h/2);
  const artwork=editorArtworkImage();
  if(b.affine){ctx.transform(...b.affine);ctx.drawImage(artwork,0,0);}
  else ctx.drawImage(artwork,b.x,b.y,b.width,b.height);
  const bounds=$('#placement-bounds');bounds.style.left=`${50+(b.x/w*100-50)*s+placement.offset_x}%`;bounds.style.top=`${50+(b.y/h*100-50)*s+placement.offset_y}%`;bounds.style.width=`${b.width/w*100*s}%`;bounds.style.height=`${b.height/h*100*s}%`;
  const handle=$('[data-resize-artwork]');handle.style.left=`clamp(0px, calc(${50+((b.x+b.width)/w*100-50)*s+placement.offset_x}% - 22px), calc(100% - 22px))`;handle.style.top=`clamp(0px, calc(${50+((b.y+b.height)/h*100-50)*s+placement.offset_y}% - 22px), calc(100% - 22px))`;
}
function brightnessLUT(amount){return Uint8ClampedArray.from({length:256},(_,v)=>{const p=Math.min(v,249)/249;return Math.max(0,Math.min(255,Math.round(v+amount*4*p*(1-p))));});}
function editorArtworkImage(){
  if(!settings.brightness)return editorImage;
  if(!editorPixels){
    editorToneCanvas=document.createElement('canvas');editorToneCanvas.width=editorImage.naturalWidth;editorToneCanvas.height=editorImage.naturalHeight;
    const context=editorToneCanvas.getContext('2d',{willReadFrequently:true});context.drawImage(editorImage,0,0);
    editorPixels=context.getImageData(0,0,editorToneCanvas.width,editorToneCanvas.height);editorToneAmount=null;
  }
  if(editorToneAmount!==settings.brightness){
    const context=editorToneCanvas.getContext('2d'),result=context.createImageData(editorPixels.width,editorPixels.height),lut=brightnessLUT(settings.brightness);
    for(let i=0;i<editorPixels.data.length;i+=4){for(let c=0;c<3;c++)result.data[i+c]=lut[editorPixels.data[i+c]];result.data[i+3]=editorPixels.data[i+3];}
    context.putImageData(result,0,0);editorToneAmount=settings.brightness;
  }
  return editorToneCanvas;
}
// A single flight reserves the backend from POST through acknowledgement and completion.
// Changes replace only the desired request; the next flight always uses the latest one.
function scheduleEditor(delay=80){if(editorTimer)return;editorTimer=setTimeout(()=>{editorTimer=null;flushEditor();},delay);}
function queueEditorPreview(interactive=true){
  if(!editorEnabled)return;
  editorDesired=makeEditorDesired(interactive&&!previewAllScenes,previewAllScenes);editorObservedKey=currentPreviewKey();editorPending=true;
  clearTimeout(editorSettleTimer);
  editorSettleTimer=interactive?setTimeout(()=>{
    editorSettleTimer=null;
    if(!editorDrag&&editorRangePointer===null)queueEditorPreview(false);
  },550):null;
  paintEditor();paintPreviewStatus();
  if(!interactive||!previewAllScenes)scheduleEditor(interactive?80:0);
}
function observeEditor(){
  if(page!=='workbench')return;
  if(!editorEnabled&&workflowStep===3&&selectedId&&(source.trim()||input.trim()))editorEnabled=true;
  if(!editorEnabled)return;
  const key=currentPreviewKey();
  const needsBase=workflowStep===3&&editorScenes()[editorSceneIndex]?.mode!=='fixed'&&editorBaseKey!==editorKey()&&editorAttemptKey!==editorKey();
  if(key!==editorObservedKey||needsBase)queueEditorPreview(false);
  else if(editorPending&&!editorBlocked()&&!editorFlight)scheduleEditor(0);
}
async function flushEditor(){
  if(page!=='workbench')return;
  if(!editorEnabled||!editorPending||!editorDesired||editorBlocked()||activeStatuses.includes(state.task?.status)||editorFlight||editorRecovering)return;
  if(editorDesired.allScenes&&(editorDrag||editorRangePointer!==null||editorSettleTimer))return;
  if(!selectedId||!(source.trim()||input.trim())||dirty.has(selectedId)||!editorScenes().length)return;
  let flight=null;
  try{
    validateSettings();
    const desired=editorDesired;
    const needsBase=editorScenes()[editorSceneIndex]?.mode!=='fixed'&&editorBaseKey!==desired.baseKey;
    const loadBase=needsBase&&editorAttemptKey!==desired.baseKey;
    if(needsBase&&!loadBase&&!desired.allScenes){editorPending=false;return;}
    const body=structuredClone(desired.body);
    if(loadBase){body.scene=editorSceneIndex;body.settings.brightness=0;delete body.draft;editorAttemptKey=desired.baseKey;}
    flight=editorFlight={...desired,sequence:++previewSequence,kind:loadBase?'editor':'preview'};editorPending=false;
    updateLocks();paintPreviewStatus();scheduleTaskPoll();
    const accepted=await request(loadBase?'/api/editor':'/api/preview',body);
    flight.taskId=accepted.task_id;flight.accepted=true;
    receiveEditor();scheduleTaskPoll(0);
  }catch(error){
    editorFlight=null;
    editorPending=!!flight&&!!editorDesired&&(flight.key!==editorDesired.key||flight.quality!==editorDesired.quality
      ||flight.kind==='editor'&&flight.baseKey!==editorDesired.baseKey);
    if(flight?.kind==='editor'&&editorAttemptKey===flight.baseKey)editorAttemptKey='';
    // A lost acknowledgement may still have started work. Confirm server idleness
    // before dispatching a newer state; a rejected latest state is not retried forever.
    if(flight){editorRecovering=true;editorRecoveryVersion++;scheduleTaskPoll(0);}
    if(!editorPending)notify(error.message,true);
  }
  updateLocks();paintEditor();paintPreviewStatus();observeEditor();
}
function receiveEditor(){
  if(!editorFlight?.accepted||state.task?.task_id!==editorFlight.taskId||activeStatuses.includes(state.task?.status))return;
  const flight=editorFlight,task=state.task;editorFlight=null;
  if(flight.kind==='editor'){
    const result=task.editor;
    if(task.status==='done'&&task.kind==='editor'&&result?.url&&result.template_id===selectedId&&result.source===(source.trim()||input.trim())&&result.scene===editorSceneIndex&&flight.baseKey===editorKey()){
      editorBase=result;editorBaseKey=flight.baseKey;editorImage=new Image();editorPixels=null;editorToneCanvas=null;editorToneAmount=null;
      const image=editorImage;image.onload=()=>{if(editorImage===image)paintEditor();};image.onerror=()=>{if(editorImage===image){editorBaseKey='';notify('无法读取母稿图片，请重新加载。',true);}};image.src=result.url;
      editorPending=true;
    }else if(flight.baseKey!==editorKey())editorPending=true;
  }else if(previewMatchesFlight(task,flight)){
    if(flight.key!==editorDesired?.key||flight.quality!==editorDesired?.quality)editorPending=true;
    adoptPreview(task,flight);
  }else if(flight.key!==editorDesired?.key||flight.quality!==editorDesired?.quality){
    editorPending=true;
  }
  if(task.status==='failed'&&flight.key===editorDesired?.key){
    editorPending=flight.kind==='editor'&&editorDesired.allScenes;
    if(!editorPending)notify(task.error||'效果预览失败，请重试。',true);
  }
  paintEditor();paintPreviewStatus();updateLocks();if(editorPending)scheduleEditor(0);
}
function previewMatchesFlight(task,flight){
  const exact=flight.key===editorDesired?.key&&flight.key===currentPreviewKey(flight.allScenes)&&flight.quality===editorDesired?.quality;
  // During uninterrupted motion each completed draft can advance the visible image.
  // It stays explicitly "updating" until its pixels match the current parameters.
  const following=flight.quality==='draft'&&editorDesired?.quality==='draft'&&!flight.allScenes&&flight.baseKey===editorKey()&&flight.body.scene===editorSceneIndex;
  return (exact||following)&&task.status==='done'&&task.kind==='preview'&&task.task_id===flight.taskId&&task.preview_quality===flight.quality
    &&task.preview_template_id===flight.body.id&&task.preview_source===flight.body.source&&JSON.stringify(pixelSettings(task.preview_settings||{}))===JSON.stringify(pixelSettings(flight.body.settings))
    &&JSON.stringify(task.preview_scenes)===JSON.stringify(previewSceneSettings())&&task.preview?.length>0
    &&(flight.allScenes?task.preview.length===editorScenes().length:task.preview.length===1&&task.preview[0].scene_index===flight.body.scene);
}
async function adoptPreview(task,flight){
  const token=++previewLoadToken;
  try{
    await Promise.all(task.preview.map(item=>new Promise((resolve,reject)=>{const image=new Image();image.onload=resolve;image.onerror=reject;image.src=item.url;})));
    if(token!==previewLoadToken||!previewMatchesFlight(task,flight)||(flight.sequence??0)<(displayedPreview?.sequence??0))return;
    displayedPreview={...structuredClone(task),key:flight.key,baseKey:flight.baseKey,sequence:flight.sequence,allScenes:flight.allScenes};
    updatePreviewContent();paintPreviewStatus();updateWorkflow();
  }catch{if(token===previewLoadToken)notify('无法读取场景预览，请重试。',true);}
}
const PLACEMENT_SNAP_THRESHOLD=1.5;
function setSnapGuides(stage, snapX, snapY){
  if(!stage)return;
  const lineX=stage.querySelector('#placement-snap-x');
  const lineY=stage.querySelector('#placement-snap-y');
  if(lineX)lineX.hidden=!snapX;
  if(lineY)lineY.hidden=!snapY;
  stage.classList.toggle('snapped-x',!!snapX);
  stage.classList.toggle('snapped-y',!!snapY);
}
app.addEventListener('pointerdown',event=>{
  if(event.target.matches('input[type="range"][data-placement],#artwork-brightness'))editorRangePointer=event.pointerId;
  const stage=event.target.closest('#placement-stage');if(!stage||editorBlocked()||editorBaseKey!==editorKey()||!editorImage?.naturalWidth||event.button!==0)return;
  event.preventDefault();const rect=stage.getBoundingClientRect();stage.setPointerCapture(event.pointerId);stage.focus({preventScroll:true});
  clearTimeout(snapFlashTimer);
  editorDrag={pointer:event.pointerId,stage,rect,x:event.clientX,y:event.clientY,offsetX:placement.offset_x,offsetY:placement.offset_y,scale:placement.scale,resize:!!event.target.closest('[data-resize-artwork]')};
  stage.classList.add('dragging');
});
app.addEventListener('pointermove',event=>{
  const d=editorDrag;if(!d||event.pointerId!==d.pointer)return;
  if(d.resize){
    const cx=d.rect.left+d.rect.width*(.5+d.offsetX/100),cy=d.rect.top+d.rect.height*(.5+d.offsetY/100),vx=d.x-cx,vy=d.y-cy;
    placement.scale=clampPlacement('scale',d.scale*((event.clientX-cx)*vx+(event.clientY-cy)*vy)/Math.max(1,vx*vx+vy*vy));
  }else{
    const rawX=clampPlacement('offset_x',d.offsetX+(event.clientX-d.x)/d.rect.width*100);
    const rawY=clampPlacement('offset_y',d.offsetY+(event.clientY-d.y)/d.rect.height*100);
    const snapX=!event.altKey&&Math.abs(rawX)<=PLACEMENT_SNAP_THRESHOLD;
    const snapY=!event.altKey&&Math.abs(rawY)<=PLACEMENT_SNAP_THRESHOLD;
    placement.offset_x=snapX?0:rawX;
    placement.offset_y=snapY?0:rawY;
    setSnapGuides(d.stage,snapX,snapY);
  }
  queueEditorPreview();
});
function finishEditorDrag(event){if(editorRangePointer===event.pointerId){editorRangePointer=null;queueEditorPreview(false);}const d=editorDrag;if(!d||event.pointerId!==d.pointer)return;editorDrag=null;d.stage.classList.remove('dragging');setSnapGuides(d.stage,false,false);if(d.stage.hasPointerCapture(d.pointer))d.stage.releasePointerCapture(d.pointer);savePreferences();queueEditorPreview(false);}
app.addEventListener('pointerup',finishEditorDrag);app.addEventListener('pointercancel',finishEditorDrag);app.addEventListener('lostpointercapture',finishEditorDrag);
app.addEventListener('dblclick',event=>{
  const stage=event.target.closest('#placement-stage');
  if(!stage||event.target.closest('[data-resize-artwork]')||editorBlocked()||editorBaseKey!==editorKey()||!editorImage?.naturalWidth)return;
  event.preventDefault();
  placement.offset_x=0;placement.offset_y=0;
  paintEditor();
  setSnapGuides(stage,true,true);
  clearTimeout(snapFlashTimer);
  snapFlashTimer=setTimeout(()=>setSnapGuides($('#placement-stage'),false,false),420);
  savePreferences();queueEditorPreview(false);
});
app.addEventListener('keydown',event=>{if(event.target.id!=='placement-stage'||editorBlocked()||!editorBase||editorBaseKey!==editorKey()||!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(event.key))return;event.preventDefault();const key=['ArrowLeft','ArrowRight'].includes(event.key)?'offset_x':'offset_y',delta=(['ArrowLeft','ArrowUp'].includes(event.key)?-1:1)*(event.shiftKey?5:.5);placement[key]=clampPlacement(key,placement[key]+delta);paintEditor();savePreferences();queueEditorPreview();});
function renderWorkbench() {
  const template=currentTemplate();
  const nasPreview=workflowStep===4&&nasExport.enabled;
  return `<div class="workbench-page" data-workflow-step="${workflowStep}">${heading('批量套图','选好素材，确认效果，一次完成整批导出。',`<button data-page="draft">${icon('plus')} 配置下一批</button><button data-page="queue">${icon('queue')} 任务队列 <small data-queue-count hidden></small></button><button data-action="import" data-edit>${icon('plus')} 导入 PSD</button>`)}
  <nav class="workflow-steps" aria-label="套图步骤">${[['选择模板','确定商品与场景'],['选择印花','导入待处理的图片'],['确认效果','调整方向与适配'],['批量导出','设置保存与命名']].map(([title,detail],i)=>`<button data-step-target="${i+1}" class="workflow-step ${workflowStep===i+1?'current':''}" ${workflowStep===i+1?'aria-current="step"':''}><span class="step-number">${i+1}</span><span><b>${title}</b><small>${detail}</small></span>${i<3?icon('chevron'):''}</button>`).join('')}</nav>
  <div class="studio-grid"><section class="editor-panel ${workflowStep===1?'template-editor':''}" aria-label="套图设置">
    <div class="step-panel" data-step-panel="1" ${workflowStep!==1?'hidden':''}>
      <div class="panel-heading"><div><h2>选择套图模板</h2><p>勾选加入批次 · 点击缩略图切换预览</p></div><button class="text" data-action="go-templates">管理模板</button></div>
      ${state.templates.length?`
        <div class="template-toolbar"><label class="search-control">${icon('search')}<input id="template-search" value="${attr(templateSearch)}" placeholder="搜索模板名称" aria-label="搜索模板名称"></label><span>${state.templates.length} 个模板</span></div>
        ${template?`<details class="scene-settings" id="scene-settings" ${sceneSettingsOpen?'open':''}><summary>场景与导出顺序 <small>${escapeHTML(templateName(template))} · ${scenesFor(template).length} 个场景</small></summary>${renderScenes(template)}</details>`:''}
        ${renderBatchScenes()}
        ${renderTemplateCards()}
        <p id="template-no-match" class="field-help" hidden>没有匹配的模板，换个关键词试试。</p>`:empty('先导入一个 PSD 模板','导入后会自动识别场景和可替换的印花图层。',`<button class="primary" data-action="import" data-edit>${icon('plus')} 选择 PSD 文件</button>`)}
    </div>
    <div class="step-panel" data-step-panel="2" ${workflowStep!==2?'hidden':''}><div class="panel-heading"><div><h2>选择印花素材</h2><p>选择印花文件夹，可勾选其中几张单独套图。</p></div></div>${pathPicker('input-path','input',input,'选择印花所在文件夹','choose-input')}<details class="import-options" id="import-options" ${importOptionsOpen?'open':''}><summary>印花读取规则 <small>${settings.input_layout==='folders'?'按文件夹分款':'每张单独一款'} · ${settings.input_recursive!==false?'含子文件夹':'仅当前层'}${settings.exclude_junk_dirs!==false?' · 排除杂项目录':''}${settings.prefer_png_over_jpg!==false?' · PNG 优先':''}</small></summary><div class="import-rules"><label>文件夹组织<select data-setting="input_layout" data-edit>${options([['folders','按子文件夹分款 · 每张印花独立一套'],['flat','每张图片单独一款']],settings.input_layout||'flat')}</select></label><div class="import-switches"><label class="check-label"><input type="checkbox" data-setting="input_recursive" ${settings.input_recursive!==false?'checked':''} data-edit>包含子文件夹（关闭则仅扫描当前层）</label><label class="check-label"><input type="checkbox" data-setting="exclude_junk_dirs" ${settings.exclude_junk_dirs!==false?'checked':''} data-edit>自动排除常见杂项目录</label><label class="check-label"><input type="checkbox" data-setting="prefer_png_over_jpg" ${settings.prefer_png_over_jpg!==false?'checked':''} data-edit>同目录同名优先保留 PNG（忽略同名 JPG 副本）</label></div>${settings.exclude_junk_dirs!==false?`<label>杂项目录关键词 · 逗号分隔<input id="junk-dir-keywords" value="${attr((settings.junk_dir_keywords||DEFAULT_JUNK_DIR_KEYWORDS).join('，'))}" placeholder="参考，预览，备份，成品，输出，old，bak..." data-edit></label>`:''}<label>排除文件名关键词 · 逗号分隔<input id="input-exclude" value="${attr((settings.input_exclude||[]).join('，'))}" placeholder="留空则读取所有图片" data-edit></label><small>分款模式：款式文件夹 / 印花名称 / 01、02…；根目录的散图仍各自一款。所有筛选规则同时用于列表预览和批量导出。</small></div></details><label class="search-control artwork-search">${icon('search')}<input type="search" id="artwork-search" value="${attr(artworkSearch)}" placeholder="搜索印花名称或目录" aria-label="搜索印花" maxlength="500" data-edit></label><div id="artwork-browser" aria-busy="${artworkLoading}">${renderArtworks()}</div></div>
    <div class="step-panel" data-step-panel="3" ${workflowStep!==3?'hidden':''}><div class="panel-heading"><div><h2>确认印花效果</h2><p>选一张印花查看成品，再按需要调整构图。</p></div></div>${renderSampleNavigator()}${renderPlacementEditor()}${fitControls()}<div class="placement-tip">完整放入会保留全部图案；铺满可能裁切。手动角度叠加在所选方向上，正值顺时针、负值逆时针。</div></div>
    <div class="step-panel v15-form" data-step-panel="4" ${workflowStep!==4?'hidden':''}>
      <div class="panel-heading"><h2>导出设置</h2></div>
      ${nasExport.controls('workbench',chosenTemplates(),`      <label class="field-label" for="output-path">保存到</label>
      ${pathPicker('output-path','output',output,'选择套图结果保存文件夹','choose-output')}
      <div class="output-hint"><span>${settings.output_layout==='flat'?'同一批次的成品集中保存':'每张印花对应一套商品图'}</span><button data-action="open-output" ${output?'':'disabled'}>打开文件夹 ${icon('arrow')}</button></div>
      <label class="check-label"><input type="checkbox" data-remember-output ${rememberOutput?'checked':''} data-edit>下次打开时沿用上次的输出文件夹</label>`)}
      ${state.templates.filter(t=>selectedIds.has(t.id)&&batchCompatibilityBlocked(t)).map(t=>`<p class="notice warning">${escapeHTML(templateName(t))} 需要处理兼容问题；请返回第一步查看该模板。</p>`).join('')}
      ${renderNaming()}
      ${renderEngineSection()}
      ${renderAdvanced()}
      <div class="batch-inspection"><button type="button" data-action="batch-preflight" data-edit>检查本批素材</button><div id="batch-inspection" role="status" aria-live="polite"></div></div>
    </div>
  </section><aside class="preview-panel ${nasPreview&&nasExport.tab==='links'?'show-nas-links':''}" aria-label="效果预览"><div class="preview-header"><div class="preview-header-title"><h2>${workflowStep===4?'本批预览':'效果预览'}</h2><small title="${template?attr(templateName(template)):''}">${template?escapeHTML(templateName(template)):'先选择一个模板'}</small></div><div class="preview-header-right">${nasPreview?nasExport.previewTabs():`<span class="badge">${template?scenesFor(template).filter(s=>s.mode!=='skip').length:0} 个场景</span>`}</div></div>${nasPreview?'<section id="nas-links" aria-label="产品图片链接"></section>':''}<div class="preview-selected"><span class="field-label">当前印花</span><strong title="${attr(source)}">${source?escapeHTML(source.split(/[\\/]/).pop()):'还没有选择印花'}</strong><div class="preview-selected-actions"><button type="button" data-action="choose-image" data-edit>${icon('image')} 另选图片</button><span class="preview-action-sep" aria-hidden="true"></span><button type="button" data-action="overview-set" data-edit>整套总览</button><button type="button" data-action="overview-toggle" aria-expanded="${overviewOpen}" data-edit>多印花总览 · ${overviewSelected.size}</button></div></div>${template&&!selectedIds.has(template.id)?'<p class="preview-scope">当前预览的模板未加入本批导出，请返回第一步勾选。</p>':selectedIds.size>1?'<p class="preview-scope">这里预览当前模板。已选择多个模板，请分别点击模板检查效果。</p>':''}${renderCompatibility(template)}${renderOverviewControls()}<div id="preview-content">${renderPreviews()}</div><div class="preview-tools"><small>点击图片放大 · 左右方向键切换</small>${renderPreviewModes()}</div></aside></div>
  <footer class="workflow-footer"><div class="batch-summary" id="workflow-summary" aria-live="polite"></div><div class="workflow-actions">${workflowStep>1?`<button data-step-target="${workflowStep-1}">上一步</button>`:''}${workflowStep<4?`<button class="primary" data-next-step="${workflowStep+1}">下一步：${['','选择模板','选择印花','确认效果','批量导出'][workflowStep+1]} ${icon('arrow')}</button>`:`<button class="enqueue-button" data-action="enqueue" data-needs-artworks data-edit>${icon('plus')} 加入队列</button><button class="primary export-button" data-action="batch" data-needs-artworks data-edit>${icon('download')} 开始批量导出</button>`}</div></footer></div>`;
}
function filterTemplates() {
  let visible=0;document.querySelectorAll('[data-template-name]').forEach(card=>{card.hidden=!card.dataset.templateName.includes(templateSearch.trim().toLowerCase());if(!card.hidden)visible++;});
  if($('#template-no-match'))$('#template-no-match').hidden=visible>0;
}
let inspectedBatch=null, inspectingBatch=null, inspectionGeneration=0;
function inspectionKey(){
  return JSON.stringify([batchBody(),chosenTemplates().map(t=>[t.digest,t.compatibility?.key,batchScenes(t).map(s=>[s.id,s.mode,s.targets])])]);
}
function paintBatchInspection(){
  const target=$('#batch-inspection');if(!target||workflowStep!==4)return;
  const key=(inspectedBatch||inspectingBatch)?inspectionKey():null;
  if(inspectedBatch&&inspectedBatch.key!==key)inspectedBatch=null;
  const markup=inspectedBatch?preflightMarkup(inspectedBatch.report,escapeHTML):inspectingBatch===key&&key?'正在检查模板、印花和图位…':'';
  if(target.innerHTML!==markup)target.innerHTML=markup;
}
function batchBody(){
  const templates=chosenTemplates();
  const scene_selection=Object.fromEntries(templates.filter(t=>batchSceneSelection.has(t.id)).map(t=>[t.id,batchScenes(t).map(scene=>scene.id)]));
  const body = {ids:[...selectedIds],input:input.trim(),output:output.trim(),settings,limit:Number(limit),scene_selection,...nasExport.selection('workbench',templates)};
  if (tempConflictExcluded.length) body.excluded_paths = [...tempConflictExcluded];
  if (Object.keys(tempNameOverrides).length) body.name_overrides = {...tempNameOverrides};
  return body;
}
function updateWorkflow() {
  if(page!=='workbench')return;
  paintBatchInspection();
  const templates=chosenTemplates();
  const totalScenes=templates.reduce((sum,t)=>sum+batchScenes(t).length,0);
  const sceneSummary=$('#batch-scenes-summary');
  if(sceneSummary)sceneSummary.textContent=templates.some(t=>batchSceneSelection.has(t.id))?`已选 ${totalScenes} 个场景`:'全部可导出场景';
  const selectedCount=settings.export_scope==='selected'?pickedForExport().length:Math.max(0,artworkTotal-artworkSkipped);
  const count=limit>0?Math.min(selectedCount,limit):selectedCount;
  const summary=$('#workflow-summary');
  if(summary)summary.innerHTML=`<b>${selectedIds.size} 个模板 <span>·</span> ${selectedCount} 张待套印花</b><small>${totalScenes&&count?`预计导出 ${totalScenes*count} 张图片`:'选择模板和印花后，这里显示导出数量'}${output?' · 已设置保存位置':''}</small>`;
  if(workflowStep===4&&nasExport.enabled)nasExport.preview(output.trim()&&templates.length&&input.trim()?batchBody():null);
  const complete=[selectedIds.size>0&&![...selectedIds].some(id=>dirty.has(id)),!!input.trim()&&artworkTotal>0,selectedIds.size===1&&selectedIds.has(selectedId)&&!!state.task?.preview?.length&&state.task.preview.length===editorScenes().length&&state.task.preview_template_id===selectedId&&!previewChanged(),false];
  document.querySelectorAll('.workflow-step').forEach((button,i)=>{button.classList.toggle('complete',complete[i]);button.querySelector('.step-number').innerHTML=complete[i]&&workflowStep!==i+1?icon('check'):String(i+1);});
  document.querySelectorAll('[data-action="open-output"]').forEach(button=>button.disabled=!(activeOutput()||output.trim()));
  document.querySelectorAll('[data-fit-choice]').forEach(button=>{const selected=button.dataset.fitChoice===settings.fit;button.classList.toggle('selected',selected);button.setAttribute('aria-pressed',String(selected));});
  if($('#naming-example'))$('#naming-example').textContent=namingExample();
  updateAdvancedSummary();
  updateNamingRuleWarning();
}
function previewChanged() {
  return !displayedPreview||displayedPreview.key!==currentPreviewKey(previewAllScenes)||displayedPreview.preview_quality!=='full';
}
function renderPreviewModes(){
  return `<div class="preview-modes" role="group" aria-label="预览模式"><button type="button" data-action="preview-single" aria-pressed="${!previewAllScenes}" data-edit>单张预览</button><button type="button" data-action="preview" aria-pressed="${previewAllScenes}" data-edit>整套预览</button></div>`;
}
function options(values, selected) { return values.map(([value,label])=>`<option value="${value}" ${value===selected?'selected':''}>${label}</option>`).join(''); }
function renderScenes(template) {
  const scenes = scenesFor(template);
  const warnings = template.warnings || [];
  const retryThumbnail = !template.stale && scenes.some(scene => !scene.thumbnail);
  const retryButton = retryThumbnail ? '<button data-action="refresh-template" data-edit>重新生成缩略图</button>' : '';
  const warningNotice = warnings.length ? `<div class="notice warning"><ul class="warning-list">${warnings.map(w=>`<li>${escapeHTML(typeof w==='string'?w:JSON.stringify(w))}</li>`).join('')}</ul>${retryButton}</div>` : '';
  return `${template.stale?'<div class="notice warning"><span>PSD 文件已有变化，请重新导入并核对场景设置。</span><button data-action="refresh-template" data-edit>重新导入</button></div>':''}${warningNotice}<p class="field-help">拖动左侧手柄调整导出顺序，保存后生效；原 PSD 不变。</p><div class="scene-list">${scenes.map((scene,index)=>`<article data-scene-id="${attr(scene.id)}" class="scene ${scene.mode==='skip'?'scene-muted':''}"><button class="scene-drag-handle" draggable="true" data-drag-scene="${attr(scene.id)}" data-edit title="拖动调整导出顺序，也可用上下方向键" aria-label="拖动场景 ${attr(scene.name)}">⠿</button><button class="scene-thumb" ${scene.thumbnail?`data-image="${attr(scene.thumbnail)}" data-title="${attr(scene.name)}"`:'disabled'} aria-label="查看 ${attr(scene.name)} 场景">${scene.thumbnail?`<img src="${attr(scene.thumbnail)}" alt="${attr(scene.name)}" loading="lazy">`:'PSD'}</button><div><div class="scene-title"><strong><small class="export-position">${scene.mode==='skip'?'不导出':'导出 '+String(scenes.slice(0,index+1).filter(s=>s.mode!=='skip').length).padStart(2,'0')}</small>场景 ${escapeHTML(scene.name)}</strong><select aria-label="${attr(scene.name)} 导出方式" data-scene-mode="${attr(scene.id)}" data-edit>${options([['replace','换图'],['fixed','固定'],['skip','不导出']],scene.mode||'replace')}</select></div><div class="scene-path">${scene.mode==='replace'?`已选 ${scene.targets?.length||0} 个印花图层`:scene.mode==='fixed'?'保留当前场景原样':'跳过此场景'}</div><details ${scene.mode==='replace'&&!(scene.targets?.length)?'open':''}><summary>印花图层 · 手动调整</summary><div class="target-list">${(scene.candidates||[]).map(candidate=>`<label><input type="checkbox" data-target-scene="${attr(scene.id)}" value="${attr(candidate.id)}" ${(scene.targets||[]).map(String).includes(String(candidate.id))?'checked':''} data-edit><span>${escapeHTML(candidate.path||candidate.name)}${candidate.linked?' · 关联图层':''}</span></label>`).join('')||'<span class="muted">没有可选的智能对象，请检查 PSD。</span>'}</div></details></div></article>`).join('')||empty('没有可用场景','请检查 PSD 或重新导入。')}</div><div class="scene-controls"><small>${dirty.has(template.id)?'<span class="unsaved">● 场景设置尚未保存</span>':'场景设置已与模板同步'}</small><button data-action="save-template" data-edit>保存场景设置</button></div>`;
}
function overviewPageExclusion(files){
  // With an untouched page, the highlighted preview is the image to exclude.
  return files.some(file=>file.path===source)&&!files.some(file=>overviewSelected.has(file.path))?source:null;
}
function renderOverviewQuickControls(){
  const label=overviewPageExclusion(samplePage().files)?'反选本页（跳过当前）':'反选本页';
  return `<div class="selection-toolbar overview-quick"><strong>总览选图 · ${overviewSelected.size} 张</strong><label><input type="checkbox" data-overview-current ${overviewSelected.has(source)?'checked':''} data-edit>当前印花加入总览</label><button type="button" data-action="overview-invert-page" data-edit>${label}</button></div>`;
}
function renderOverviewControls(){
  if(!overviewOpen)return '';
  const scenes=currentTemplate()?scenesFor(currentTemplate()).filter(s=>s.mode!=='skip'):[];
  if(overviewScene>=scenes.length)overviewScene=0;
  return `<div class="overview-controls overview-drawer"><div class="overview-options"><p>${workflowStep===3?'在左侧「总览选图」勾选或反选。' : '在“选择印花”右上角勾选「总览」，或直接添加图片。 '}每张印花使用下方选定的同一个场景，最多选 100 张。</p><div class="overview-actions"><button data-action="overview-add" data-edit>添加图片</button><button data-action="overview-page" data-edit>选择当前页</button><button data-action="overview-invert" title="反选当前文件夹中未被排除的印花以及手动添加的图片" data-edit>反选全部</button><button data-action="overview-clear" data-edit>清空</button></div><label>要对比的轮播图<select id="overview-scene" data-edit>${scenes.map((scene,index)=>`<option value="${index}" ${index===overviewScene?'selected':''}>导出 ${String(index+1).padStart(2,'0')} · ${escapeHTML(scene.name)}</option>`).join('')}</select></label><div class="overview-selected-list">${[...overviewSelected].map(path=>`<button data-overview-remove="${attr(path)}" title="${attr(path)}" data-edit>${escapeHTML(path.split(/[\\/]/).slice(-2).join('/'))} ×</button>`).join('')||'<small>尚未选择印花，最多 100 张。</small>'}</div><button class="primary" data-action="overview-many" ${overviewSelected.size?'':'disabled'} data-edit>生成总览图 · ${overviewSelected.size} 张</button></div></div>`;
}
function renderPreviews() {
  const overview=state.task?.overview;
  const hasOverview=Boolean(overview&&overview.template_id===selectedId);
  const showOverview=hasOverview&&previewView==='overview';
  const views=hasOverview?`<div class="preview-views" role="group" aria-label="右侧显示内容"><button data-preview-view="scenes" aria-pressed="${!showOverview}">场景预览</button><button data-preview-view="overview" aria-pressed="${showOverview}">总览图</button></div>`:'';
  if(showOverview){
    return views+`<div class="overview-result"><div><strong>${escapeHTML(overview.title)}</strong><button data-action="overview-save" data-edit>保存总览图</button></div><button class="overview-image" data-image="${attr(overview.url)}" data-title="${attr(overview.title)}"><img src="${attr(overview.url)}" alt="${attr(overview.title)}"></button><small>共 ${overview.count} 张 · 修改选择或参数后请重新生成</small></div>`;
  }
  const previews = displayedPreview?.preview||[];
  const placement = [...new Set((displayedPreview?.preview_fit||[]).map(info=>info.reason))].join('；');
  const status='<div id="preview-status" class="preview-live-status" role="status" aria-live="polite"></div>';
  if(!previews.length){
    return views+status+`<div class="preview-empty"><span class="preview-symbol" aria-hidden="true">${icon('image')}</span><strong>在这里检查套图效果</strong><p>进入“确认效果”后自动加载，调整时同步更新。</p></div>`;
  }
  const fit=placement?`<p class="field-help preview-placement" title="${attr(placement)}">适配方式：${escapeHTML(placement)}</p>`:'';
  const metaBar=`<div class="preview-meta-bar">${status}${fit}</div>`;
  const tiles=previews.map(p=>`<button class="preview-tile" data-image="${attr(p.url)}" data-title="${attr(p.name)}"><img src="${attr(p.url)}" alt="${attr(p.name)}"><span>${escapeHTML(p.name)}</span></button>`).join('');
  return views+metaBar+`<div class="preview-gallery"><div class="preview-grid ${previews.length===1?'single-preview':''}" data-preview-source="${attr(displayedPreview.preview_source)}" data-preview-quality="${attr(displayedPreview.preview_quality)}" data-preview-task="${attr(displayedPreview.task_id)}" data-preview-scene="${displayedPreview.allScenes?'all':previews[0].scene_index}" data-preview-current="false">${tiles}</div></div>`;
}
function updatePreviewContent(){
  const container=$('#preview-content');if(!container)return;
  const top=container.querySelector('.preview-gallery')?.scrollTop||0;
  container.innerHTML=renderPreviews();
  const gallery=container.querySelector('.preview-gallery');if(gallery)gallery.scrollTop=top;
  paintPreviewStatus();
}
function showPreviewView(view){
  if(view===previewView)return;
  previewView=view;updatePreviewContent();updateLocks();
}
function paintPreviewStatus(){
  $('[data-action="preview-single"]')?.setAttribute('aria-pressed',String(!previewAllScenes));
  $('[data-action="preview"]')?.setAttribute('aria-pressed',String(previewAllScenes));
  const element=$('#preview-status');if(!element)return;
  const matches=displayedPreview&&displayedPreview.key===currentPreviewKey(previewAllScenes);
  const current=!!matches&&(!editorDesired||displayedPreview.key===editorDesired.key&&displayedPreview.preview_quality===editorDesired.quality);
  const updating=!!editorFlight||editorPending;
  const oldName=displayedPreview?.preview_source?.split(/[\\/]/).pop()||'';
  const following=displayedPreview?.preview_quality==='draft'&&displayedPreview.baseKey===editorKey()&&editorDesired?.quality==='draft';
  element.classList.toggle('updating',updating||!!displayedPreview&&!current);
  const scope=previewAllScenes?'整套预览':'单张预览';
  element.textContent=current?(displayedPreview.preview_quality==='draft'?'快速预览 · 停止调整后自动精修':`${scope} · 与当前设置一致`):displayedPreview?(following?'正在跟随调整 · 显示最近一次快速预览':matches&&displayedPreview.preview_quality==='draft'?'正在精修 · 暂显示快速预览':`${updating?'更新中':'设置已改变'} · 暂显示上一结果：${oldName}`):updating?`正在准备${scope}…`:'';
  const grid=$('.preview-grid');if(grid)grid.dataset.previewCurrent=String(current);
}
function renderTemplates() {
  return heading('模板管理','将 PSD 作为模板导入，逐场景确认印花位置。', '<button class="primary" data-action="import" data-edit>＋ 导入 PSD</button>') + (state.templates.length ? `<div class="catalog-grid">${state.templates.map(t=>`<article class="card catalog-tile"><div class="catalog-cover">${t.scenes?.find(s=>s.thumbnail)?`<img src="${attr(t.scenes.find(s=>s.thumbnail).thumbnail)}" alt="${attr(t.name)} 场景缩略图" loading="lazy">`:'PSD 模板'}</div><h3>${escapeHTML(t.name)}</h3><p title="${attr(t.path)}">${escapeHTML(t.path)}</p><footer><span class="badge">${t.scenes?.length||0} 个场景 · ${t.compatibility?.status==='blocked'?'暂不能套图':t.compatibility?.status==='ready'?'检查通过':t.compatibility?.status==='review'?'需核对效果':'待检查'}</span><div class="actions"><button data-open-template="${attr(t.id)}">配置</button><button class="text error-text" data-remove-template="${attr(t.id)}" data-edit>移除</button></div></footer>${t.warnings?.length?`<p class="field-help error-text">有 ${t.warnings.length} 条扫描提示，打开配置查看。</p>`:''}</article>`).join('')}</div>` : `<section class="card">${empty('导入第一个模板','支持一次选择多个 PSD 文件，导入后会自动扫描场景和候选印花。','<button class="primary" data-action="import" data-edit>选择 PSD 文件</button>')}</section>`);
}
function historyPath(h) { return h.path || h.manifest || h.manifest_path || ''; }
function failedRetryAction(h,index){
  if(!h.counts?.failed || h.kind&&h.kind!=='flat_batch' || h.contract_batch_id || !historyPath(h))return '';
  return '<button type="button" data-retry-failed="'+index+'" data-edit>仅重跑失败项</button>';
}
function failureDetails(h){
  const rows=h.failure_samples||[];
  if(!rows.length)return '';
  return '<details><summary>查看失败原因</summary>'+rows.map(row=>'<p>'+escapeHTML(row.source)+' · '+escapeHTML(row.error)+'</p>').join('')+'</details>';
}
function closeHistoryMenu(restoreFocus=false) {
  if (!historyMenuState) return;
  const {trigger, menu, onDocClick, onKeyDown, onViewportChange} = historyMenuState;
  historyMenuState = null;
  document.removeEventListener('pointerdown', onDocClick, true);
  document.removeEventListener('keydown', onKeyDown, true);
  window.removeEventListener('resize', onViewportChange);
  window.removeEventListener('scroll', onViewportChange, true);
  menu.remove();
  if (trigger?.isConnected) {
    trigger.setAttribute('aria-expanded', 'false');
    if (restoreFocus) trigger.focus({preventScroll:true});
  }
}
function openHistoryMenu(trigger, index) {
  const same = historyMenuState && historyMenuState.trigger === trigger;
  closeHistoryMenu();
  if (same) return;
  const entry = state.history[index];
  if (!entry) return;
  const cleanup = batchDeletion.button(entry);
  if (!cleanup) return;
  const menu = document.createElement('div');
  menu.id = 'history-more-menu';
  menu.className = 'v15-popover-menu';
  menu.setAttribute('role', 'menu');
  menu.innerHTML = cleanup;
  for (const item of menu.querySelectorAll('button')) item.setAttribute('role', 'menuitem');
  menu.style.visibility = 'hidden';
  document.body.append(menu);
  const tRect = trigger.getBoundingClientRect();
  const mRect = menu.getBoundingClientRect();
  const margin = 8;
  const openUp = tRect.bottom + mRect.height + margin > window.innerHeight && tRect.top - mRect.height - margin >= margin;
  const top = openUp ? Math.max(margin, tRect.top - mRect.height - 6) : Math.min(window.innerHeight - mRect.height - margin, tRect.bottom + 6);
  const left = Math.max(margin, Math.min(window.innerWidth - mRect.width - margin, tRect.right - mRect.width));
  menu.style.top = `${Math.round(top)}px`;
  menu.style.left = `${Math.round(left)}px`;
  menu.style.visibility = 'visible';
  trigger.setAttribute('aria-expanded', 'true');
  menu.addEventListener('click', async (event) => {
    const del = event.target.closest('[data-delete-batch]');
    if (!del) return;
    closeHistoryMenu();
    await batchDeletion.open(del.dataset.deleteBatch);
  });
  const onDocClick = (event) => {
    if (!menu.contains(event.target) && !trigger.contains(event.target)) closeHistoryMenu();
  };
  const onKeyDown = (event) => {
    if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeHistoryMenu(true); }
  };
  const onViewportChange = () => closeHistoryMenu();
  document.addEventListener('pointerdown', onDocClick, true);
  document.addEventListener('keydown', onKeyDown, true);
  window.addEventListener('resize', onViewportChange);
  window.addEventListener('scroll', onViewportChange, true);
  historyMenuState = {index, trigger, menu, onDocClick, onKeyDown, onViewportChange};
  menu.querySelector('button')?.focus({preventScroll:true});
}
function renderHistoryRow(h,i) {
  const path=historyPath(h);
  const complete=['done','已完成'].includes(h.status);
  const name=escapeHTML(h.name||h.id||`批次 ${i+1}`);
  const directory=escapeHTML(h.nas?.sourceDirectory||h.output||path);
  const date=h.created||h.created_at;
  const status=escapeHTML(h.nas?nasExport.label(h.nas):statusLabel(h.status||'saved'));
  const counts=h.counts?`成功 ${escapeHTML(h.counts.success||0)} · 失败 ${escapeHTML(h.counts.failed||0)}`:
    `${escapeHTML(h.completed??h.progress??'—')} / ${escapeHTML(h.total??'—')}`;
  const open=path?`<button data-result-path="${attr(path)}">打开结果</button>`:'';
  const resume=`<button data-resume="${i}" data-edit ${path?'':'disabled'}>${complete?'检查并续跑':'继续批次'}</button>`;
  const cleanup=batchDeletion.button(h);
  const more=cleanup?`<button type="button" class="history-more-trigger" data-history-more="${i}" aria-haspopup="menu" aria-expanded="false">更多 ▾</button>`:'';
  return `<tr><td><strong>${name}</strong><div class="path-text muted">${directory}</div>${date?`<small>${formatTime(date)}</small>`:''}</td>
    <td><span class="badge ${complete?'success':''}">${status}</span></td><td>${counts}${failureDetails(h)}</td>
    <td><div class="history-actions">${failedRetryAction(h,i)}${h.nas?nasExport.actions(h.nas):open+resume}${more}</div></td></tr>`;
}
function renderHistory() {
  const rows = state.history.map(renderHistoryRow).join('');
  const table = '<div class="table-scroll"><table><thead><tr><th>批次 / 保存位置</th><th>状态</th><th>处理结果</th><th>操作</th></tr></thead><tbody>'+rows+'</tbody></table></div>';
  return heading('批次记录','查看已有批次，继续尚未完成的导出。')+
    '<section class="card">'+(rows?table:empty('还没有批次记录','开始批量套图后，记录会显示在这里。中断的批次可以继续处理。'))+'</section>';
}
let archivedCaches=null;
function archiveControls(){
  if(archivedCaches===null)return '<button data-cache-list>查看归档</button>';
  const rows=archivedCaches.map(item=>'<li><span>'+escapeHTML(item.name)+' · '+bytes(item.bytes)+'</span><button data-cache-restore="'+attr(item.key)+'" data-edit>恢复</button><button data-cache-purge="'+attr(item.key)+'" data-edit>删除归档</button></li>').join('');
  return '<button data-cache-collapse>收起归档</button>'+(rows?'<ul class="cache-archive-list">'+rows+'</ul>':'<small>暂无已归档的模板缓存</small>');
}
function renderCache() {
  const cache = state.cache || {}, used = Number(cache.bytes)||0, quota = Number(cache.limit_bytes)||0;
  const percent = quota ? Math.min(100, used/quota*100) : 0;
  return heading('缓存管理','复用已处理的模板，加快下一次预览和导出。') + `<section class="card"><header><h2>本地缓存空间</h2><span class="badge">${cache.entries?.length||0} 项</span></header><div class="card-body"><div class="cache-overview"><div><div class="cache-amount">${bytes(used)} <small>/ ${bytes(quota)}</small></div><progress value="${percent}" max="100" aria-label="缓存使用比例"></progress><p>超过容量时，优先清理最近较少使用的缓存。</p></div><div><label for="cache-limit">缓存容量上限 · GB</label><div class="field-row"><input type="number" id="cache-limit" min="0.1" max="1000" step="0.1" value="${quota?(quota/1073741824).toFixed(1):'10'}" data-edit><button data-action="cache-limit" data-edit>保存上限</button></div></div></div><div class="cache-actions"><small>清理会保留正在使用的缓存。下次使用模板时可重新生成。</small><button class="danger-outline" data-action="cache-clean" data-edit>清理未使用缓存</button></div></div></section><section class="card cache-table"><header><h2>缓存项目</h2></header>${cache.entries?.length?`<div class="table-scroll"><table><thead><tr><th>模板</th><th>占用</th><th>最近使用</th><th>状态</th><th>操作</th></tr></thead><tbody>${cache.entries.map(e=>`<tr><td>${escapeHTML(e.name||e.key)}</td><td>${bytes(e.bytes)}</td><td>${formatTime(e.last_used)}</td><td><span class="badge ${e.active?'active':''}">${e.active?'使用中':'可清理'}</span></td><td>${e.active?'—':'<button data-cache-archive="'+attr(e.key)+'" data-edit>归档</button>'}</td></tr>`).join('')}</tbody></table></div>`:empty('暂无缓存','预览或批量处理模板后，这里会显示缓存占用。')}<div class="cache-archive-actions">${archiveControls()}</div></section>`;
}
function formatTime(value) { if (!value) return '—'; const date = new Date(typeof value==='number'?value*1000:value); return Number.isNaN(date.getTime())?escapeHTML(value):escapeHTML(date.toLocaleString('zh-CN',{hour12:false})); }
function statusLabel(status) { return {idle:'准备就绪',running:'处理中',paused:'已暂停',stopping:'正在停止',done:'已完成',failed:'处理失败',saved:'已保存',stopped:'已停止',interrupted:'已中断'}[status]||status; }
function updateQueueCount() {
  const count=(state.queue?.jobs||[]).filter(j=>['pending','running','uploading','waiting_excel'].includes(queueDisplayStatus(j))).length;
  document.querySelectorAll('[data-queue-count]').forEach(badge=>{
    badge.hidden=!count;
    if(badge.textContent!==String(count))badge.textContent=String(count);
  });
}
function renderTask() {
  const container = $('#task-panel'); if (!container) return;
  container.hidden=page==='progress'||page==='draft';if(container.hidden)return;
  const task = state.task || {status:'idle'}, active = activeStatuses.includes(task.status);
  if(task.queue_id){
    const job=state.queue?.jobs.find(j=>j.id===task.queue_id);
    if(page==='queue' && !(task.error && job?.status==='running')){
      container.innerHTML='';lastTaskSignature='';return;
    }
    if(page!=='queue'){
      const text=task.error||job?.message||(active?task.message:'本组已完成');
      const markup=`<div class="queue-notice" role="status"><strong>任务队列</strong><span>${escapeHTML(text)}</span><button data-page="queue" class="text">查看队列 →</button></div>`;
      if(lastTaskSignature!==markup||!container.innerHTML)container.innerHTML=markup;
      lastTaskSignature=markup;return;
    }
  }
  if(editorEnabled&&['editor','preview'].includes(task.kind)){container.innerHTML='';lastTaskSignature='';return;}
  if(page==='workbench'&&task.kind==='overview'&&task.status==='done'&&task.overview?.template_id===selectedId){
    container.innerHTML='';lastTaskSignature='';return;
  }
  const signature = JSON.stringify([task,state.history.find(h=>task.nasExportId&&h.nas?.exportId===task.nasExportId)?.nas?.status]);
  if(signature===lastTaskSignature && container.innerHTML) return;
  lastTaskSignature=signature;
  if(task.status==='done') {
    const adjustment=['adjust_preview','adjust_export','adjust_batch'].includes(task.kind);
    const message=task.message?.includes('停止')?task.message:task.kind==='adjust_preview'?'图片预览已生成':adjustment?'图片处理任务已完成':task.kind==='editor'?'印花编辑已就绪':task.kind==='preview'?'预览已生成':task.kind==='scan'?'模板已导入':'本次套图已处理完成';
    container.innerHTML=`<div class="completion-bar"><span>✓ ${escapeHTML(message)}</span>${['adjust_export','adjust_batch'].includes(task.kind)?'<div class="actions"><button class="text" data-action="adjust-open-output">打开输出文件夹 ↗</button><button class="text" data-action="adjust-use-for-mockup">直接用此结果去套图 ↗</button></div>':task.nasExportId?nasExport.actions(state.history.find(h=>h.nas?.exportId===task.nasExportId)?.nas||{exportId:task.nasExportId}):task.kind==='batch'?'<button class="text" data-action="open-output">打开保存文件夹 ↗</button>':''}</div>`;
    return;
  }
  if (task.status === 'idle') { container.innerHTML=''; return; }
  const progress = Number(task.progress)||0, total = Number(task.total)||0;
  container.innerHTML = `<section class="card task-card" aria-label="任务进度"><header><div class="task-status"><h2>${task.kind==='scan'?'扫描模板':task.kind==='preview'?'生成预览':'当前任务'}</h2><span class="badge ${task.status==='failed'?'failed':task.status==='done'?'success':task.status==='running'?'uploading':''}">${statusLabel(task.status)}</span></div><small>${total?`${Math.round(progress/total*100)}%`:active?'请稍候':''}</small></header><div class="task-body"><p class="task-message ${task.error?'error-text':''}" role="status">${escapeHTML(task.error||task.message||statusLabel(task.status))}</p><div class="task-meter"><progress max="${total||1}" ${total||!active?`value="${total?Math.min(progress,total):task.status==='done'?1:0}"`:''} aria-label="任务进度"></progress><small>${progress} / ${total||'—'}</small></div><div class="task-footer"><small>${task.status==='paused'?'任务已暂停，点击继续可接着处理。':task.status==='stopping'?'正在结束当前处理，请等待。':active?'处理期间，模板和导出参数暂时锁定。':'任务记录保留在本次会话中。'}</small><div class="actions">${task.status==='running'&&['batch','adjust_batch'].includes(task.kind)?'<button data-control="pause">暂停</button>':''}${task.status==='paused'?'<button data-control="resume" class="primary">继续</button>':''}${['running','paused'].includes(task.status)?'<button data-control="stop" class="danger-outline">停止</button>':''}</div></div>${task.results?.length?`<details class="results-detail"><summary>查看处理结果 · ${task.results.length} 项</summary><ul>${task.results.slice(-100).map(r=>`<li>${escapeHTML(typeof r==='string'?r:r.message||r.path||r.output||r.name||JSON.stringify(r))}</li>`).join('')}</ul></details>`:''}</div></section>`;
}
function updateLocks() {
  artworkAdjust.locks();
  if(page==='queue') taskQueue.sync();
  const batchBlocked=chosenTemplates().some(t=>!batchScenes(t).length||batchCompatibilityBlocked(t));
  const fixed=editorScenes()[editorSceneIndex]?.mode==='fixed';
  $('#placement-stage')?.classList.toggle('locked',editorBlocked()||fixed);
  document.querySelectorAll('[data-edit]').forEach(element => {
    if(fixed&&(element.dataset.placement||element.hasAttribute('data-resize-artwork')||['placement-center','placement-reset','load-editor'].includes(element.dataset.action))){
      element.disabled=true;return;
    }
    if(element.dataset.action==='import'){element.disabled=!canImportPSD();return;}
    if(element.hasAttribute('data-overview-current')||element.dataset.action==='overview-invert-page'){
      element.disabled=artworkBlocked()||(element.hasAttribute('data-overview-current')?!source:artworkLoading||sampleLoading||!samplePage().files.length);
      return;
    }
    const previewMode=['preview','preview-single'].includes(element.dataset.action);
    const step4Field=Boolean(element.closest?.('[data-step-panel="4"]')&&element.matches?.('input,select'));
    const live=previewMode||element.closest?.('[data-step-panel="3"]')||element.hasAttribute('data-artwork');
    element.disabled = (step4Field||element.hasAttribute('data-artwork')||element.hasAttribute('data-sample-artwork')||element.hasAttribute('data-sample-step')?artworkBlocked():live?editorBlocked():blocked()) || (previewMode&&artworkLoading) || (['overview-set','overview-many'].includes(element.dataset.action)&&compatibilityBlocked(currentTemplate())) || (['batch','enqueue'].includes(element.dataset.action)&&settings.export_scope==='selected'&&!pickedForExport().length) || (['batch','enqueue'].includes(element.dataset.action)&&batchBlocked) || (element.dataset.action==='overview-many'&&!overviewSelected.size) || (element.dataset.action==='overview-invert'&&(artworkLoading||!artworkTotal&&!overviewAdded.size||artworkTotal-overviewSelected.size>100)) || (element.dataset.action==='overview-set'&&!source) || (element.hasAttribute('data-dimension') && settings.width===0 && settings.height===0) || (element.hasAttribute('data-needs-artworks') && artworkLoading) || (element.dataset.action==='artworks-prev' && (artworkLoading || artworkOffset===0)) || (element.dataset.action==='artworks-next' && (artworkLoading || artworkOffset+artworkPageSize()>=artworkMatched)) || ((element.hasAttribute('data-sample-artwork')||element.hasAttribute('data-sample-step'))&&artworkLoading) || (element.hasAttribute('data-sample-step')&&(artworkMatched===0||Number(element.dataset.sampleStep)<0&&sampleTargetIndex<=0||Number(element.dataset.sampleStep)>0&&sampleTargetIndex>=artworkMatched-1)) || (element.hasAttribute('data-resume') && !historyPath(state.history[Number(element.dataset.resume)]||{}));
  });
  document.querySelectorAll('[data-control]').forEach(element => { element.disabled = busyRequest; });
  updateWorkflow();
}
function setDraft(sceneId, mutate) {
  const template = currentTemplate(); if (!template) return;
  if (!sceneDraft.has(template.id)) sceneDraft.set(template.id,structuredClone(template.scenes||[]));
  const scene = sceneDraft.get(template.id).find(s=>String(s.id)===String(sceneId));
  if (scene) { mutate(scene); dirty.add(template.id); }
}
function moveScene(sourceId, targetId, after=false) {
  if(blocked()||sourceId===targetId)return;
  const template=currentTemplate();if(!template)return;
  const scenes=structuredClone(scenesFor(template));
  const from=scenes.findIndex(s=>String(s.id)===String(sourceId));
  if(from<0)return;
  const [scene]=scenes.splice(from,1), to=scenes.findIndex(s=>String(s.id)===String(targetId));
  if(to<0)return;
  scenes.splice(to+(after?1:0),0,scene);sceneDraft.set(template.id,scenes);dirty.add(template.id);
  renderPage();
}
function currentImageFitScale() {
  const img = $('#large-image');
  if (!img || !img.naturalWidth || !img.clientWidth) return 1;
  return img.clientWidth / img.naturalWidth;
}
function updateImageZoomLabel() {
  const img = $('#large-image'), label = $('#image-zoom-label'), stage = $('#image-stage');
  if (!label || !stage) return;
  if (imageZoomMode === 'fit') {
    const pct = img?.naturalWidth && img.clientWidth ? Math.round(img.clientWidth / img.naturalWidth * 100) : null;
    label.textContent = pct ? `适应 · ${pct}%` : '适应';
  } else {
    label.textContent = `${Math.round(imageZoom * 100)}%`;
  }
  const fitBtn = document.querySelector('[data-image-zoom="fit"]');
  const actualBtn = document.querySelector('[data-image-zoom="actual"]');
  if (fitBtn) fitBtn.setAttribute('aria-pressed', String(imageZoomMode === 'fit'));
  if (actualBtn) actualBtn.setAttribute('aria-pressed', String(imageZoomMode === 'actual'));
}
function applyImageZoom(mode, scale = 1, resetLabelOnly = false) {
  const img = $('#large-image'), stage = $('#image-stage');
  if (!img || !stage) return;
  imageZoomMode = mode;
  if (mode === 'fit') {
    imageZoom = 1;
    stage.dataset.zoomMode = 'fit';
    img.style.width = '';
    img.style.height = '';
    stage.scrollLeft = 0;
    stage.scrollTop = 0;
    if (resetLabelOnly) {
      const label = $('#image-zoom-label');
      if (label) label.textContent = '适应';
      const fitBtn = document.querySelector('[data-image-zoom="fit"]');
      const actualBtn = document.querySelector('[data-image-zoom="actual"]');
      if (fitBtn) fitBtn.setAttribute('aria-pressed', 'true');
      if (actualBtn) actualBtn.setAttribute('aria-pressed', 'false');
    } else {
      updateImageZoomLabel();
    }
    return;
  }
  const nw = img.naturalWidth || img.clientWidth || 1;
  const nh = img.naturalHeight || img.clientHeight || 1;
  const prevScrollRatioX = stage.scrollWidth > stage.clientWidth ? (stage.scrollLeft + stage.clientWidth / 2) / stage.scrollWidth : 0.5;
  const prevScrollRatioY = stage.scrollHeight > stage.clientHeight ? (stage.scrollTop + stage.clientHeight / 2) / stage.scrollHeight : 0.5;
  imageZoom = mode === 'actual' ? 1 : Math.max(0.2, Math.min(4, Math.round(scale * 1000) / 1000));
  stage.dataset.zoomMode = 'zoom';
  img.style.width = `${Math.max(1, Math.round(nw * imageZoom))}px`;
  img.style.height = `${Math.max(1, Math.round(nh * imageZoom))}px`;
  stage.scrollLeft = Math.max(0, Math.round(stage.scrollWidth * prevScrollRatioX - stage.clientWidth / 2));
  stage.scrollTop = Math.max(0, Math.round(stage.scrollHeight * prevScrollRatioY - stage.clientHeight / 2));
  updateImageZoomLabel();
}
function stepImageZoom(factor) {
  const base = imageZoomMode === 'fit' ? currentImageFitScale() : imageZoom;
  applyImageZoom('custom', base * factor);
}
function showImage(index) {
  imageIndex=Math.max(0,Math.min(imageItems.length-1,index));
  const item=imageItems[imageIndex];if(!item)return;
  const img=$('#large-image');
  applyImageZoom('fit', 1, true);
  img.src=item.url;img.alt=item.title||'套图大图预览';
  $('#image-title').textContent=`${item.title||'图片预览'} · ${imageIndex+1} / ${imageItems.length}`;
  $('#previous-image').disabled=imageIndex===0;$('#next-image').disabled=imageIndex===imageItems.length-1;
  if(img.complete&&img.naturalWidth)updateImageZoomLabel();
}
async function saveTemplate() {
  const template=currentTemplate(); if (!template) return;
  const scenes=scenesFor(template).map(({id,mode,targets,artwork_roles})=>({id,mode,targets:targets||[],artwork_roles:artwork_roles||{}}));
  const invalid=scenes.find(s=>s.mode==='replace'&&!s.targets.length);
  if(invalid) throw new Error('换图场景还未选择印花图层，请展开“印花图层”进行设置。');
  await request('/api/template',{id:template.id,scenes});
  dirty.delete(template.id); sceneDraft.delete(template.id);
}
function validateSettings() {
  const originalSize = settings.width===0 && settings.height===0;
  for (const [key,name,min,max] of [['width','宽度',16,8192],['height','高度',16,8192],['quality','质量',1,100],['ppi','PPI',1,2400]]) {
    if(originalSize && (key==='width'||key==='height')) continue;
    const value = settings[key];
    if (typeof value !== 'number' || !Number.isInteger(value) || value < min || value > max) throw new Error(`${name}请填写 ${min}–${max} 的整数。`);
  }
  if(!originalSize && settings.width*settings.height>32000000) throw new Error('导出总像素不能超过 3200 万，请减小宽度或高度。');
  for(const key of ['scale','offset_x','offset_y'])if(!Number.isFinite(settings[key])||settings[key]!==clampPlacement(key,settings[key]))throw new Error('缩放范围为 10–300%，位置范围为 -100–100%。');
  if (!Number.isInteger(settings.brightness) || Math.abs(settings.brightness) > 30) throw new Error('印花亮度请填写 -30～30 的整数。');
  if (!Number.isFinite(settings.rotation) || settings.rotation < -180 || settings.rotation > 180) throw new Error('角度微调请填写 -180～180 度的数字。');
  if (settings.naming && settings.naming.start !== undefined && (!Number.isInteger(settings.naming.start) || settings.naming.start < 1 || settings.naming.start > 999999)) throw new Error('起始编号请填写 1–999999 的整数。');
  if (!Number.isInteger(Number(limit)) || Number(limit)<0) throw new Error('处理上限请填写大于或等于 0 的整数。');
}
async function choose(kind) {
  const data = window.desktop?.choose ? await window.desktop.choose(kind) : await request('/api/choose',{kind});
  return Array.isArray(data) ? data : data?.paths || [];
}
function persistPreferences(snapshot=settings){
  clearTimeout(preferenceTimer);
  const cleanSettings = structuredClone(snapshot);
  delete cleanSettings.name_overrides;
  const body={...nasExport.preferences(),input:input.trim(),remember_output:rememberOutput,placement_scope:placementScope,settings:cleanSettings,limit:Number(limit)};
  if(output.trim()||outputPathEdited)body.output=output.trim();
  preferenceRequest=preferenceRequest.catch(()=>{}).then(async()=>{
    const result=await request('/api/preferences',body);
    if(result?.renderEngine&&typeof result.renderEngine==='object'){
      state.renderEngine=result.renderEngine;
      paintServiceStatus();
    }
    return result;
  });
  return preferenceRequest;
}
function saveFinishedEdit(){
  try{validateSettings();}catch(error){notify(error.message,true);return;}
  persistPreferences().catch(error=>notify('设置未能保存：'+error.message,true));
}
function savePreferences() {
  clearTimeout(preferenceTimer);
  preferenceTimer = setTimeout(async()=>{
    try { validateSettings(); } catch { return; }
    try { await persistPreferences(); }
    catch(error) { notify(`设置未能保存：${error.message}`,true); }
  },500);
}
async function loadArtworks(offset=0, resetSource=false, preservePages=false, refresh=false) {
  const token=++artworkRequest, folder=input.trim(), query=artworkSearch.trim(), size=artworkPageSize();
  if(folder!==artworkFolder){artworkTotal=0;artworkSkipped=0;artworkMatched=0;}
  artworkOffset=offset; artworkFolder=folder; artworkError=''; artworkLoading=!!folder;
  artworkFiles=[]; artworkExcluded=[]; artworkExcludedTotal=0;
  artworkExcludedDirs={dir_count:0,image_count:0,dirs:[]}; artworkFilteredDuplicates=[]; artworkFilteredDuplicatesTotal=0;
  if(!preservePages||resetSource||refresh){artworkPages.clear();artworkIndices.clear();sampleIndex=-1;sampleTargetIndex=-1;sampleRequest++;sampleLoading=false;}
  if(resetSource){source='';overviewSelected.clear();overviewAdded.clear();showPreviewView('scenes');}
  const paint=()=>{if($('#artwork-browser')) { $('#artwork-browser').innerHTML=renderArtworks(); $('#artwork-browser').setAttribute('aria-busy',String(artworkLoading)); } updateLocks();};
  paint();
  if(!folder) { namingGuard.reset(); renderPage(); return; }
  try {
    const data=await request('/api/artworks',{
      folder,offset,limit:size,exclude:settings.input_exclude,query,skipped:skippedArtworks(),
      recursive:settings.input_recursive!==false,
      exclude_junk_dirs:settings.exclude_junk_dirs!==false,
      junk_dir_keywords:settings.junk_dir_keywords,
      prefer_png_over_jpg:settings.prefer_png_over_jpg!==false,
      restored_duplicates:settings.restored_duplicate_artworks||[],
      refresh:Boolean(refresh),
    });
    if(token!==artworkRequest || input.trim()!==folder || query!==artworkSearch.trim())return;
    if(Number.isFinite(data.thumb_epoch) && data.thumb_epoch>artworkThumbEpoch)artworkThumbEpoch=data.thumb_epoch;
    artworkFiles=data.files||[]; artworkExcluded=data.excluded||[]; artworkExcludedTotal=data.excluded_total??data.excluded_count??artworkExcluded.length;
    artworkMatched=data.total||0;
    artworkTotal=data.total_all??artworkMatched; artworkSkipped=data.skipped_count||0; artworkOffset=data.offset??offset;
    artworkExcludedDirs=data.excluded_dirs_summary||{dir_count:0,image_count:0,dirs:[]};
    artworkFilteredDuplicates=data.auto_filtered_duplicates||[];
    artworkFilteredDuplicatesTotal=data.filtered_duplicates_total??data.auto_filtered_duplicates_count??artworkFilteredDuplicates.length;
    artworkPages.set(artworkOffset,artworkFiles);artworkFiles.forEach((file,i)=>artworkIndices.set(file.path,artworkOffset+i));
    if(!source && artworkFiles.length)source=artworkFiles[0].path;
    sampleIndex=artworkIndices.get(source)??-1;sampleTargetIndex=sampleIndex;
    namingGuard.schedulePreflight(120);
  } catch(error) { if(token!==artworkRequest)return; artworkError=error.message; }
  finally { if(token===artworkRequest) { artworkLoading=false;paint();updateSampleSelection();observeEditor(); } }
}
async function handleAction(name) {
  if(name==='open-engine-settings'){
    workflowStep=4;
    if(page!=='workbench')navigate('workbench');
    else renderPage();
    requestAnimationFrame(()=>{
      const panel=$('#engine-performance-panel');
      const target=panel?.querySelector('[data-engine-choice][aria-pressed="true"]')||$('[data-setting="engine_mode"]');
      if(panel)panel.scrollIntoView({block:'center',behavior:'auto'});
      if(target)target.focus({preventScroll:true});
    });
    return;
  }
  if(name==='adjust-open-output'){try{await artworkAdjust.openOutput();}catch(error){notify(error.message,true);}return;}
  if(name==='adjust-use-for-mockup'){try{await artworkAdjust.useLatestOutputForMockup();}catch(error){notify(error.message,true);}return;}
  if(name==='load-editor'){if(editorBlocked())return;editorEnabled=true;editorAttemptKey='';editorBaseKey='';queueEditorPreview(false);return;}
  if(name==='placement-center'||name==='placement-reset'){if(editorBlocked())return;placement.offset_x=0;placement.offset_y=0;if(name==='placement-reset')placement.scale=100;paintEditor();savePreferences();queueEditorPreview(false);return;}
  if(name==='overview-invert-page'){
    if(artworkBlocked()||artworkLoading||sampleLoading)return;
    const {files}=samplePage();
    if(!files.length)return;
    const excluded=overviewPageExclusion(files),selected=new Set(overviewSelected);
    for(const {path} of files){
      if(selected.has(path))selected.delete(path);
      else if(path!==excluded)selected.add(path);
    }
    if(selected.size>100){notify('本页反选后超过总览上限 100 张，请先清除部分总览勾选。',true);return;}
    overviewSelected=selected;overviewOpen=true;renderPage();return;
  }
  if(name==='preview'||name==='preview-single'){
    if(editorBlocked()||artworkLoading)return;
    try{
      validateSettings();
      if(!selectedId)throw new Error('请先导入并选择模板。');
      if(!source.trim()&&!input.trim())throw new Error('请选择一张预览印花，或填写印花文件夹。');
      if(dirty.has(selectedId))throw new Error('请先保存当前模板的场景设置。');
      previewAllScenes=name==='preview';editorEnabled=true;showPreviewView('scenes');queueEditorPreview(false);
    }catch(error){notify(error.message,true);}
    return;
  }
  if (name==='go-templates') { navigate('templates'); return; }
  if (name==='open-output') {
    try {
      const target=activeOutput()||output.trim();
      if(!target)throw new Error('请先选择保存文件夹。');
      if(!activeStatuses.includes(state.task.status))await persistPreferences();
      if(window.desktop?.openOutput)await window.desktop.openOutput(target);
      else await request('/api/open-output',{path:target});
    }
    catch(error) { notify(error.message,true); }
    return;
  }
  if (name==='import') {
    if(!canImportPSD())return;
    try {
      const paths=await choose('psd');
      if(paths.length){
        const paused=pausedBatch();
        if(paused)notify('正在导入新 PSD，当前批次保持暂停');
        const result=await action('/api/scan',{paths},paused?'':'开始扫描 PSD 模板');
        if(result?.imported)notify(`已导入 ${result.imported} 个新 PSD，可用于下一批`);
      }
    } catch(error){notify(error.message,true);}
    return;
  }
  if (blocked()) return;
  try {
    if(name==='pick-page'){const files=workflowStep===3?samplePage().files:artworkFiles;settings.selected_artworks=[...new Set([...pickedArtworks(),...files.map(f=>f.path)])];renderPage();savePreferences();return;}
    if(name==='pick-clear'){settings.selected_artworks=[];renderPage();savePreferences();return;}
    if(name==='overview-toggle'){overviewOpen=!overviewOpen;renderPage();}
    if(name==='overview-add'){
      const paths=await choose('images');
      const selected=new Set([...overviewSelected,...paths]);
      if(selected.size>100)throw new Error('一次最多选择 100 张印花');
      paths.forEach(path=>overviewAdded.add(path));
      overviewSelected=selected;overviewOpen=true;renderPage();
    }
    if(name==='overview-invert'){
      busyRequest=true;updateLocks();
      const result=await request('/api/overview-invert',{
        folder:input.trim(),exclude:settings.input_exclude,added:[...overviewAdded],selected:[...overviewSelected],
        recursive:settings.input_recursive!==false,
        exclude_junk_dirs:settings.exclude_junk_dirs!==false,
        junk_dir_keywords:settings.junk_dir_keywords,
        prefer_png_over_jpg:settings.prefer_png_over_jpg!==false,
        restored_duplicates:settings.restored_duplicate_artworks||[],
      });
      overviewSelected=new Set(result.selected);renderPage();
    }
    if(name==='overview-clear'){overviewSelected.clear();overviewAdded.clear();renderPage();}
    if(name==='overview-page'){
      const files=workflowStep===3?samplePage().files:artworkFiles;
      const selected=new Set([...overviewSelected,...files.map(file=>file.path)]);
      if(selected.size>100)throw new Error('一次最多选择 100 张印花');
      overviewSelected=selected;renderPage();
    }
    if(name==='overview-set'||name==='overview-many'){
      validateSettings();if(!selectedId)throw new Error('请先选择模板');if(dirty.has(selectedId))throw new Error('请先保存场景设置');
      const sources=name==='overview-set'?[source]:[...overviewSelected];
      if(!sources.length||sources.some(p=>!p))throw new Error('请先选择印花图片');
      await action('/api/overview',{id:selectedId,sources,settings:previewSettings(),scene:name==='overview-set'?null:overviewScene},'正在生成总览图');
    }
    if(name==='overview-save'){const paths=await choose('folder');if(paths.length){const result=await request('/api/save-overview',{folder:paths[0]});notify('总览图已保存：'+result.path);}}
    if (name==='refresh-template') { const template=currentTemplate(); if(template) await action('/api/scan',{paths:[template.path]},'开始重新扫描模板'); }
    if (name==='disable-junk-dirs') {
      settings.exclude_junk_dirs=false;
      savePreferences();
      renderPage();
      await loadArtworks(0,false);
      notify('已关闭杂项目录排除并重新扫描');
      return;
    }
    if (name==='disable-prefer-png') {
      settings.prefer_png_over_jpg=false;
      settings.restored_duplicate_artworks=[];
      savePreferences();
      renderPage();
      await loadArtworks(0,false);
      notify('已关闭同名 PNG 优先并重新扫描');
      return;
    }
    if (name==='clear-restored-duplicates') {
      settings.restored_duplicate_artworks=[];
      savePreferences();
      await loadArtworks(0,false);
      notify('已重新忽略同名 JPG 预览副本');
      return;
    }
    if (name==='choose-input'||name==='choose-output') { const paths=await choose('folder'); if(paths.length) { if(name==='choose-input') { if(input!==paths[0]){settings.selected_artworks=[];settings.skipped_artworks=[];settings.restored_duplicate_artworks=[];tempConflictExcluded=[];tempNameOverrides={};settings.export_scope='all';artworkSearch='';clearTimeout(artworkSearchTimer);namingGuard.reset();}input=paths[0]; renderPage(); await loadArtworks(0,true); } else { output=paths[0]; outputPathEdited=true; renderPage(); } savePreferences(); } }
    if (name==='choose-image') { const paths=await choose('image'); if(paths.length)selectSample(paths[0]); }
    if (name==='reload-artworks') await loadArtworks(artworkOffset, false, false, true);
    if (name==='artworks-prev') await loadArtworks(Math.max(0,artworkOffset-artworkPageSize()),false,true);
    if (name==='artworks-next') await loadArtworks(artworkOffset+artworkPageSize(),false,true);
    if (name==='save-template') { busyRequest=true; updateLocks(); await saveTemplate(); await refresh(); renderPage(); notify('场景设置已保存'); }
    if (name==='batch'||name==='enqueue'||name==='batch-preflight') {
      if(name==='batch-preflight'){
        if([...selectedIds].some(id=>dirty.has(id)))throw new Error('请先保存所选模板的场景设置');
        const body=batchBody(),key=inspectionKey(), generation=++inspectionGeneration;
        inspectingBatch=key;inspectedBatch=null;paintBatchInspection();
        try{
          const report=await request('/api/batch/preflight',body);
          if(generation===inspectionGeneration&&key===inspectionKey())inspectedBatch={key,report};
        }finally{
          if(generation===inspectionGeneration)inspectingBatch=null;
          paintBatchInspection();
        }
        return;
      }
      if(submitInFlight || busyRequest) return;
      validateSettings(); if(!selectedIds.size) throw new Error('请至少勾选一个套图模板。');
      if(!input.trim())throw new Error('请选择印花文件夹。');
      if(!output.trim())throw new Error('请选择本地导出文件夹。');
      if([...selectedIds].some(id=>dirty.has(id))) throw new Error('所选模板有未保存的场景设置，请先保存。');
      if(settings.export_scope==='selected'&&!pickedForExport().length)throw new Error('请勾选至少一张未跳过的印花');
      const templates=chosenTemplates();
      if(templates.some(t=>!batchScenes(t).length))throw new Error('请为每个已选模板至少选择一个套图场景。');
      submitInFlight=true; busyRequest=true; updateLocks();
      const body=batchBody();
      const submitSnap=JSON.stringify(body);
      try{
        const namingCheck=await namingGuard.runPreflightNow(true);
        if(namingCheck?.stale || JSON.stringify(batchBody())!==submitSnap){
          notify('印花目录或导出设置已变化，已中止旧提交并重新检查。',true);
          namingGuard.schedulePreflight(50);
          return;
        }
        if(namingCheck?.conflicts?.length){
          submitInFlight=false; busyRequest=false; updateLocks();
          await namingGuard.openModal({mode:name, onContinue:()=>handleAction(name)});
          return;
        }
        if(name==='enqueue'){
          await persistPreferences();
          if(JSON.stringify(batchBody())!==submitSnap){
            notify('印花目录或导出设置已变化，已中止旧提交。',true);
            return;
          }
          const job=await taskQueue.enqueue(body);
          tempConflictExcluded=[]; tempNameOverrides={};
          await refresh();
          notify(splitNotice(job.partCount)||'当前模板、场景和印花已加入队列');
        } else {
          await persistPreferences();
          if(JSON.stringify(batchBody())!==submitSnap){
            notify('印花目录或导出设置已变化，已中止旧提交。',true);
            return;
          }
          const result=await request('/api/batch',body);
          tempConflictExcluded=[]; tempNameOverrides={};
          notify('批量套图已开始');
          await refresh();
          if(result){
            if(result.exportId){
              nasExport.submittedBatch(body,result.exportId);
              if(result.partCount>1)notify(splitNotice(result.partCount));
            }
            else {batchSceneSelection.clear();batchSceneOpen=false;}
            showProgress(result.cloudId||result.task_id);
          }
        }
      }catch(err){
        if(err?.code==='naming_conflict'){
          submitInFlight=false; busyRequest=false; updateLocks();
          await namingGuard.openModal({mode:name, onContinue:()=>handleAction(name)});
          return;
        }
        throw err;
      }finally{
        submitInFlight=false;
      }
    }
    if(name==='cache-clean') await action('/api/cache',{action:'clean'},'已清理未使用缓存');
    if(name==='cache-limit') { const amount=Number($('#cache-limit').value); if(!Number.isFinite(amount)||amount<0.1||amount>1000) throw new Error('缓存容量请填写 0.1–1000 GB。'); await action('/api/cache',{action:'limit',limit_bytes:Math.round(amount*1073741824)},'缓存上限已保存'); renderPage(); }
  } catch(error) { notify(error.message,true); }
  finally { busyRequest=false; updateLocks(); }
}
app.addEventListener('submit',event=>{
  if(event.target.id==='queue-form'){event.preventDefault();if(!event.target.querySelector('[type="submit"]').disabled)taskQueue.act('add');}
});
app.addEventListener('toggle',event=>{
  if(event.target.hasAttribute?.('data-quality-details'))sceneEditing.setOpen(event.target.open);
},true);
app.addEventListener('click', async (event)=> {
  const image=event.target.closest('[data-quality-image]');
  if(image&&!editorBlocked()){
    const rect=image.getBoundingClientRect();
    sceneEditing.setPoint(0,(event.clientX-rect.left)/rect.width);
    sceneEditing.setPoint(1,(event.clientY-rect.top)/rect.height);
    paintQualityFields('[data-quality-next]');return;
  }
  const draftAction=event.target.closest('[data-draft-action]');
  if(draftAction){if(!draftAction.matches(':disabled'))await nextBatch.act(draftAction.dataset.draftAction);return;}
  const transfer=event.target.closest('[data-transfer-id],[data-transfer-action]');
  if(transfer){
    if(transfer.dataset.transferId){
      if(page!=='progress'){showProgress(transfer.dataset.transferId);return;}
      progressSelection=transfer.dataset.transferId;
      paintProgress();
      document.querySelector('[data-transfer-heading]')?.focus({preventScroll:true});
      $('main[data-surface=progress]').scrollTop=0;
      if(window.scrollY)window.scrollTo(0,0);
      return;
    }
    const actionKey=transferActionKey(transfer);
    if(transfer.disabled||pendingTransferActions.has(actionKey))return;
    pendingTransferActions.add(actionKey);
    transfer.disabled=true;
    try{
      const act=transfer.dataset.transferAction;
      if(act.endsWith('-render')){
        if((state.task.cloudExportId||state.task.queue_id||state.task.task_id)!==transfer.dataset.id)throw Error('当前套图批次已切换，请刷新后重试');
        await request('/api/control',{action:act.split('-')[0],task_id:state.task.task_id});
      }
      else await request('/api/cloud/control',{action:act,exportId:transfer.dataset.id});
      await refresh();
    }catch(error){notify(error.message,true);}
    finally{
      pendingTransferActions.delete(actionKey);
      if(page==='progress')paintProgress();
    }
    return;
  }
  if(event.target.closest('[data-nas-mode],[data-nas-tab],[data-nas-action],[data-example-url],[data-nas-page]')){
    const switchMode=event.target.closest('[data-nas-mode]');
    await nasExport.click(event);
    if(switchMode&&!blocked()){savePreferences();namingGuard.schedulePreflight(100);}
    return;
  }
  const button=event.target.closest('button'); if(!button||button.disabled) return;
  if(button.dataset.namingGuard){
    const act=button.dataset.namingGuard;
    if(act==='open-modal')await namingGuard.openModal({mode:'inspect'});
    else if(act==='switch-grouped'){
      settings.input_layout='folders';
      tempConflictExcluded=[];
      tempNameOverrides={};
      savePreferences();renderPage();
      await namingGuard.runPreflightNow(true);
      notify('已切换为「按子文件夹分款」');
    }else if(act==='clear-overrides'){
      tempConflictExcluded=[];
      tempNameOverrides={};
      renderPage();
      await namingGuard.runPreflightNow(true);
      notify('已清除本次临时调整');
    }
    return;
  }
  if(button.dataset.restoreDuplicate){
    const p=button.dataset.restoreDuplicate, k=artworkKey(p);
    const list=(settings.restored_duplicate_artworks||[]).filter(v=>artworkKey(v)!==k);
    list.push(p);
    settings.restored_duplicate_artworks=list;
    savePreferences();
    await loadArtworks(artworkOffset,false,true);
    notify('已将该 JPG 副本恢复纳入本次任务');
    return;
  }
  if(button.matches('[data-cache-list],[data-cache-collapse],[data-cache-archive],[data-cache-restore],[data-cache-purge]')){
    try{
      if(button.hasAttribute('data-cache-collapse'))archivedCaches=null;
      else{
        let action='archives',key;
        for(const [field,operation] of [['cacheArchive','archive'],['cacheRestore','restore'],['cachePurge','purge']]){
          if(button.dataset[field]){action=operation;key=button.dataset[field];break;}
        }
        if(action==='purge'&&!window.confirm('永久删除这份已归档的模板缓存？下次使用需要重新解析 PSD。'))return;
        const result=await request('/api/cache',{action,key});archivedCaches=result.archives;
        if(action!=='archives')await refresh();
      }
      if(page==='cache')renderPage();
    }catch(error){notify(error.message,true);}
    return;
  }
  if(button.closest('#scene-quality-fields,#scene-scope-fields')&&!editorBlocked()){
    let refresh=false,focus='[data-placement-scope]';
    if(button.dataset.qualityPick){sceneEditing.start(button.dataset.qualityPick);focus='[data-quality-coord]';}
    else if(button.hasAttribute('data-quality-cancel'))sceneEditing.closePicker();
    else if(button.hasAttribute('data-quality-next')){
      try{refresh=sceneEditing.next();focus=refresh?'[data-quality-pick]':'[data-quality-coord]';}
      catch(error){notify(error.message,true);return;}
    }
    else if(button.hasAttribute('data-quality-inherit')){sceneEditing.clear(sceneEditing.positionKeys);refresh=true;}
    else if(button.hasAttribute('data-quality-auto')){sceneEditing.clear(['attachment_points','stake_point'],'scene');refresh=true;}
    else if(button.hasAttribute('data-quality-reset')){sceneEditing.clear(['acrylic','acrylic_width','match_hanging']);refresh=true;}
    if(refresh){saveFinishedEdit();queueEditorPreview(false);}
    paintQualityFields(focus);paintEditor();return;
  }
  if(button.dataset.queue){event.preventDefault();await taskQueue.act(button.dataset.queue,button.dataset.job);return;}
  if(button.dataset.resultPath){try{await request('/api/open-output',{path:button.dataset.resultPath});}catch(error){notify(error.message,true);}return;}
  if(button.dataset.stepTarget || button.dataset.nextStep) {
    if(button.dataset.nextStep && workflowStep===1 && !selectedIds.size){notify('请先勾选至少一个模板。',true);return;}
    if(button.dataset.nextStep && workflowStep===2 && !source && !artworkTotal){notify('请先选择印花文件夹或预览图片。',true);return;}
    const nextStep=Number(button.dataset.stepTarget||button.dataset.nextStep);
    const enteringConfirm=nextStep===3&&workflowStep!==3;
    workflowStep=nextStep;
    if(enteringConfirm&&selectedId&&(source.trim()||input.trim())){
      editorEnabled=true;
      if(!editorFlight&&editorBaseKey!==editorKey())editorAttemptKey='';
    }
    renderPage();
    if(nextStep===4&&input.trim())namingGuard.schedulePreflight(80);
    document.querySelector('.workflow-step.current')?.focus();return;
  }
  if(button.dataset.historyMore!==undefined){
    openHistoryMenu(button,Number(button.dataset.historyMore));
    return;
  }
  if(button.dataset.layoutChoice){settings.output_layout=button.dataset.layoutChoice;renderPage();savePreferences();return;}
  if(button.dataset.engineChoice||button.dataset.perfChoice){
    const key=button.dataset.engineChoice?'engine_mode':'performance_mode';
    const val=button.dataset.engineChoice||button.dataset.perfChoice;
    settings[key]=val;
    document.querySelectorAll(`[data-setting="${key}"]`).forEach(el=>{el.value=val;});
    if(state.renderEngine&&typeof state.renderEngine==='object'){
      const mode=settings.engine_mode||'auto';
      const perf=settings.performance_mode||'balanced';
      state.renderEngine={...state.renderEngine,mode,performanceMode:perf,active:state.renderEngine.available&&mode!=='python'?'rust':'python'};
    }
    paintServiceStatus();
    try{
      validateSettings();
      persistPreferences().then(result=>{if(!result?.renderEngine)void refresh();}).catch(error=>notify('设置未能保存：'+error.message,true));
    }catch(error){notify(error.message,true);}
    return;
  }
  if(button.dataset.fitChoice){settings.fit=button.dataset.fitChoice;document.querySelectorAll('[data-setting="fit"]').forEach(field=>field.value=settings.fit);updateWorkflow();savePreferences();queueEditorPreview(false);return;}
  if(button.dataset.previewView) {
    const view=button.dataset.previewView;
    showPreviewView(view);
    $(`[data-preview-view="${view}"]`)?.focus({preventScroll:true});
  }
  else if(button.dataset.page) { navigate(button.dataset.page); }
  else if(button.dataset.action) await handleAction(button.dataset.action);
  else if(button.dataset.control) await action('/api/control',{action:button.dataset.control});
  else if(button.dataset.configureTemplate) { selectedId=button.dataset.configureTemplate; renderPage(); void ensureTemplateQuality(selectedId); }
  else if(button.dataset.overviewRemove){
    overviewSelected.delete(button.dataset.overviewRemove);
    overviewAdded.delete(button.dataset.overviewRemove);
    renderPage();
  }
  else if(button.dataset.artwork) selectSample(button.dataset.artwork);
  else if(button.dataset.sampleArtwork) selectSample(button.dataset.sampleArtwork,Number(button.dataset.sampleIndex));
  else if(button.dataset.sampleStep) await stepSample(Number(button.dataset.sampleStep));
  else if(button.dataset.openTemplate) { selectedId=button.dataset.openTemplate; workflowStep=1; sceneSettingsOpen=true; navigate('workbench'); void ensureTemplateQuality(selectedId); }
  else if(button.dataset.removeTemplate) {
    const template=state.templates.find(t=>t.id===button.dataset.removeTemplate);
    if(confirm(`从模板库移除“${template?.name||'此模板'}”？PSD 原文件会保留。`)) await action('/api/remove-template',{id:button.dataset.removeTemplate},'已从模板库移除');
  }
  else if(button.dataset.deleteBatch) await batchDeletion.open(button.dataset.deleteBatch);
  else if(button.hasAttribute('data-retry-failed')){
    const h=state.history[Number(button.dataset.retryFailed)];
    await action('/api/batch/retry-failed',{path:historyPath(h)},'正在补跑失败项');
  }
  else if(button.dataset.resume!==undefined) { const history=state.history[Number(button.dataset.resume)]; await action('/api/resume',{path:historyPath(history)},'正在继续批次'); }
  else if(button.dataset.image) {
    const container=button.closest('.preview-grid,.overview-result,.scene-list')||app;
    imageItems=[...container.querySelectorAll('button[data-image]')].map(b=>({url:b.dataset.image,title:b.dataset.title}));
    showImage(imageItems.findIndex(item=>item.url===button.dataset.image));$('#image-dialog').showModal();
  }
});
app.addEventListener('input',(event)=> {
  const field=event.target;
  if(page==='draft'){if(field.hasAttribute('data-draft-field')&&field.tagName==='INPUT')nextBatch.edit(field);return;}
  if(field.dataset.nasProduct){nasExport.setProduct(field.dataset.nasProduct,field.value);return;}
  if(field.dataset.queueField){taskQueue.field(field.dataset.queueField,field.value);return;}
  if(field.dataset.placement){const key=field.dataset.placement,number=Number(field.value);if(field.value===''||!Number.isFinite(number))return;placement[key]=clampPlacement(key,number);paintEditor(field);savePreferences();queueEditorPreview();return;}
  if(field.id==='artwork-search'){
    artworkSearch=field.value;
    clearTimeout(artworkSearchTimer);
    if(input.trim())artworkSearchTimer=setTimeout(()=>loadArtworks(),220);
    return;
  }
  if(field.id==='template-search'){templateSearch=field.value;filterTemplates();return;}
  if(field.hasAttribute('data-flat-name')){settings.flat_naming=field.value;updateWorkflow();savePreferences();namingGuard.schedulePreflight(260);return;}
  if(field.dataset.naming) {
    const key=field.dataset.naming;
    settings.naming[key]=field.type==='number'?(field.value.trim()===''?NaN:Number(field.value)):field.value;
    if($('#naming-example'))$('#naming-example').textContent=namingExample();
    updateNamingRuleWarning(); savePreferences(); namingGuard.schedulePreflight(260); updateWorkflow();
    return;
  }
  if(field.dataset.model) {
    const raw=field.value;
    const value=field.type==='number'?(raw.trim()===''?0:Number(raw)):raw;
    if(field.dataset.model==='input'){if(input!==value){settings.selected_artworks=[];settings.skipped_artworks=[];settings.restored_duplicate_artworks=[];tempConflictExcluded=[];tempNameOverrides={};settings.export_scope='all';artworkSearch='';clearTimeout(artworkSearchTimer);namingGuard.reset();}input=value;}
    if(field.dataset.model==='output'){output=value;outputPathEdited=true;}
    if(field.dataset.model==='source')source=value;
    if(field.dataset.model==='limit'){
      limit=raw.trim()===''?0:Number(raw);
      namingGuard.schedulePreflight(240);
      savePreferences();
      updateWorkflow();
      return;
    }
    paintPreviewStatus();
    updateWorkflow();
    if(field.dataset.model==='source')observeEditor();
    return;
  }
  if(field.dataset.setting) {
    const key=field.dataset.setting;
    if(field.type==='checkbox'){
      settings[key]=field.checked;
    }else if(field.type==='number'||field.type==='range'){
      const raw=field.value.trim();
      settings[key]=raw===''?NaN:Number(raw);
      if((key==='width'||key==='height')&&Number.isInteger(settings[key])&&settings[key]>=16&&settings[key]<=8192){
        customSize[key]=settings[key];
      }
    }else{
      settings[key]=field.value;
    }
    if(key==='brightness')$('#artwork-brightness-value').textContent=field.value;
    if(['engine_mode','performance_mode'].includes(key))paintServiceStatus();
    if(['width','height','quality','ppi','format','export_scope'].includes(key))updateAdvancedSummary();
    const affectsPreview=!NON_PREVIEW_SETTINGS.has(key);
    if(affectsPreview){
      if(field.tagName!=='SELECT'&&(field.type!=='number'||Number.isFinite(settings[key])))queueEditorPreview(true);
      paintPreviewStatus();
    }
    savePreferences();
    updateWorkflow();
    if(affectsPreview&&(field.type!=='number'||Number.isFinite(settings[key])))observeEditor();
    return;
  }
  updateWorkflow(); observeEditor();
});
app.addEventListener('change',async (event)=> {
  const field=event.target;
  if(page==='draft'){
    if(field.matches('select[data-draft-field],[data-draft-template],[data-draft-scene]'))nextBatch.edit(field);
    return;
  }
  if(field.hasAttribute('data-transfer-select')){
    progressSelection=field.value;paintProgress();return;
  }
  if(field.dataset.nasProduct)return;
  if(field.dataset.queueField){taskQueue.field(field.dataset.queueField,field.value);return;}
  if(field.hasAttribute('data-remember-output')){rememberOutput=field.checked;savePreferences();return;}
  if(field.dataset.batchSceneMode){
    const id=field.dataset.batchSceneMode;
    if(field.value==='custom')batchSceneSelection.set(id,new Set(exportableScenes(state.templates.find(t=>t.id===id)).map(scene=>scene.id)));
    else batchSceneSelection.delete(id);
    renderPage();return;
  }
  if(field.dataset.batchScene){
    const set=batchSceneSelection.get(field.dataset.batchScene);
    if(field.checked)set.add(field.value);else set.delete(field.value);
    updateLocks();return;
  }
  if(field.hasAttribute('data-output-layout')){settings.output_layout=field.value;renderPage();savePreferences();namingGuard.schedulePreflight(100);return;}
  if(field.hasAttribute('data-flat-name-mode')){
    if(field.value==='custom')settings.flat_naming='{template}_{artwork}_{scene:02}';
    else delete settings.flat_naming;
    renderPage();savePreferences();namingGuard.schedulePreflight(100);return;
  }
  if(field.hasAttribute('data-naming-dedupe')){
    settings.naming.auto_dedupe=field.checked;
    savePreferences();
    namingGuard.schedulePreflight(80);
    return;
  }
  if(field.dataset.placement){field.value=placement[field.dataset.placement];saveFinishedEdit();paintQualityFields();queueEditorPreview(false);return;}
  if(field.id==='editor-scene'){editorSceneIndex=Number(field.value);sceneEditing.closePicker();paintQualityFields();paintEditor();updateLocks();observeEditor();return;}
  if(field.dataset.setting==='rotation'&&field.value.trim()===''){settings.rotation=0;field.value='0';}
  if(field.dataset.setting&&!NON_PREVIEW_SETTINGS.has(field.dataset.setting)){
    if(field.type!=='number'||Number.isFinite(settings[field.dataset.setting]))queueEditorPreview(false);
  }
  if(field.dataset.model==='limit'){
    if(field.value.trim()===''){limit=0;field.value='0';updateWorkflow();savePreferences();}
    else if(!Number.isInteger(Number(limit))||Number(limit)<0)notify('处理上限请填写大于或等于 0 的整数。',true);
    return;
  }
  if(field.dataset.naming==='start'){
    const value=settings.naming?.start;
    if(!Number.isInteger(value)||value<1||value>999999)notify('起始编号请填写 1–999999 的整数。',true);
    else savePreferences();
    return;
  }
  if(['width','height','quality','ppi'].includes(field.dataset.setting)){
    updateAdvancedSummary();
    try{validateSettings();}catch(error){notify(error.message,true);}
    updateLocks();
    return;
  }
  if(['input_recursive','exclude_junk_dirs','prefer_png_over_jpg'].includes(field.dataset.setting)){
    settings[field.dataset.setting]=field.checked;
    if(field.dataset.setting==='prefer_png_over_jpg'&&!field.checked)settings.restored_duplicate_artworks=[];
    renderPage();
    if(input.trim())await loadArtworks(0,false);
    savePreferences();
    return;
  }
  if(field.dataset.setting==='input_layout'){
    settings.input_layout=field.value;
    tempConflictExcluded=[];
    tempNameOverrides={};
    renderPage();
    savePreferences();
    namingGuard.schedulePreflight(80);
    return;
  }
  if(['engine_mode','performance_mode'].includes(field.dataset.setting)){
    settings[field.dataset.setting]=field.value;
    if(state.renderEngine&&typeof state.renderEngine==='object'){
      const mode=settings.engine_mode||'auto';
      const perf=settings.performance_mode||'balanced';
      state.renderEngine={...state.renderEngine,mode,performanceMode:perf,active:state.renderEngine.available&&mode!=='python'?'rust':'python'};
    }
    paintServiceStatus();
    try{
      validateSettings();
      persistPreferences().then(result=>{if(!result?.renderEngine)void refresh();}).catch(error=>notify('设置未能保存：'+error.message,true));
    }catch(error){notify(error.message,true);}
  }
  if(field.dataset.setting==='fit')updateWorkflow();
  if(field.dataset.namingMode) {
    const key=field.dataset.namingMode,custom=field.value==='custom';
    if(key==='folder')customFolderRule=custom;else customImageRule=custom;
    if(!custom)settings.naming[key]=field.value;
    renderPage();savePreferences();namingGuard.schedulePreflight(100);
  }
  if(field.hasAttribute('data-original-size')) {
    if(field.checked){
      const w=Number.isInteger(settings.width)&&settings.width>=16&&settings.width<=8192?settings.width:customSize.width;
      const h=Number.isInteger(settings.height)&&settings.height>=16&&settings.height<=8192?settings.height:customSize.height;
      customSize={width:w||1254,height:h||1254};
      settings.width=0;
      settings.height=0;
    }else{
      settings.width=customSize.width||1254;
      settings.height=customSize.height||1254;
    }
    const widthInput=$('[data-setting="width"]'), heightInput=$('[data-setting="height"]');
    if(widthInput)widthInput.value=String(settings.width||customSize.width);
    if(heightInput)heightInput.value=String(settings.height||customSize.height);
    updateAdvancedSummary();
    updateLocks();
    savePreferences();
    return;
  }
  if(field.id==='artwork-page-size'){
    const size=Number(field.value);
    if(!Number.isInteger(size)||size<1||size>100){field.value=artworkPageSize();notify('每页数量请填写 1 到 100 的整数',true);return;}
    if(size!==artworkPageSize()){settings.artwork_page_size=size;loadArtworks();savePreferences();}
    return;
  }
  if(field.dataset.skipArtwork){
    const path=field.dataset.skipArtwork, key=artworkKey(path);
    const paths=skippedArtworks().filter(value=>artworkKey(value)!==key);
    if(field.checked)paths.push(path);
    settings.skipped_artworks=paths;
    artworkSkipped=Math.max(0,artworkSkipped+(field.checked?1:-1));
    renderPage();savePreferences();namingGuard.schedulePreflight(120);return;
  }
  if(field.dataset.pickArtwork){const paths=pickedArtworks().filter(p=>artworkKey(p)!==artworkKey(field.dataset.pickArtwork));if(field.checked)paths.push(field.dataset.pickArtwork);settings.selected_artworks=paths;renderPage();savePreferences();namingGuard.schedulePreflight(120);return;}
  if(field.hasAttribute('data-placement-scope')){
    placementScope=field.value;sceneEditing.closePicker();
    if(placementScope==='selected'&&pickedArtworks().length&&!isPicked(source))selectSample(pickedArtworks()[0]);
    saveFinishedEdit();paintQualityFields('[data-placement-scope]');paintEditor();return;
  }
  if(field.dataset.qualityField){
    const key=field.dataset.qualityField;
    const hadFocus=document.activeElement===field;
    if(!field.reportValidity()||field.type==='number'&&field.value==='')return;
    if(!sceneEditing.write(key,field.type==='checkbox'?field.checked:Number(field.value))){
      notify('请先勾选要调整的印花，再选择其中一张预览',true);
    }else{saveFinishedEdit();queueEditorPreview(false);}
    if(field.type==='checkbox'||placementScope!=='all'){
      paintQualityFields(hadFocus?'[data-quality-field="'+key+'"]':undefined);
    }
    return;
  }
  if(field.hasAttribute('data-quality-coord')){
    if(!field.reportValidity()||field.value==='')return;
    sceneEditing.setPoint(Number(field.dataset.qualityCoord),Number(field.value)/100);
    const hadFocus=document.activeElement===field;
    const coord0=$('[data-quality-coord="0"]'), coord1=$('[data-quality-coord="1"]');
    const markers=document.querySelectorAll('.quality-marker');
    const activeMarker=markers.length>1&&$('[data-quality-next]')?.textContent?.includes('保存')?markers[1]:markers[0];
    if(activeMarker&&coord0&&coord1){
      activeMarker.style.left=`${Math.max(0,Math.min(100,Number(coord0.value)||0))}%`;
      activeMarker.style.top=`${Math.max(0,Math.min(100,Number(coord1.value)||0))}%`;
    }else{
      paintQualityFields(hadFocus?'[data-quality-coord="'+field.dataset.qualityCoord+'"]':undefined);
    }
    return;
  }
  if(field.dataset.setting==='export_scope'){
    document.querySelectorAll('[data-setting="export_scope"]').forEach(el=>{if(el!==field)el.value=settings.export_scope;});
    updateAdvancedSummary();
    updateLocks();
    savePreferences();
    namingGuard.schedulePreflight(100);
    return;
  }
  const currentOverview=field.hasAttribute('data-overview-current');
  const overviewArtwork=currentOverview?source:field.dataset.overviewArtwork;
  if(overviewArtwork){
    if(field.checked){
      if(!overviewSelected.has(overviewArtwork)&&overviewSelected.size>=100){field.checked=false;notify('一次最多选择 100 张印花',true);return;}
      overviewSelected.add(overviewArtwork);
      if(currentOverview&&!artworkIndices.has(overviewArtwork))overviewAdded.add(overviewArtwork);
    }else{
      overviewSelected.delete(overviewArtwork);
      if(currentOverview)overviewAdded.delete(overviewArtwork);
    }
    renderPage();
  }
  if(field.id==='overview-scene')overviewScene=Number(field.value);
  if(field.id==='junk-dir-keywords'){settings.junk_dir_keywords=field.value.split(/[,，]/).map(s=>s.trim()).filter(Boolean);if(input.trim())loadArtworks(0,false);savePreferences();}
  if(field.id==='input-exclude'){settings.input_exclude=field.value.split(/[,，]/).map(s=>s.trim()).filter(Boolean);overviewSelected.clear();loadArtworks(0,true);savePreferences();}
  if(field.id==='template-select') { selectedId=field.value; renderPage(); void ensureTemplateQuality(selectedId); }
  if(field.dataset.selectTemplate) { if(field.checked)selectedIds.add(field.dataset.selectTemplate);else selectedIds.delete(field.dataset.selectTemplate); renderPage(); }
  if(field.dataset.model==='input' && input.trim()!==artworkFolder)loadArtworks(0,true);
  if(field.dataset.model==='input' || field.dataset.model==='output')savePreferences();
  // Keep the clicked element alive when a field blurs on mouse-down.
  // Rebuilding the page here would swallow the following mouse-up/click.
  if(field.dataset.model==='output' || field.dataset.setting)updateLocks();
  if(field.dataset.sceneMode) { setDraft(field.dataset.sceneMode,s=>{s.mode=field.value;}); renderPage(); }
  if(field.dataset.targetScene) { setDraft(field.dataset.targetScene,s=>{ const candidate=(s.candidates||[]).find(c=>String(c.id)===field.value); const id=candidate?.id??field.value; s.targets=(s.targets||[]).filter(t=>String(t)!==String(id)); if(field.checked)s.targets.push(id); }); renderPage(); }
  if(field.dataset.manualTarget) { setDraft(field.dataset.manualTarget,s=>{s.targets=[...new Set(field.value.split(/[,，\s]+/).filter(Boolean))];}); renderPage(); }
});
app.addEventListener('keydown',event=>{
  if(event.key==='Enter' && event.target.id==='artwork-search'){
    event.preventDefault();clearTimeout(artworkSearchTimer);if(input.trim())loadArtworks();return;
  }
  if(event.key==='Enter' && event.target.id==='artwork-page-size'){event.preventDefault();event.target.blur();return;}
  if(event.key==='Enter' && event.target.dataset.model==='input') { event.preventDefault(); loadArtworks(0,input.trim()!==artworkFolder); savePreferences(); }
  const handle=event.target.closest('[data-drag-scene]');
  if(handle&&['ArrowUp','ArrowDown'].includes(event.key)) {
    event.preventDefault();const scenes=scenesFor(currentTemplate()),from=scenes.findIndex(s=>s.id===handle.dataset.dragScene),to=from+(event.key==='ArrowUp'?-1:1);
    if(scenes[to]){moveScene(scenes[from].id,scenes[to].id,event.key==='ArrowDown');document.querySelector(`[data-drag-scene="${CSS.escape(handle.dataset.dragScene)}"]`)?.focus();}
  }
});
app.addEventListener('dragstart',event=>{
  const handle=event.target.closest('[data-drag-scene]');
  if(!handle||blocked()){event.preventDefault();return;}
  draggedScene={id:handle.dataset.dragScene,template:selectedId};event.dataTransfer.effectAllowed='move';event.dataTransfer.setData('text/plain',draggedScene.id);
  event.dataTransfer.setDragImage(handle.closest('.scene'),20,20);
});
app.addEventListener('dragover',event=>{
  const row=event.target.closest('[data-scene-id]');
  if(!row||blocked()||draggedScene?.template!==selectedId)return;
  event.preventDefault();event.dataTransfer.dropEffect='move';
  document.querySelectorAll('.scene-drop-before,.scene-drop-after').forEach(el=>el.classList.remove('scene-drop-before','scene-drop-after'));
  row.classList.add(event.clientY>row.getBoundingClientRect().top+row.offsetHeight/2?'scene-drop-after':'scene-drop-before');
  const panel=row.closest('.template-editor'),bounds=panel.getBoundingClientRect();
  if(event.clientY<bounds.top+35)panel.scrollTop-=18;
  else if(event.clientY>bounds.bottom-35)panel.scrollTop+=18;
});
app.addEventListener('drop',event=>{
  const row=event.target.closest('[data-scene-id]');
  if(row&&draggedScene?.template===selectedId){event.preventDefault();moveScene(draggedScene.id,row.dataset.sceneId,event.clientY>row.getBoundingClientRect().top+row.offsetHeight/2);}
  draggedScene=null;
});
app.addEventListener('dragend',()=>{draggedScene=null;document.querySelectorAll('.scene-drop-before,.scene-drop-after').forEach(el=>el.classList.remove('scene-drop-before','scene-drop-after'));});
app.addEventListener('toggle',event=>{ if(event.target.id==='scene-settings')sceneSettingsOpen=event.target.open; if(event.target.id==='batch-scenes')batchSceneOpen=event.target.open; if(event.target.id==='advanced-settings')advancedOpen=event.target.open; if(event.target.id==='import-options')importOptionsOpen=event.target.open; },true);
$('#nas-result-dialog').addEventListener('click',event=>{
  if(event.target.closest('[data-nas-close]')||event.target===$('#nas-result-dialog'))$('#nas-result-dialog').close();
  else nasExport.click(event);
});
$('#close-image').addEventListener('click',()=>$('#image-dialog').close());
$('#image-dialog').addEventListener('click',event=>{
  if(event.target===$('#image-dialog')){$('#image-dialog').close();return;}
  const zoomBtn=event.target.closest('[data-image-zoom]');
  if(!zoomBtn)return;
  const action=zoomBtn.dataset.imageZoom;
  if(action==='fit')applyImageZoom('fit');
  else if(action==='actual')applyImageZoom(imageZoomMode==='actual'?'fit':'actual');
  else if(action==='in')stepImageZoom(1.25);
  else if(action==='out')stepImageZoom(0.8);
});
$('#image-dialog').addEventListener('close',()=>{imageDrag=null;$('#image-stage')?.classList.remove('panning');applyImageZoom('fit', 1, true);});
$('#large-image').addEventListener('load',()=>{if($('#image-dialog')?.open)updateImageZoomLabel();});
$('#large-image').addEventListener('dblclick',()=>{applyImageZoom(imageZoomMode==='fit'?'actual':'fit');});
$('#image-stage').addEventListener('wheel',event=>{
  if(!$('#image-dialog')?.open)return;
  event.preventDefault();
  stepImageZoom(event.deltaY<0?1.18:1/1.18);
},{passive:false});
$('#image-stage').addEventListener('pointerdown',event=>{
  const stage=$('#image-stage');
  if(!stage||stage.dataset.zoomMode!=='zoom'||event.button!==0)return;
  event.preventDefault();
  stage.setPointerCapture(event.pointerId);
  imageDrag={pointer:event.pointerId,x:event.clientX,y:event.clientY,left:stage.scrollLeft,top:stage.scrollTop};
  stage.classList.add('panning');
});
$('#image-stage').addEventListener('pointermove',event=>{
  const stage=$('#image-stage');
  if(!imageDrag||event.pointerId!==imageDrag.pointer||!stage)return;
  stage.scrollLeft=imageDrag.left-(event.clientX-imageDrag.x);
  stage.scrollTop=imageDrag.top-(event.clientY-imageDrag.y);
});
const finishImagePan=event=>{
  const stage=$('#image-stage');
  if(!imageDrag||event.pointerId!==imageDrag.pointer||!stage)return;
  imageDrag=null;stage.classList.remove('panning');
  if(stage.hasPointerCapture(event.pointerId))stage.releasePointerCapture(event.pointerId);
};
$('#image-stage').addEventListener('pointerup',finishImagePan);
$('#image-stage').addEventListener('pointercancel',finishImagePan);
$('#image-stage').addEventListener('lostpointercapture',finishImagePan);
$('#previous-image').addEventListener('click',()=>showImage(imageIndex-1));
$('#next-image').addEventListener('click',()=>showImage(imageIndex+1));
$('#image-dialog').addEventListener('keydown',event=>{
  if(event.target.matches('input,textarea,select'))return;
  if(['ArrowLeft','ArrowRight'].includes(event.key)){event.preventDefault();showImage(imageIndex+(event.key==='ArrowLeft'?-1:1));}
  else if(event.key==='0'){event.preventDefault();applyImageZoom('fit');}
  else if(event.key==='1'){event.preventDefault();applyImageZoom(imageZoomMode==='actual'?'fit':'actual');}
  else if(event.key==='+'||event.key==='='){event.preventDefault();stepImageZoom(1.25);}
  else if(event.key==='-'||event.key==='_'){event.preventDefault();stepImageZoom(0.8);}
});
function acceptTaskSnapshot(next){
  const snapshot=Number(next.snapshot_id);
  if(Number.isFinite(snapshot)&&snapshot<latestSnapshot)return false;
  if(Number.isFinite(snapshot))latestSnapshot=snapshot;
  state.task=next.task||{status:'idle'};
  if(state.task.queue_id && editorFlight?.accepted && state.task.task_id!==editorFlight.taskId){
    editorFlight=null;editorAttemptKey='';editorPending=!!editorDesired;
  }
  return true;
}
function scheduleTaskPoll(delay=150){
  if(taskPollTimer||taskPolling)return;
  taskPollTimer=setTimeout(async()=>{
    taskPollTimer=null;taskPolling=true;const recoveryVersion=editorRecoveryVersion;let failed=false;
    try{
      const next=await request('/api/task');
      const accepted=acceptTaskSnapshot(next);if(recoveryVersion===editorRecoveryVersion)editorRecovering=false;
      if(accepted){receiveEditor();renderTask();}updateLocks();paintPreviewStatus();observeEditor();
    }catch(error){failed=true;requestDesktopReconnect(error);if(editorFlight)notify(`预览状态读取失败，正在重试：${error.message}`,true);}
    finally{taskPolling=false;if(editorFlight||editorRecovering||activeStatuses.includes(state.task?.status)&&['editor','preview'].includes(state.task?.kind))scheduleTaskPoll(failed?1000:150);}
  },delay);
}
async function refresh(signal) {
  const progressOnly=page==='progress';
  try {
    const deadline=progressOnly?AbortSignal.timeout(5000):undefined;
    const requestSignal=deadline&&signal?AbortSignal.any([deadline,signal]):deadline||signal;
    const next=await request(progressOnly?'/api/progress':'/api/state', undefined, requestSignal);
    if(signal?.aborted || progressOnly!==(page==='progress'))return;
    const snapshot=next.snapshot_id;
    if(Number.isFinite(snapshot)&&snapshot<latestStateSnapshot)return;
    if(Number.isFinite(snapshot))latestStateSnapshot=snapshot;
    const oldStatus=state.task?.status, wasConnected=connected;
    acceptTaskSnapshot(next);
    state=progressOnly?{...state,...next,task:state.task}
      :{...next,templates:next.templates||[],task:state.task,cache:next.cache||{},history:next.history||[]};
    connected=true;
    artworkAdjust.sync(state);
    if(progressOnly){
      paintProgress();
      receiveEditor();
      updateQueueCount();
      paintServiceStatus();
      $('#connection').innerHTML='';
      return;
    }
    const firstLoad=!initialized;
    if(firstLoad) {
      const pref=state.preferences||{};
      nasExport.restore(pref);
      input=pref.input||'';
      rememberOutput=pref.remember_output!==false;
      output=rememberOutput?(pref.output||''):'';
      settings={...settings,...pref.settings,fit_policy:2};
      delete settings.name_overrides;
      tempConflictExcluded=[];
      tempNameOverrides={};
      settings.input_recursive = settings.input_recursive !== false;
      settings.exclude_junk_dirs = settings.exclude_junk_dirs !== false;
      if(!Array.isArray(settings.junk_dir_keywords)) settings.junk_dir_keywords=[...DEFAULT_JUNK_DIR_KEYWORDS];
      settings.prefer_png_over_jpg = settings.prefer_png_over_jpg !== false;
      if(!Array.isArray(settings.restored_duplicate_artworks)) settings.restored_duplicate_artworks=[];
      settings.naming = {folder:'{name}',image:'{scene:02}',start:1,auto_dedupe:true,...(settings.naming||{})};
      if(typeof pref.settings?.naming?.auto_dedupe === 'boolean') settings.naming.auto_dedupe = pref.settings.naming.auto_dedupe;
      if(!['auto','python'].includes(settings.engine_mode))settings.engine_mode='auto';
      if(!['balanced','turbo'].includes(settings.performance_mode))settings.performance_mode='balanced';
      placementScope=pref.placement_scope==='scene'?'scene':
        pref.placement_scope==='selected'&&pickedArtworks().length?'selected':'all';
      limit=pref.limit||0;
      if(settings.width&&settings.height)customSize={width:settings.width,height:settings.height};
      initialized=true;
    }
    const signature=stateSignature();
    const previews=JSON.stringify([state.task.overview,state.task.preview_acrylic_inspection]);
    const overviewFinished=state.task.kind==='overview'&&state.task.status==='done'&&state.task.overview&&previews!==previewSignature;
    if(overviewFinished){overviewOpen=false;previewView='overview';}
    const available=new Set(state.templates.map(t=>t.id));
    selectedIds=new Set([...selectedIds].filter(id=>available.has(id)));
    if(!available.has(selectedId)) { selectedId=state.templates[0]?.id||'';if(selectedId)selectedIds.add(selectedId); }
    if(!$('#page-content')||!wasConnected) { renderShell(); catalogSignature=signature; }
    else {
      renderTask();
      const editing=editorDrag||editorRangePointer!==null||editorFlight||draggedScene||Boolean(document.activeElement?.matches?.('input,select,textarea,summary'));
      if(page!=='draft'&&(overviewFinished||(signature!==catalogSignature&&!editing))) { renderPage(); catalogSignature=signature; }
      else if(previews!==previewSignature&&$('#preview-content')){updatePreviewContent();updateWorkflow();if(!editing)paintQualityFields();}
      if(oldStatus!==state.task.status||page==='queue')updateLocks();
    }
    if(page==='workbench'&&workflowStep===4&&nasExport.enabled)updateWorkflow();
    receiveEditor(); observeEditor();paintPreviewStatus();updateQueueCount();paintServiceStatus();
    previewSignature=previews;
    $('#connection').innerHTML='';
    if(firstLoad && input.trim())loadArtworks();
  } catch(error) {
    if(signal?.aborted || progressOnly!==(page==='progress'))return;
    connected=false;
    if(!$('#page-content')) renderShell();
    $('#connection').innerHTML=`<div class="notice danger connection-error" role="alert">暂时无法读取工作台：${escapeHTML(error.message)}。页面会自动重试。</div>`;
    paintServiceStatus();
    updateLocks();
    requestDesktopReconnect(error);
  }
}
async function poll() {
  if(!$('#page-content'))renderShell();
  const controller=pollController=new AbortController();
  await refresh(controller.signal);
  if(controller.signal.aborted)return;
  pollTimer=setTimeout(poll, state.cloudTransfers||state.nasTransfers||state.nasCleanups||activeStatuses.includes(state.task?.status)&&!['editor','preview'].includes(state.task?.kind)?1000:5000);
}
poll();

app.addEventListener('load', (event) => {
  const img = event.target;
  if (!(img instanceof HTMLImageElement)) return;
  const frame = img.closest('.artwork-image, .sample-thumb, .adjust-files button');
  if (frame) frame.classList.remove('is-loading', 'is-error');
  const key = img.dataset.thumbKey;
  if (key) {
    const staticUrl = `/media/artworks/${key}.png`;
    for (const list of [artworkFiles, ...artworkPages.values()]) {
      for (const item of list) {
        if (item.thumb_key === key) {
          item.url = staticUrl;
          item.thumb_ready = true;
        }
      }
    }
  }
}, true);
app.addEventListener('error', (event) => {
  const img = event.target;
  if (!(img instanceof HTMLImageElement)) return;
  const frame = img.closest('.artwork-image, .sample-thumb, .adjust-files button');
  const key = img.dataset.thumbKey;
  if (!frame || !key) return;
  const currentSrc = img.getAttribute('src') || '';
  if (img.isConnected && img.dataset.thumbRetried !== '1' && currentSrc.startsWith('/api/artwork-thumb?')) {
    const match = /[?&]epoch=(\d+)/.exec(currentSrc);
    const srcEpoch = match ? Number(match[1]) : 0;
    const retryUrl = (srcEpoch > 0 && artworkThumbEpoch > srcEpoch)
      ? `/api/artwork-thumb?key=${encodeURIComponent(key)}&epoch=${artworkThumbEpoch}`
      : (srcEpoch > 0 ? `/api/artwork-thumb?key=${encodeURIComponent(key)}` : '');
    if (retryUrl && retryUrl !== currentSrc) {
      img.dataset.thumbRetried = '1';
      frame.classList.remove('is-error');
      frame.classList.add('is-loading');
      img.src = retryUrl;
      return;
    }
  }
  frame.classList.remove('is-loading');
  frame.classList.add('is-error');
}, true);

window.addEventListener('workbench-update-lock',updateLocks);
window.addEventListener('resize',revealSampleThumbnail);

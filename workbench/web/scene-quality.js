const positionKeys = ['scale','offset_x','offset_y'];
const defaults = {acrylic:false, acrylic_width:2, match_hanging:false};

export function createSceneEditing(context) {
  let manualOpen = null;
  let manualKey = '';
  let picking = null;
  function effectiveCapabilities(state) {
    const known = state.capabilities && typeof state.capabilities === 'object' ? state.capabilities : null;
    return known || {acrylic: true, chain: false, stake: false, hook: false};
  }
  function openKeyFor(state, caps) {
    return (state.sceneKey || '') + ':' + (caps.chain || caps.stake || caps.hook ? '1' : '0');
  }
  function local(state) {
    return state.settings.artwork_scene_placements?.[state.art]?.[state.sceneKey] || {};
  }
  function effective(key) {
    const state = context();
    return local(state)[key] ?? state.settings.artwork_placements?.[state.art]?.[key]
      ?? state.settings[key] ?? defaults[key];
  }
  function editingValue(key) {
    const state = context();
    if (state.scope === 'scene') return effective(key);
    return state.settings.artwork_placements?.[state.art]?.[key] ?? state.settings[key] ?? defaults[key];
  }
  function write(key, value, scope = context().scope) {
    const state = context(), settings = state.settings;
    if (scope === 'scene') {
      if (!state.art || !state.sceneKey || state.fixed) return false;
      settings.artwork_scene_placements ??= {};
      const scenes = settings.artwork_scene_placements[state.art] ??= {};
      (scenes[state.sceneKey] ??= {})[key] = value;
    } else if (scope === 'selected') {
      if (!state.selected.includes(state.art) || !state.selected.length) return false;
      settings.artwork_placements ??= {};
      for (const path of state.selected) (settings.artwork_placements[path] ??= {})[key] = value;
    } else {
      settings[key] = value;
      for (const values of Object.values(settings.artwork_placements || {})) delete values[key];
    }
    return true;
  }
  function clear(keys, scope = context().scope) {
    const state = context(), settings = state.settings;
    function remove(map, id) {
      if (!map?.[id]) return;
      for (const key of keys) delete map[id][key];
      if (!Object.keys(map[id]).length) delete map[id];
    }
    if (scope === 'scene') {
      const map = settings.artwork_scene_placements?.[state.art];
      remove(map, state.sceneKey);
      if (map && !Object.keys(map).length) delete settings.artwork_scene_placements[state.art];
    } else if (scope === 'selected') {
      for (const path of state.selected) remove(settings.artwork_placements, path);
    }
  }
  function scopeLabel() {
    const state = context();
    return state.scope === 'scene' ? '当前印花 · 当前场景' : state.scope === 'selected' ? '勾选印花 · 全部场景' : '全部印花 · 全部场景';
  }
  function scopeFields() {
    const state = context();
    if (state.fixed || !state.sceneKey) return '';
    const override = local(state);
    const scoped = state.scope === 'scene' ? override : state.settings.artwork_placements?.[state.art] || {};
    const ownPosition = positionKeys.some(key => Object.hasOwn(scoped,key));
    const restore = state.scope !== 'all' && ownPosition
      ? '<button type="button" data-quality-inherit data-edit>恢复默认位置</button>' : '';
    const note = state.scope !== 'scene' && Object.keys(override).length
      ? '<small>此场景有单独设置，右侧预览以该设置为准。切换到「当前印花 · 当前场景」可调整。</small>' : '';
    const choices = [['all','全部印花 · 全部场景'],['selected','勾选印花 · 全部场景'],['scene','当前印花 · 当前场景']];
    const range = '<div class="quality-scope"><label>调整范围<select data-placement-scope data-edit>'+
      choices.map(([id,name])=>'<option value="'+id+'" '+(state.scope===id?'selected':'')+'>'+name+'</option>').join('')+
      '</select></label>'+restore+note+'</div>';
    return range;
  }
  function fields(esc) {
    const state = context();
    if (state.fixed || !state.sceneKey) return '';
    const caps = effectiveCapabilities(state);
    if (!(caps.acrylic || caps.chain || caps.stake || caps.hook)) return '';
    const hasAccessory = Boolean(caps.chain || caps.stake || caps.hook);
    const openKey = openKeyFor(state, caps);
    if (manualKey !== openKey) {
      manualKey = openKey;
      manualOpen = null;
    }
    const isOpen = manualOpen !== null ? manualOpen : (hasAccessory || Boolean(picking));
    const override=local(state);
    const scoped=state.scope==='scene'?override:state.settings.artwork_placements?.[state.art]||{};
    const read = editingValue;
    const checkbox = (key,label) => '<label class="check-label"><input type="checkbox" data-quality-field="'+key+'" '+
      (read(key)?'checked':'')+' data-edit>'+label+'</label>';
    const inspWarnings = read('acrylic') && Array.isArray(state.acrylicInspection?.warnings)
      ? state.acrylicInspection.warnings : [];
    const acrylicWarning = inspWarnings.length
      ? '<div class="acrylic-inspect-warning" role="status"><strong>亚克力描边预检提醒（不影响继续导出）</strong><ul>' +
        inspWarnings.map(w => '<li>' + esc(w.message || w) + '</li>').join('') + '</ul></div>'
      : '';
    const acrylic = caps.acrylic ? checkbox('acrylic','添加透明亚克力边')+(read('acrylic')?
      '<label>边宽 · 主体最长边的 %<input type="number" min="0.3" max="8" step="0.1" data-quality-field="acrylic_width" value="'+esc(read('acrylic_width'))+'" data-edit></label>'+acrylicWarning:'') : '';
    const attachment = hasAccessory ? checkbox('match_hanging','让配件跟随印花轮廓') : '';
    const hint = caps.acrylic && !hasAccessory
      ? '<small class="quality-hint">'+(state.capabilitiesLoading
        ? '正在检测模板链条与插杆图层，当前可先开启透明亚克力边'
        : '当前模板未检测到独立链条或插杆图层，仅显示亚克力边')+'</small>'
      : '';
    const buttons = read('match_hanging') && state.url ? [[caps.chain,'attachment_points','校正挂点'],[caps.stake,'stake_point','校正插杆位置']]
      .filter(([available])=>available).map(([,key,name])=>'<button type="button" data-quality-pick="'+key+'" data-edit>'+name+'</button>').join('') : '';
    const custom = Object.keys(scoped).filter(key=>Object.hasOwn(defaults,key));
    const reset = custom.length && state.scope !== 'all' ? '<button data-quality-reset data-edit>恢复默认配件设置</button>' : '';
    const calibrated = ['attachment_points','stake_point'].some(key=>Object.hasOwn(override,key));
    const auto = calibrated ? '<button data-quality-auto data-edit>恢复自动连接点</button>' : '';
    return '<details class="quality-options" data-quality-details '+(isOpen?'open':'')+'><summary>轮廓与配件</summary><div class="quality-options-body">'+
      acrylic+attachment+hint+'<div class="quality-actions">'+buttons+auto+reset+'</div>'+picker(state,esc)+'</div></details>';
  }
  function picker(state,esc) {
    if (!picking || picking.art!==state.art || picking.scene!==state.sceneKey) return '';
    const isChain=picking.key==='attachment_points';
    const instruction=isChain ? (picking.index===0?'选择左挂点':'选择右挂点') : '选择插杆与图案相接的位置';
    const markers=picking.points.map(([x,y],i)=>'<span class="quality-marker" style="left:'+x*100+'%;top:'+y*100+'%">'+(isChain?(i?'右':'左'):'杆')+'</span>').join('');
    return '<div class="quality-picker"><p role="status">'+instruction+' · 仅用于当前印花和场景</p><div class="quality-image" data-quality-image><img src="'+esc(state.url)+'" alt="待校正连接点的印花">'+markers+'</div>'+
      '<div class="quality-coords"><label>横向 %<input type="number" min="0" max="100" step="0.1" data-quality-coord="0" value="'+Math.round(picking.points[picking.index][0]*1000)/10+'"></label>'+
      '<label>纵向 %<input type="number" min="0" max="100" step="0.1" data-quality-coord="1" value="'+Math.round(picking.points[picking.index][1]*1000)/10+'"></label></div>'+
      '<div class="quality-actions"><button data-quality-next data-edit>'+(isChain&&!picking.index?'下一步 · 右挂点':'保存连接点')+'</button><button data-quality-cancel>取消</button></div></div>';
  }
  function start(key) {
    const state=context();
    if (!state.art || !state.sceneKey || !state.url) return;
    const saved=effective(key);
    picking={key,art:state.art,scene:state.sceneKey,index:0,confirmed:saved?[true,true]:[false,false],points:structuredClone(saved || (key==='attachment_points'?[[.25,.15],[.75,.15]]:[[.5,.90]]))};
    manualKey = openKeyFor(state, effectiveCapabilities(state));
    manualOpen = true;
  }
  function setPoint(axis,value) {
    if (picking && Number.isFinite(value)) {
      picking.points[picking.index][axis]=Math.max(0,Math.min(1,value));
      picking.confirmed[picking.index]=true;
    }
  }
  function next() {
    const state=context();
    if (!picking || picking.art!==state.art || picking.scene!==state.sceneKey) return false;
    if (!picking.confirmed[picking.index]) throw Error('请点击图案上的连接点，或填写横向和纵向位置');
    if (picking.key==='attachment_points' && !picking.index) { picking.index=1;return false; }
    if (picking.points.length===2 && picking.points[1][0]-picking.points[0][0]<.015) throw Error('左右挂点应至少相隔图宽的 1.5%');
    write(picking.key,picking.points,'scene');picking=null;return true;
  }
  return {effective,editingValue,write,fields,scopeFields,scopeLabel,start,setPoint,next,positionKeys,clear,
    closePicker(){picking=null;},
    setOpen(value){
      const state = context();
      manualKey = openKeyFor(state, effectiveCapabilities(state));
      manualOpen = Boolean(value);
    }};
}

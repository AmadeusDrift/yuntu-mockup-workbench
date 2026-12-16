const defaultRename = {
  mode: 'keep',
  sequence_start: '',
  template: '{name}',
  prefix: '',
  suffix: '',
  replace_rules: '',
  case_mode: 'keep',
  conflict_policy: 'dedupe',
};

const defaults = {
  trim: 'transparent',
  white_threshold: 235,
  padding: 0,
  size_mode: 'original',
  unit: 'px',
  width: 0,
  height: 0,
  longest: 0,
  artwork_scale: 100,
  fit: 'contain',
  ppi: 300,
  quality: 92,
  format: 'keep',
  sharpen: 0,
  max_file_size_kb: 0,
  enable_crop: true,
  enable_resize: true,
  enable_rename: false,
  rotate: 0,
  flip_h: false,
  flip_v: false,
  crop_mode: 'none',
  crop_aspect: 'free',
  crop_aspect_w: 1,
  crop_aspect_h: 1,
  crop_position: 'center',
  crop_rect: null,
  circle_center: null,
  crop_overrides: {},
  naming: {folder: '{name}', image: '{name}', start: 1},
  rename: structuredClone(defaultRename),
  output_layout: 'flat',
  input_layout: 'flat',
  input_exclude: [],
  input_recursive: true,
  exclude_junk_dirs: false,
  prefer_png_over_jpg: false,
  allow_nested_output: false,
  workers: 0,
};

const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const options = (rows, value) => rows.map(([key, label]) => `<option value="${esc(key)}" ${String(key) === String(value) ? 'selected' : ''}>${esc(label)}</option>`).join('');
const active = task => ['running', 'paused', 'stopping'].includes(task?.status);
const fmtBytes = n => {
  if (!Number.isFinite(n) || n <= 0) return '—';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
};

function isLossless(s) {
  const cropNoop = !s.enable_crop || (
    s.trim === 'none' && !Number(s.padding) && !Number(s.rotate)
    && !s.flip_h && !s.flip_v && s.crop_mode === 'none'
  );
  if (!cropNoop) return false;
  if (!s.enable_resize) return true;
  return s.size_mode === 'original' && !Number(s.sharpen) && s.format === 'keep' && !Number(s.max_file_size_kb);
}

function detectPreset(s) {
  if (s.enable_rename && !s.enable_crop && !s.enable_resize) return 'rename';
  if (s.enable_resize && !s.enable_crop && !s.enable_rename) return 'resize';
  if (s.enable_crop && !s.enable_resize && !s.enable_rename) return 'crop';
  return 'custom';
}

export function createArtworkAdjust({request, choose, notify, refresh, state, connected, useForMockup}) {
  let pref = {input: '', output: '', preview_source: '', limit: 0, settings: structuredClone(defaults)};
  let loaded = false, busy = false, preview = null, previewKey = '', flight = null;
  let background = 'checker', previewTab = 'compare';
  let files = [], total = 0, offset = 0, listing = 0;
  let templateSlots = [], slotsLoaded = false;
  let renameData = null, renameQuery = '', renameOffset = 0, renameLoading = false, renameTimer = null, renameReqToken = 0;
  let saveTimer = null, saveChain = Promise.resolve(), latestResult = '', lastCompletedOutput = '';
  let dragState = null;

  const root = () => document.querySelector('.adjust-page');
  const source = () => pref.preview_source || pref.input;
  const key = () => JSON.stringify([source(), pref.settings]);
  const locked = () => busy || !connected() || active(state().task) || !!window.workbenchUpdateInstalling;

  function mergeSettings(raw) {
    const merged = {
      ...structuredClone(defaults),
      ...(raw || {}),
      naming: {...defaults.naming, ...(raw?.naming || {})},
      rename: {...defaultRename, ...(raw?.rename || {})},
      crop_overrides: {...(raw?.crop_overrides || {})},
    };
    return merged;
  }

  function currentOverrideKey() {
    return pref.preview_source || preview?.source || '';
  }

  function currentRect() {
    const ov = pref.settings.crop_overrides?.[currentOverrideKey()];
    if (ov && typeof ov.w === 'number') return ov;
    if (pref.settings.crop_rect) return pref.settings.crop_rect;
    if (preview?.applied_rect) return preview.applied_rect;
    return {x: 0.1, y: 0.1, w: 0.8, h: 0.8};
  }

  function currentCircle() {
    const ov = pref.settings.crop_overrides?.[currentOverrideKey()];
    if (ov && typeof ov.cx === 'number') return ov;
    if (pref.settings.circle_center) return pref.settings.circle_center;
    if (preview?.auto_circle) return preview.auto_circle;
    return {cx: 0.5, cy: 0.5, r: 1.0};
  }

  function render() {
    const s = pref.settings;
    const preset = detectPreset(s);
    const lossless = isLossless(s);
    const conflictCount = renameData?.conflict_count || 0;
    const slotOpts = templateSlots.length
      ? '<option value="">从模板库读取槽位尺寸…</option>' + templateSlots.map((sl, idx) =>
          `<option value="${idx}">${esc(sl.label)}</option>`
        ).join('')
      : '<option value="">暂无已导入模板（可在模板管理导入 PSD）</option>';

    return `<section class="adjust-page">
      <div class="page-heading">
        <div>
          <h1>图片处理</h1>
          <p>裁图去底旋转、批量改尺寸控体积、批量改命名与极速无损复制，原图永不覆盖。</p>
        </div>
        <span class="badge">独立处理 · 无需 PSD</span>
      </div>

      <div class="adjust-preset-bar" role="region" aria-label="快捷模式">
        <div class="adjust-presets" role="group" aria-label="处理模式预设">
          <button type="button" data-adjust-preset="custom" aria-pressed="${preset === 'custom'}" data-adjust-edit>全部自定义</button>
          <button type="button" data-adjust-preset="resize" aria-pressed="${preset === 'resize'}" data-adjust-edit>仅改尺寸</button>
          <button type="button" data-adjust-preset="crop" aria-pressed="${preset === 'crop'}" data-adjust-edit>仅裁图 / 去底</button>
          <button type="button" data-adjust-preset="rename" aria-pressed="${preset === 'rename'}" data-adjust-edit>仅批量改命名</button>
        </div>
        <span id="adjust-lossless-pill" class="adjust-lossless-pill" ${lossless ? '' : 'hidden'}>⚡ 极速无损复制：不重压缩像素，画质零损失</span>
      </div>

      <div id="adjust-done-bar" class="adjust-done-bar" ${lastCompletedOutput ? '' : 'hidden'}>
        <span id="adjust-done-text">✓ 处理完成，结果已保存到新目录</span>
        <div class="actions">
          <button type="button" data-adjust-action="open-output">打开输出文件夹</button>
          <button type="button" class="primary" data-adjust-action="use-for-mockup">直接用此结果去套图 ↗</button>
        </div>
      </div>

      <div class="adjust-layout">
        <section class="adjust-settings" aria-label="图片处理参数">
          <!-- Input & Output -->
          <div class="adjust-card">
            <div class="adjust-card-header">
              <h2 class="adjust-card-title"><span>00</span> 输入与输出</h2>
            </div>
            <div class="adjust-card-body">
              <label>输入文件夹
                <div class="adjust-path">
                  <input data-adjust-pref="input" value="${esc(pref.input)}" placeholder="选择要处理的图片文件夹" data-adjust-edit>
                  <button type="button" data-adjust-action="input" data-adjust-edit>选择文件夹</button>
                </div>
              </label>
              <div class="adjust-inline-checks">
                <label><input type="checkbox" data-adjust-setting="input_recursive" ${s.input_recursive ? 'checked' : ''} data-adjust-edit>包含子目录</label>
                <label><input type="checkbox" data-adjust-setting="exclude_junk_dirs" ${s.exclude_junk_dirs ? 'checked' : ''} data-adjust-edit>排除杂项目录</label>
                <label><input type="checkbox" data-adjust-setting="prefer_png_over_jpg" ${s.prefer_png_over_jpg ? 'checked' : ''} data-adjust-edit>同名 PNG 优先</label>
              </div>
              <label>当前预览图（可单张导出）
                <div class="adjust-path">
                  <input data-adjust-pref="preview_source" value="${esc(pref.preview_source)}" placeholder="选择单张图片或从下方缩略图点选" data-adjust-edit>
                  <button type="button" data-adjust-action="source" data-adjust-edit>选择图片</button>
                </div>
              </label>
              <div id="adjust-file-list"></div>
              <label>输出保存文件夹
                <div class="adjust-path">
                  <input data-adjust-pref="output" value="${esc(pref.output)}" placeholder="选择导出保存位置（永不覆盖原图）" data-adjust-edit>
                  <button type="button" data-adjust-action="output" data-adjust-edit>选择位置</button>
                </div>
              </label>
              <div class="form-grid">
                <label>输出目录结构
                  <select data-adjust-setting="output_layout" data-adjust-edit>
                    ${options([
                      ['flat', '平铺输出到单个目录（推荐）'],
                      ['preserve_tree', '保留原相对子目录结构'],
                      ['legacy_folder', '每图独立子目录（兼容旧版）'],
                    ], s.output_layout)}
                  </select>
                </label>
                <label>处理数量上限 · 0 为全部
                  <input type="number" min="0" data-adjust-pref="limit" value="${esc(pref.limit)}" data-adjust-edit>
                </label>
              </div>
              <div class="adjust-inline-checks">
                <label><input type="checkbox" data-adjust-setting="allow_nested_output" ${s.allow_nested_output ? 'checked' : ''} data-adjust-edit>允许输出到输入目录下的新建子目录（扫描时自动排除）</label>
              </div>
            </div>
          </div>

          <!-- Card 1: Crop & Background & Rotate -->
          <div class="adjust-card ${s.enable_crop ? '' : 'disabled-card'}" data-card="crop">
            <div class="adjust-card-header">
              <h2 class="adjust-card-title"><span>01</span> 裁图与去底旋转</h2>
              <label class="adjust-switch"><input type="checkbox" data-adjust-setting="enable_crop" ${s.enable_crop ? 'checked' : ''} data-adjust-edit>启用</label>
            </div>
            <div class="adjust-card-body">
              <div class="form-grid">
                <label>自动去底 / 裁边
                  <select data-adjust-setting="trim" data-adjust-edit>
                    ${options([
                      ['none', '不裁边 · 保留原画布'],
                      ['transparent', '裁去透明边缘'],
                      ['cutout', '去白底并裁至贴边'],
                      ['black_cutout', '去外部黑底并裁至贴边'],
                      ['white', '裁去外围白边'],
                    ], s.trim)}
                  </select>
                </label>
                <label>裁后留边 · 原图 px
                  <input type="number" min="0" max="20000" step="1" data-adjust-setting="padding" value="${esc(s.padding)}" data-adjust-edit>
                </label>
              </div>
              <div class="form-grid" data-show-when="white-threshold" ${['cutout', 'white'].includes(s.trim) ? '' : 'hidden'}>
                <label>白底阈值档位
                  <select data-adjust-setting="white_threshold" data-adjust-edit>
                    ${options([
                      [245, '较严（245 · 保护浅灰细节）'],
                      [235, '标准（235 · 推荐）'],
                      [225, '较宽（225 · 强力去灰白底）'],
                    ], s.white_threshold)}
                  </select>
                </label>
                <div class="adjust-ratio">外围连通抠底，保留封闭内部细节</div>
              </div>
              <div>
                <small class="field-help" style="display:block;margin-bottom:5px">旋转与翻转（先自动矫正 EXIF 方向）</small>
                <div class="adjust-btn-row">
                  <button type="button" data-adjust-rotate="0" aria-pressed="${s.rotate === 0}" data-adjust-edit>0° 原方向</button>
                  <button type="button" data-adjust-rotate="270" aria-pressed="${s.rotate === 270}" data-adjust-edit>↺ 左转 90°</button>
                  <button type="button" data-adjust-rotate="90" aria-pressed="${s.rotate === 90}" data-adjust-edit>↻ 右转 90°</button>
                  <button type="button" data-adjust-rotate="180" aria-pressed="${s.rotate === 180}" data-adjust-edit>180°</button>
                  <button type="button" data-adjust-toggle="flip_h" aria-pressed="${!!s.flip_h}" data-adjust-edit>⇄ 水平翻转</button>
                  <button type="button" data-adjust-toggle="flip_v" aria-pressed="${!!s.flip_v}" data-adjust-edit>⇅ 垂直翻转</button>
                </div>
              </div>
              <label>裁切 / 切分形态
                <select data-adjust-setting="crop_mode" data-adjust-edit>
                  ${options([
                    ['none', '不裁切 · 单图输出'],
                    ['rect', '矩形裁切（自由 / 比例 / 拖拽框）'],
                    ['circle', '圆形裁切（PNG 透明抗锯齿 + 智能取景）'],
                    ['triptych', '三联竖图切分（输出 -01 / -02 / -03）'],
                    ['squares', '长图切多张正方形（尾部重叠补齐）'],
                  ], s.crop_mode)}
                </select>
              </label>

              <div class="adjust-subpanel" data-show-when="crop-rect" ${s.crop_mode === 'rect' ? '' : 'hidden'}>
                <div class="form-grid">
                  <label>矩形比例
                    <select data-adjust-setting="crop_aspect" data-adjust-edit>
                      ${options([
                        ['free', '自由比例 / 手动拖拽'],
                        ['1:1', '1:1 正方形'],
                        ['4:5', '4:5 竖版主图'],
                        ['3:4', '3:4 竖图'],
                        ['4:3', '4:3 横图'],
                        ['16:9', '16:9 宽屏'],
                        ['custom', '自定义 W:H'],
                      ], s.crop_aspect)}
                    </select>
                  </label>
                  <label>批量对齐位置
                    <select data-adjust-rect-position data-adjust-edit>
                      ${options([['center', '居中'], ['top', '偏上'], ['bottom', '偏下']], s.crop_position === 'auto' ? 'center' : s.crop_position)}
                    </select>
                  </label>
                </div>
                <div class="form-grid" data-show-when="crop-aspect-custom" ${s.crop_aspect === 'custom' ? '' : 'hidden'}>
                  <label>比例宽 W<input type="number" min="0.1" max="1000" step="0.1" data-adjust-setting="crop_aspect_w" value="${esc(s.crop_aspect_w)}" data-adjust-edit></label>
                  <label>比例高 H<input type="number" min="0.1" max="1000" step="0.1" data-adjust-setting="crop_aspect_h" value="${esc(s.crop_aspect_h)}" data-adjust-edit></label>
                </div>
                <p class="field-help">可在右侧原图预览上直接拖动蓝色裁切框和右下角手柄微调，支持单张覆盖。</p>
              </div>

              <div class="adjust-subpanel" data-show-when="crop-circle" ${s.crop_mode === 'circle' ? '' : 'hidden'}>
                <label>圆形取景策略
                  <select data-adjust-circle-position data-adjust-edit>
                    ${options([
                      ['auto', '智能自动取景（避开切割头部 / 主体边缘）'],
                      ['top', '偏上取景'],
                      ['center', '居中取景'],
                      ['bottom', '偏下取景'],
                    ], s.crop_position)}
                  </select>
                </label>
                <p class="field-help">输出透明抗锯齿圆形 PNG。可在右侧原图直接拖拽圆心或缩放半径，支持仅应用到当前图或恢复默认。</p>
              </div>

              <div class="adjust-subpanel" data-show-when="crop-split" ${['triptych', 'squares'].includes(s.crop_mode) ? '' : 'hidden'}>
                <p class="field-help" id="adjust-split-help">${s.crop_mode === 'triptych'
                  ? '居中共享裁切后均分为 3 张同尺寸竖图，自动附加 -01 / -02 / -03 后缀。'
                  : '沿长边以短边为边长连续切出多张正方形，尾部不足一张自动向前重叠补齐。'}</p>
              </div>
            </div>
          </div>

          <!-- Card 2: Resize & Format & Volume -->
          <div class="adjust-card ${s.enable_resize ? '' : 'disabled-card'}" data-card="resize">
            <div class="adjust-card-header">
              <h2 class="adjust-card-title"><span>02</span> 改尺寸与格式体积</h2>
              <label class="adjust-switch"><input type="checkbox" data-adjust-setting="enable_resize" ${s.enable_resize ? 'checked' : ''} data-adjust-edit>启用</label>
            </div>
            <div class="adjust-card-body">
              <label>一键读取模板库槽位尺寸
                <select id="adjust-template-slot" data-adjust-slot-picker data-adjust-edit>${slotOpts}</select>
              </label>
              <label>尺寸调整方式（默认绝不拉伸变形）
                <select data-adjust-setting="size_mode" data-adjust-edit>
                  ${options([
                    ['original', '保留当前像素尺寸'],
                    ['longest', '最长边等比缩放'],
                    ['width', '指定宽度 · 高度等比'],
                    ['height', '指定高度 · 宽度等比'],
                    ['box', '指定宽高画布（按适配方式放入）'],
                    ['artwork_scale', '原画布内缩放主体（1%–200%）'],
                  ], s.size_mode)}
                </select>
              </label>
              <div class="form-grid" data-show-when="resize-dims" ${['original', 'artwork_scale'].includes(s.size_mode) ? 'hidden' : ''}>
                <label>尺寸单位
                  <select data-adjust-setting="unit" data-adjust-edit>
                    ${options([['px', '像素 px'], ['cm', '厘米 cm'], ['mm', '毫米 mm']], s.unit)}
                  </select>
                </label>
                <div class="adjust-ratio" id="adjust-ratio-label">${s.size_mode === 'box' ? '按下方适配方式放入' : '锁定原始宽高比'}</div>
                <label data-dim-field="longest" ${s.size_mode === 'longest' ? '' : 'hidden'}>最长边 · <span data-unit-label>${esc(s.unit)}</span>
                  <input type="number" min="0" max="20000" step="${s.unit === 'px' ? 1 : 0.01}" data-adjust-setting="longest" value="${esc(s.longest || s.width)}" data-adjust-edit>
                </label>
                <label data-dim-field="width" ${['width', 'box'].includes(s.size_mode) ? '' : 'hidden'}>宽度 · <span data-unit-label>${esc(s.unit)}</span>
                  <input type="number" min="0" max="20000" step="${s.unit === 'px' ? 1 : 0.01}" data-adjust-setting="width" value="${esc(s.width)}" data-adjust-edit>
                </label>
                <label data-dim-field="height" ${['height', 'box'].includes(s.size_mode) ? '' : 'hidden'}>高度 · <span data-unit-label>${esc(s.unit)}</span>
                  <input type="number" min="0" max="20000" step="${s.unit === 'px' ? 1 : 0.01}" data-adjust-setting="height" value="${esc(s.height)}" data-adjust-edit>
                </label>
              </div>
              <label data-show-when="resize-scale" ${s.size_mode === 'artwork_scale' ? '' : 'hidden'}>画布内主体缩放比例 · %（保持原画布像素不变）
                <input type="number" min="1" max="200" step="1" data-adjust-setting="artwork_scale" value="${esc(s.artwork_scale)}" data-adjust-edit>
              </label>
              <label data-show-when="resize-fit" ${s.size_mode === 'box' ? '' : 'hidden'}>画布适配方式
                <select data-adjust-setting="fit" data-adjust-edit>
                  ${options([
                    ['contain', '完整放入 · 等比留透明/白边（默认）'],
                    ['tight', '等比贴边 · 宽高为上限不加边'],
                    ['cover', '等比铺满 · 居中裁切超出部分'],
                    ['stretch', '强制拉伸填满（会变形）'],
                  ], s.fit)}
                </select>
              </label>
              <div class="form-grid">
                <label>输出格式
                  <select data-adjust-setting="format" data-adjust-edit>
                    ${options([
                      ['keep', '保持原格式（透明自动转 PNG）'],
                      ['png', 'PNG · 无损保留透明'],
                      ['jpg', 'JPG · 白色底'],
                      ['webp', 'WebP · 高压缩比'],
                    ], s.format)}
                  </select>
                </label>
                <label>分辨率 · DPI / PPI
                  <input type="number" min="1" max="2400" step="1" data-adjust-setting="ppi" value="${esc(s.ppi)}" data-adjust-edit>
                </label>
                <label>JPG / WebP 质量 · 1–100
                  <input type="number" min="1" max="100" step="1" data-adjust-setting="quality" value="${esc(s.quality)}" data-adjust-edit>
                </label>
                <label>轻度锐化 · 0–100
                  <input type="number" min="0" max="100" step="1" data-adjust-setting="sharpen" value="${esc(s.sharpen)}" data-adjust-edit>
                </label>
              </div>
              <label>目标文件体积上限 · KB（0 为不限，对 JPG/WebP 二分降质达标）
                <input type="number" min="0" max="512000" step="10" data-adjust-setting="max_file_size_kb" value="${esc(s.max_file_size_kb)}" data-adjust-edit>
              </label>
              <div class="adjust-size-chips">
                ${[[0, '不限'], [500, '≤ 500 KB'], [2048, '≤ 2 MB'], [5120, '≤ 5 MB']].map(([kb, label]) =>
                  `<button type="button" data-adjust-maxkb="${kb}" aria-pressed="${Number(s.max_file_size_kb) === kb}" data-adjust-edit>${label}</button>`
                ).join('')}
              </div>
              <p id="adjust-size-hint" class="field-help"></p>
            </div>
          </div>

          <!-- Card 3: Batch Rename -->
          <div class="adjust-card ${s.enable_rename ? '' : 'disabled-card'}" data-card="rename">
            <div class="adjust-card-header">
              <h2 class="adjust-card-title"><span>03</span> 批量改命名</h2>
              <label class="adjust-switch"><input type="checkbox" data-adjust-setting="enable_rename" ${s.enable_rename ? 'checked' : ''} data-adjust-edit>启用</label>
            </div>
            <div class="adjust-card-body">
              <div class="form-grid">
                <label>基础命名模式
                  <select data-adjust-rename="mode" data-adjust-edit>
                    ${options([
                      ['keep', '保留原文件名'],
                      ['sequence', '起始名称自动递增'],
                      ['template', '自定义模板规则'],
                    ], s.rename.mode)}
                  </select>
                </label>
                <label>大小写转换
                  <select data-adjust-rename="case_mode" data-adjust-edit>
                    ${options([['keep', '保持原样'], ['upper', '全大写 (ABC)'], ['lower', '全小写 (abc)']], s.rename.case_mode)}
                  </select>
                </label>
              </div>
              <label data-show-when="rename-sequence" ${s.rename.mode === 'sequence' ? '' : 'hidden'}>起始名称（必须以数字结尾，自动识别补零位数递增）
                <input data-adjust-rename="sequence_start" value="${esc(s.rename.sequence_start)}" placeholder="例如：HUWE-ZQ-JIT-00001" data-adjust-edit>
              </label>
              <label data-show-when="rename-template" ${s.rename.mode === 'template' ? '' : 'hidden'}>模板规则（支持 {name}、{index:04}、{width}x{height}）
                <input data-adjust-rename="template" value="${esc(s.rename.template)}" placeholder="例如：{name}_{index:04}_{width}x{height}" data-adjust-edit>
              </label>
              <div class="form-grid">
                <label>添加前缀
                  <input data-adjust-rename="prefix" value="${esc(s.rename.prefix)}" placeholder="如 NEW_" data-adjust-edit>
                </label>
                <label>添加后缀
                  <input data-adjust-rename="suffix" value="${esc(s.rename.suffix)}" placeholder="如 _2000px" data-adjust-edit>
                </label>
              </div>
              <label>查找替换（多行，每行 <code>旧词=&gt;新词</code>；只写词则删除）
                <textarea data-adjust-rename="replace_rules" placeholder="_副本&#10;OLD_=>NEW_" data-adjust-edit>${esc(s.rename.replace_rules)}</textarea>
              </label>
              <label>重名冲突策略
                <select data-adjust-rename="conflict_policy" data-adjust-edit>
                  ${options([
                    ['dedupe', '自动补 _2 / _3 后缀（安全去重）'],
                    ['error', '严格报错拦截（不允许重名）'],
                  ], s.rename.conflict_policy)}
                </select>
              </label>
              <p class="field-help">执行顺序固定：基础名 → 查找替换 → 前后缀 → 大小写 → 非法字符/保留名防护 → 多切分后缀 → 重名守卫。</p>
            </div>
          </div>
        </section>

        <!-- Right Preview Pane -->
        <section class="adjust-preview" aria-label="图片处理预览">
          <header class="adjust-preview-header">
            <div class="adjust-view-tabs" role="tablist" aria-label="预览视图切换">
              <button type="button" role="tab" data-adjust-tab="compare" aria-selected="${previewTab === 'compare'}">图片前后对比</button>
              <button type="button" role="tab" data-adjust-tab="rename" aria-selected="${previewTab === 'rename'}">改名对照预览 <span id="adjust-rename-badge" class="adjust-tab-badge ${conflictCount ? 'danger' : ''}" ${renameData ? '' : 'hidden'}>${conflictCount ? `${conflictCount} 冲突` : `${renameData?.total_outputs || 0}`}</span></button>
            </div>
            <button type="button" data-adjust-action="preview" data-adjust-edit>更新预览</button>
          </header>

          <div class="adjust-preview-toolbar" id="adjust-compare-toolbar" ${previewTab === 'compare' ? '' : 'hidden'}>
            <div class="adjust-backgrounds" role="group" aria-label="预览背景">
              ${[['checker', '透明格'], ['dark', '深色'], ['white', '白色']].map(([id, label]) =>
                `<button type="button" data-adjust-background="${id}" aria-pressed="${background === id}">${label}</button>`
              ).join('')}
            </div>
            <small id="adjust-preview-meta-hint" class="field-help"></small>
          </div>

          <div class="adjust-preview-body">
            <div id="adjust-preview-content" ${previewTab === 'compare' ? '' : 'hidden'}></div>
            <div id="adjust-rename-panel" class="adjust-rename-panel" ${previewTab === 'rename' ? '' : 'hidden'}>
              <div class="adjust-rename-controls">
                <input id="adjust-rename-search" type="search" value="${esc(renameQuery)}" placeholder="搜索原文件名或新文件名…">
                <button type="button" data-adjust-action="refresh-rename">刷新对照表</button>
              </div>
              <div id="adjust-rename-summary" class="adjust-rename-summary"></div>
              <div id="adjust-rename-table-host" class="adjust-rename-table-wrap"></div>
              <div id="adjust-rename-pager" class="adjust-rename-pager"></div>
            </div>
          </div>
        </section>
      </div>

      <footer class="adjust-footer">
        <div class="adjust-footer-info">
          <strong id="adjust-summary">${pref.preview_source ? esc(pref.preview_source.split(/[\\/]/).pop()) : '选择图片或文件夹后开始处理'}</strong>
          <small id="adjust-footer-note">新建独立批次目录导出，原始文件绝不被修改</small>
        </div>
        <div class="actions">
          <button type="button" data-adjust-action="export-one" data-adjust-edit>导出当前图</button>
          <button type="button" class="primary" data-adjust-action="batch" data-adjust-edit>开始批量处理</button>
        </div>
      </footer>
    </section>`;
  }

  function syncFormUI() {
    const r = root();
    if (!r) return;
    const s = pref.settings;
    const preset = detectPreset(s);
    const lossless = isLossless(s);

    r.querySelectorAll('[data-adjust-preset]').forEach(btn => {
      btn.setAttribute('aria-pressed', String(btn.dataset.adjustPreset === preset));
    });
    const pill = r.querySelector('#adjust-lossless-pill');
    if (pill) pill.hidden = !lossless;

    const doneBar = r.querySelector('#adjust-done-bar');
    if (doneBar) doneBar.hidden = !lastCompletedOutput;

    r.querySelector('[data-card="crop"]')?.classList.toggle('disabled-card', !s.enable_crop);
    r.querySelector('[data-card="resize"]')?.classList.toggle('disabled-card', !s.enable_resize);
    r.querySelector('[data-card="rename"]')?.classList.toggle('disabled-card', !s.enable_rename);

    const show = (selector, visible) => {
      const el = r.querySelector(selector);
      if (el) el.hidden = !visible;
    };
    show('[data-show-when="white-threshold"]', ['cutout', 'white'].includes(s.trim));
    show('[data-show-when="crop-rect"]', s.crop_mode === 'rect');
    show('[data-show-when="crop-aspect-custom"]', s.crop_mode === 'rect' && s.crop_aspect === 'custom');
    show('[data-show-when="crop-circle"]', s.crop_mode === 'circle');
    show('[data-show-when="crop-split"]', ['triptych', 'squares'].includes(s.crop_mode));
    const splitHelp = r.querySelector('#adjust-split-help');
    if (splitHelp) {
      splitHelp.textContent = s.crop_mode === 'triptych'
        ? '居中共享裁切后均分为 3 张同尺寸竖图，自动附加 -01 / -02 / -03 后缀。'
        : '沿长边以短边为边长连续切出多张正方形，尾部不足一张自动向前重叠补齐。';
    }

    show('[data-show-when="resize-dims"]', !['original', 'artwork_scale'].includes(s.size_mode));
    show('[data-dim-field="longest"]', s.size_mode === 'longest');
    show('[data-dim-field="width"]', ['width', 'box'].includes(s.size_mode));
    show('[data-dim-field="height"]', ['height', 'box'].includes(s.size_mode));
    show('[data-show-when="resize-scale"]', s.size_mode === 'artwork_scale');
    show('[data-show-when="resize-fit"]', s.size_mode === 'box');
    const ratioLabel = r.querySelector('#adjust-ratio-label');
    if (ratioLabel) ratioLabel.textContent = s.size_mode === 'box' ? '按下方适配方式放入' : '锁定原始宽高比';
    r.querySelectorAll('[data-unit-label]').forEach(el => { el.textContent = s.unit; });

    show('[data-show-when="rename-sequence"]', s.rename.mode === 'sequence');
    show('[data-show-when="rename-template"]', s.rename.mode === 'template');

    r.querySelectorAll('[data-adjust-rotate]').forEach(btn => {
      btn.setAttribute('aria-pressed', String(Number(btn.dataset.adjustRotate) === Number(s.rotate)));
    });
    r.querySelectorAll('[data-adjust-toggle]').forEach(btn => {
      btn.setAttribute('aria-pressed', String(Boolean(s[btn.dataset.adjustToggle])));
    });
    r.querySelectorAll('[data-adjust-maxkb]').forEach(btn => {
      btn.setAttribute('aria-pressed', String(Number(btn.dataset.adjustMaxkb) === Number(s.max_file_size_kb)));
    });

    r.querySelectorAll('[data-adjust-tab]').forEach(btn => {
      btn.setAttribute('aria-selected', String(btn.dataset.adjustTab === previewTab));
    });
    show('#adjust-compare-toolbar', previewTab === 'compare');
    show('#adjust-preview-content', previewTab === 'compare');
    show('#adjust-rename-panel', previewTab === 'rename');

    const hint = r.querySelector('#adjust-size-hint');
    if (hint) {
      hint.textContent = s.size_mode === 'original'
        ? '保持当前像素尺寸，主体不拉伸。'
        : s.size_mode === 'artwork_scale'
          ? '保持原画布像素不变，仅居中缩放画布内主体（1%–200%）。'
          : s.unit === 'px'
            ? '支持单边最大 20,000 px，总像素上限 1 亿。'
            : `按 ${s.ppi} DPI 换算像素；修改 DPI 会同步改变输出像素数。`;
    }
    const summary = r.querySelector('#adjust-summary');
    if (summary) {
      const name = pref.preview_source ? pref.preview_source.split(/[\\/]/).pop() : '未选样本图';
      const modeTag = lossless ? '极速无损改名复制' : (s.enable_crop && s.enable_resize ? '裁图 + 改尺寸' : s.enable_crop ? '裁图处理' : s.enable_resize ? '改尺寸导出' : '自定义处理');
      summary.textContent = `${modeTag} · ${name}${total ? ` · 文件夹 ${total} 张` : ''}`;
    }
    const footerNote = r.querySelector('#adjust-footer-note');
    if (footerNote) {
      footerNote.textContent = lossless
        ? '极速无损复制通道：跳过像素编解码，直接原子校验复制到输出目录'
        : '新建独立批次目录导出，原始图片绝不被修改';
    }
  }

  function syncFormValues() {
    const r = root();
    if (!r) return;
    const s = pref.settings;
    r.querySelectorAll('[data-adjust-pref]').forEach(el => {
      const k = el.dataset.adjustPref;
      if (document.activeElement !== el) el.value = pref[k] ?? '';
    });
    r.querySelectorAll('[data-adjust-setting]').forEach(el => {
      const k = el.dataset.adjustSetting;
      if (el.type === 'checkbox') el.checked = Boolean(s[k]);
      else if (document.activeElement !== el) el.value = s[k] ?? '';
    });
    const rectPos = r.querySelector('[data-adjust-rect-position]');
    if (rectPos && document.activeElement !== rectPos) {
      rectPos.value = s.crop_position === 'auto' ? 'center' : (s.crop_position || 'center');
    }
    const circlePos = r.querySelector('[data-adjust-circle-position]');
    if (circlePos && document.activeElement !== circlePos) {
      circlePos.value = s.crop_position || 'auto';
    }
    r.querySelectorAll('[data-adjust-rename]').forEach(el => {
      const k = el.dataset.adjustRename;
      if (document.activeElement !== el) el.value = s.rename?.[k] ?? '';
    });
    syncFormUI();
  }

  function paintFiles() {
    const host = document.querySelector('#adjust-file-list');
    if (!host) return;
    host.innerHTML = files.length
      ? `<div class="adjust-file-heading"><small>文件夹 ${total} 张 · 点选样本图预览</small><div><button type="button" data-adjust-action="previous" ${offset === 0 ? 'disabled' : ''}>←</button><button type="button" data-adjust-action="next" ${offset + 12 >= total ? 'disabled' : ''}>→</button></div></div><div class="adjust-files">${files.map(file =>
          `<button type="button" data-adjust-source="${esc(file.path)}" title="${esc(file.name)}" class="${file.path === pref.preview_source ? 'selected' : ''}"><img src="${esc(file.url)}" alt="${esc(file.name)}" loading="lazy" decoding="async"${file.thumb_key ? ` data-thumb-key="${esc(file.thumb_key)}"` : ''}><span>${esc(file.name)}</span></button>`
        ).join('')}</div>`
      : '';
  }

  async function loadFiles(newOffset = 0) {
    const token = ++listing, folder = pref.input.trim();
    if (!folder) {
      files = []; total = 0; paintFiles(); syncFormUI();
      if (previewTab === 'rename') scheduleRenamePreview(10);
      return;
    }
    try {
      const result = await request('/api/artworks', {
        folder,
        offset: newOffset,
        limit: 12,
        exclude: [],
        recursive: Boolean(pref.settings.input_recursive),
        exclude_junk_dirs: Boolean(pref.settings.exclude_junk_dirs),
        prefer_png_over_jpg: Boolean(pref.settings.prefer_png_over_jpg),
      });
      if (token !== listing || folder !== pref.input.trim()) return;
      files = result.files || [];
      total = result.total || 0;
      offset = newOffset;
      if (!pref.preview_source && files.length) {
        pref.preview_source = files[0].path;
        syncFormValues();
        scheduleSave();
      }
      paintFiles();
      syncFormUI();
      locks();
      if (previewTab === 'rename' || pref.settings.enable_rename) scheduleRenamePreview(50);
    } catch (error) {
      if (token === listing) {
        files = []; total = 0; paintFiles(); notify(error.message, true);
      }
    }
  }

  async function loadTemplateSlots() {
    if (slotsLoaded) return;
    try {
      const res = await request('/api/adjust/template-slots');
      templateSlots = Array.isArray(res?.slots) ? res.slots : [];
      slotsLoaded = true;
      const sel = document.querySelector('#adjust-template-slot');
      if (sel) {
        sel.innerHTML = templateSlots.length
          ? '<option value="">从模板库读取槽位尺寸…</option>' + templateSlots.map((sl, idx) =>
              `<option value="${idx}">${esc(sl.label)}</option>`
            ).join('')
          : '<option value="">暂无已导入模板（可在模板管理导入 PSD）</option>';
      }
    } catch {
      // Ignore quietly if templates not ready
    }
  }

  function scheduleRenamePreview(delay = 220) {
    clearTimeout(renameTimer);
    renameTimer = setTimeout(() => { void loadRenamePreview(); }, delay);
  }

  async function loadRenamePreview() {
    const token = ++renameReqToken;
    renameLoading = true;
    paintRenamePanel();
    try {
      const res = await request('/api/adjust/rename-preview', {
        input: pref.input.trim(),
        source: pref.preview_source.trim(),
        output: pref.output.trim(),
        settings: structuredClone(pref.settings),
        limit: Number(pref.limit) || 0,
        query: renameQuery,
        offset: renameOffset,
        page_size: 50,
      });
      if (token !== renameReqToken) return;
      renameData = res;
      renameOffset = res.offset || 0;
    } catch (error) {
      if (token === renameReqToken) {
        renameData = {error: error.message, items: [], total_inputs: 0, total_outputs: 0, conflict_count: 0};
      }
    } finally {
      if (token === renameReqToken) {
        renameLoading = false;
        paintRenamePanel();
      }
    }
  }

  function paintRenamePanel() {
    const badge = document.querySelector('#adjust-rename-badge');
    if (badge) {
      if (!renameData || renameData.error) {
        badge.hidden = true;
      } else {
        badge.hidden = false;
        badge.className = `adjust-tab-badge ${renameData.conflict_count ? 'danger' : ''}`;
        badge.textContent = renameData.conflict_count ? `${renameData.conflict_count} 冲突` : `${renameData.total_outputs}`;
      }
    }
    const summaryHost = document.querySelector('#adjust-rename-summary');
    const tableHost = document.querySelector('#adjust-rename-table-host');
    const pagerHost = document.querySelector('#adjust-rename-pager');
    if (!summaryHost || !tableHost || !pagerHost) return;

    if (renameLoading && !renameData) {
      summaryHost.innerHTML = '<span class="adjust-stat-chip">正在计算改名对照预览…</span>';
      tableHost.innerHTML = '';
      pagerHost.innerHTML = '';
      return;
    }
    if (renameData?.error) {
      summaryHost.innerHTML = `<span class="adjust-stat-chip err">规则校验未通过：${esc(renameData.error)}</span>`;
      tableHost.innerHTML = '';
      pagerHost.innerHTML = '';
      return;
    }
    if (!renameData || !renameData.total_inputs) {
      summaryHost.innerHTML = '';
      tableHost.innerHTML = '<div class="adjust-empty"><span>Aa</span><h3>暂无待预览图片</h3><p>请在左侧选择输入文件夹或单张图片，即可实时查看原名 → 新名对照表。</p></div>';
      pagerHost.innerHTML = '';
      return;
    }

    const chips = [
      `<span class="adjust-stat-chip">输入 ${renameData.total_inputs} 张 → 输出 ${renameData.total_outputs} 个文件</span>`,
      renameData.is_lossless_copy
        ? '<span class="adjust-stat-chip ok">⚡ 极速无损复制（不解码像素）</span>'
        : '<span class="adjust-stat-chip">图像处理后输出</span>',
    ];
    if (renameData.conflict_count) {
      chips.push(`<span class="adjust-stat-chip err">重名冲突 ${renameData.conflict_count} 处（需解决后才可导出）</span>`);
    } else if (renameData.dedupe_count) {
      chips.push(`<span class="adjust-stat-chip warn">自动补后缀去重 ${renameData.dedupe_count} 处</span>`);
    } else {
      chips.push('<span class="adjust-stat-chip ok">✓ 零重名冲突</span>');
    }
    summaryHost.innerHTML = chips.join('');

    const statusLabels = {ok: '正常', deduped: '自动去重', conflict: '重名冲突', warning: '已规范化'};
    const rows = (renameData.items || []).map(item => {
      const cls = item.status === 'conflict' ? 'row-conflict' : item.status === 'deduped' ? 'row-deduped' : '';
      const outText = item.outputs.length > 1 ? item.outputs.join('\n') : item.outputs[0];
      const warnHtml = item.warnings?.length ? `<div style="font-size:10px;color:#995c0c;margin-top:2px">${esc(item.warnings.join('；'))}</div>` : '';
      return `<tr class="${cls}">
        <td>${item.index}</td>
        <td class="mono">${esc(item.rel_path)}</td>
        <td style="color:var(--muted)">→</td>
        <td class="mono">${esc(outText).replace(/\n/g, '<br>')}${warnHtml}</td>
        <td><span class="adjust-rename-status ${esc(item.status)}">${statusLabels[item.status] || item.status}</span></td>
      </tr>`;
    }).join('');

    tableHost.innerHTML = `<table class="adjust-rename-table">
      <thead><tr><th style="width:42px">#</th><th>原相对路径 / 原文件名</th><th style="width:22px"></th><th>目标新文件名</th><th style="width:76px">状态</th></tr></thead>
      <tbody>${rows || '<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:18px">没有匹配搜索条件的记录</td></tr>'}</tbody>
    </table>`;

    const matched = renameData.matched || 0;
    const ps = renameData.page_size || 50;
    const startIdx = matched ? renameOffset + 1 : 0;
    const endIdx = Math.min(matched, renameOffset + ps);
    pagerHost.innerHTML = `<span>显示 ${startIdx}–${endIdx} / 匹配 ${matched} 条</span>
      <div class="actions">
        <button type="button" data-adjust-action="rename-prev" ${renameOffset <= 0 ? 'disabled' : ''}>上一页</button>
        <button type="button" data-adjust-action="rename-next" ${renameOffset + ps >= matched ? 'disabled' : ''}>下一页</button>
      </div>`;
  }

  function renderInteractiveSourceStage(pair) {
    const s = pref.settings;
    const interactive = s.enable_crop && (s.crop_mode === 'rect' || s.crop_mode === 'circle');
    if (!interactive) {
      return `<div class="adjust-stage-box"><button type="button" class="adjust-img-btn" data-image="${esc(preview.original_url)}" data-title="原始图片"><img src="${esc(preview.original_url)}" alt="原始图片"></button></div>`;
    }
    const srcKey = currentOverrideKey();
    const hasOverride = Boolean(pref.settings.crop_overrides?.[srcKey]);
    const stageUrl = preview.crop_stage_url || preview.original_url;
    const [sw, sh] = preview.crop_stage_size || preview.source_size || [1, 1];
    let overlayHtml = '';
    if (s.crop_mode === 'rect') {
      const r = currentRect();
      overlayHtml = `<div class="adjust-crop-overlay" data-crop-kind="rect">
        <div class="adjust-crop-box" data-crop-box style="left:${(r.x * 100).toFixed(2)}%;top:${(r.y * 100).toFixed(2)}%;width:${(r.w * 100).toFixed(2)}%;height:${(r.h * 100).toFixed(2)}%">
          <span class="adjust-crop-handle" data-crop-handle="resize" title="拖动调整大小"></span>
        </div>
      </div>`;
    } else {
      const c = currentCircle();
      const minSide = Math.min(sw, sh);
      const diamW = (minSide * c.r / sw) * 100;
      const diamH = (minSide * c.r / sh) * 100;
      const leftPct = c.cx * 100 - diamW / 2;
      const topPct = c.cy * 100 - diamH / 2;
      overlayHtml = `<div class="adjust-crop-overlay" data-crop-kind="circle">
        <div class="adjust-circle-overlay" data-crop-box style="left:${leftPct.toFixed(2)}%;top:${topPct.toFixed(2)}%;width:${diamW.toFixed(2)}%;height:${diamH.toFixed(2)}%">
          <span class="adjust-circle-handle" data-crop-handle="resize" title="拖动调整半径"></span>
        </div>
      </div>`;
    }
    const stageAr = (sw / Math.max(1, sh)).toFixed(6);
    return `<div class="adjust-stage-box">
      <div class="adjust-interactive-wrap" data-interactive-wrap style="--stage-ar:${stageAr}">
        <img src="${esc(stageUrl)}" alt="裁切参考底图（可拖动裁切框）" draggable="false">
        ${overlayHtml}
      </div>
    </div>
    <div class="adjust-crop-bar">
      <span>${hasOverride ? '已保存当前单图取景覆盖' : (s.crop_mode === 'circle' && s.crop_position === 'auto' ? '智能自动取景（拖动可微调）' : '拖动框体或右下角微调')}</span>
      <div class="actions">
        <button type="button" data-adjust-action="crop-apply-global" data-adjust-edit>设为整批默认</button>
        <button type="button" data-adjust-action="crop-reset" data-adjust-edit>恢复默认</button>
      </div>
    </div>`;
  }

  function renderProcessedStage() {
    const urls = Array.isArray(preview.split_urls) && preview.split_urls.length > 1 ? preview.split_urls : null;
    if (urls) {
      const sizes = preview.split_sizes || [];
      const many = urls.length > 3;
      return `<div class="adjust-stage-box">
        <div class="adjust-split-grid ${many ? 'many' : ''}">
          ${urls.map((u, i) => {
            const tag = `-${String(i + 1).padStart(2, '0')}`;
            const sz = sizes[i] ? `${sizes[i][0]}×${sizes[i][1]}` : '';
            return `<button type="button" class="adjust-split-item" data-image="${esc(u)}" data-title="切分图 ${tag} (${sz})">
              <img src="${esc(u)}" alt="切分图 ${tag}">
              <span>${tag}${sz ? ' · ' + sz : ''}</span>
            </button>`;
          }).join('')}
        </div>
      </div>`;
    }
    return `<div class="adjust-stage-box"><button type="button" class="adjust-img-btn" data-image="${esc(preview.url)}" data-title="处理后图片"><img src="${esc(preview.url)}" alt="处理后图片"></button></div>`;
  }

  function paint() {
    const container = document.querySelector('#adjust-preview-content');
    if (!container) return;
    const stale = previewKey !== key();
    const s = pref.settings;
    if (!preview) {
      container.dataset.signature = '';
      container.innerHTML = '<div class="adjust-empty"><span>↔</span><h3>点击「更新预览」查看效果</h3><p>支持前后对比、交互拖拽矩形/圆形取景框，以及三联 / 多正方形多格切分预览。</p></div>';
    } else {
      const pair = sz => `${sz[0]} × ${sz[1]} px`;
      const interactiveSig = s.enable_crop && (s.crop_mode === 'rect' || s.crop_mode === 'circle')
        ? JSON.stringify([s.crop_mode, currentRect(), currentCircle(), Boolean(s.crop_overrides?.[currentOverrideKey()]), preview.crop_stage_url, preview.crop_stage_size])
        : 'static';
      const sig = JSON.stringify([preview.url, preview.split_urls, background, stale, interactiveSig]);
      if (container.dataset.signature !== sig) {
        container.dataset.signature = sig;
        const fmtLabel = (preview.effective_format || s.format || 'png').toUpperCase() + (preview.format_fallback ? '（透明自动转 PNG）' : '');
        const volHtml = preview.estimated_bytes
          ? `${fmtBytes(preview.estimated_bytes)}${preview.effective_quality && preview.effective_format !== 'png' ? ` · Q${preview.effective_quality}` : ''}`
          : '无损 / 未估算';
        const warnBanner = preview.size_limit_exceeded
          ? `<p class="adjust-note-warn" role="status">⚠ 当前图在最低压缩质量下仍超过 ${s.max_file_size_kb} KB 目标上限（约 ${fmtBytes(preview.estimated_bytes)}），建议缩小尺寸或切换 WebP。</p>`
          : '';
        const outCaption = preview.split_count > 1
          ? `处理后（已切分 ${preview.split_count} 张） <small>单张 ${pair(preview.output_size)}</small>`
          : `处理后 <small>${pair(preview.output_size)}</small>`;
        const interactive = s.enable_crop && (s.crop_mode === 'rect' || s.crop_mode === 'circle');
        const stageSz = preview.crop_stage_size || preview.source_size;
        const transformed = interactive && (preview.settings?.rotate || preview.settings?.flip_h || preview.settings?.flip_v || (stageSz[0] !== preview.source_size[0] || stageSz[1] !== preview.source_size[1]));
        const leftCaption = transformed
          ? `裁切底图（已应用旋转/裁边） <small>${pair(stageSz)}</small>`
          : `原图 <small>${pair(preview.source_size)}</small>`;
        container.innerHTML = `<p class="adjust-preview-status ${stale ? 'stale' : ''}" role="status">${stale ? '参数已改变，点击右上角「更新预览」查看最新效果' : '预览与当前参数一致'}</p>
          ${warnBanner}
          <div class="adjust-comparison preview-grid" data-background="${background}">
            <figure>
              <figcaption>${leftCaption}</figcaption>
              ${renderInteractiveSourceStage(pair)}
            </figure>
            <figure>
              <figcaption>${outCaption}</figcaption>
              ${renderProcessedStage()}
            </figure>
          </div>
          <div class="adjust-result-details">
            <div><small>裁后尺寸</small><b>${pair(preview.cropped_size || preview.source_size)}</b></div>
            <div><small>输出尺寸</small><b>${pair(preview.output_size)}</b></div>
            <div><small>格式与预估体积</small><b>${esc(fmtLabel)} · ${esc(volHtml)}</b></div>
            <div><small>印刷尺寸 (${preview.ppi} DPI)</small><b>${(preview.output_size[0] / preview.ppi * 2.54).toFixed(2)} × ${(preview.output_size[1] / preview.ppi * 2.54).toFixed(2)} cm</b></div>
          </div>`;
      }
    }
    syncFormUI();
  }

  function locks() {
    const r = root();
    if (!r) return;
    const disabled = locked(), s = pref.settings;
    r.querySelectorAll('[data-adjust-edit],[data-adjust-source]').forEach(el => {
      const name = el.dataset.adjustSetting, action = el.dataset.adjustAction;
      el.disabled = disabled
        || (name === 'quality' && s.format === 'png')
        || (['preview', 'export-one'].includes(action) && !source())
        || (action === 'batch' && !pref.input);
    });
  }

  function scheduleSave() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => persist().catch(error => notify(error.message, true)), 650);
  }

  function persist() {
    clearTimeout(saveTimer);
    const payload = structuredClone(pref);
    saveChain = saveChain.catch(() => {}).then(() => request('/api/adjust/preferences', payload));
    return saveChain;
  }

  function applyPreset(mode) {
    const s = pref.settings;
    if (mode === 'custom') {
      s.enable_crop = true;
      s.enable_resize = true;
      s.enable_rename = true;
    } else if (mode === 'resize') {
      s.enable_crop = false;
      s.enable_resize = true;
      s.enable_rename = false;
      if (s.size_mode === 'original') {
        s.size_mode = 'longest';
        if (!s.longest) s.longest = 2000;
      }
    } else if (mode === 'crop') {
      s.enable_crop = true;
      s.enable_resize = false;
      s.enable_rename = false;
    } else if (mode === 'rename') {
      s.enable_crop = false;
      s.enable_resize = false;
      s.enable_rename = true;
      s.format = 'keep';
      s.max_file_size_kb = 0;
      previewTab = 'rename';
      scheduleRenamePreview(20);
    }
    syncFormValues();
    paint();
    locks();
    scheduleSave();
  }

  async function perform(action) {
    if (action === 'open-output') {
      const folder = lastCompletedOutput || state().task?.results?.[0] || pref.output;
      if (folder) await request('/api/open-output', {path: folder});
      return;
    }
    if (action === 'use-for-mockup') {
      const folder = lastCompletedOutput || state().task?.results?.[0] || pref.output;
      if (folder && typeof useForMockup === 'function') {
        await useForMockup(folder);
      }
      return;
    }
    if (action === 'refresh-rename') {
      await loadRenamePreview();
      return;
    }
    if (action === 'rename-prev') {
      renameOffset = Math.max(0, renameOffset - 50);
      await loadRenamePreview();
      return;
    }
    if (action === 'rename-next') {
      renameOffset += 50;
      await loadRenamePreview();
      return;
    }
    if (action === 'crop-apply-global') {
      const s = pref.settings;
      if (s.crop_mode === 'rect') s.crop_rect = currentRect();
      else if (s.crop_mode === 'circle') s.circle_center = currentCircle();
      notify('已设为整批默认取景框，点击「更新预览」查看效果');
      paint(); scheduleSave();
      return;
    }
    if (action === 'crop-reset') {
      const s = pref.settings;
      const srcKey = currentOverrideKey();
      if (srcKey && s.crop_overrides) delete s.crop_overrides[srcKey];
      if (s.crop_mode === 'rect') s.crop_rect = null;
      else if (s.crop_mode === 'circle') s.circle_center = null;
      notify('已恢复默认裁切取景');
      paint(); scheduleSave();
      return;
    }

    if (locked()) return;
    busy = true;
    locks();
    try {
      if (['input', 'output', 'source'].includes(action)) {
        const paths = await choose(action === 'source' ? 'image' : 'folder');
        if (!paths.length) return;
        if (action === 'input') {
          pref.input = paths[0];
          pref.preview_source = '';
          files = []; total = 0;
          syncFormValues();
          await loadFiles(0);
        } else if (action === 'source') {
          pref.preview_source = paths[0];
          syncFormValues();
        } else {
          pref.output = paths[0];
          syncFormValues();
        }
        await persist();
        return;
      }
      if (action === 'previous' || action === 'next') {
        await loadFiles(Math.max(0, offset + (action === 'next' ? 12 : -12)));
        return;
      }
      await persist();
      if (action === 'preview') {
        previewTab = 'compare';
        syncFormUI();
        const requestedKey = key();
        const response = await request('/api/adjust/preview', {source: source(), settings: structuredClone(pref.settings)});
        flight = {id: response.task_id, key: requestedKey};
        await refresh();
        for (let i = 0; i < 40 && flight?.id === response.task_id && active(state().task); i++) {
          await new Promise(resolve => setTimeout(resolve, 100));
          await refresh();
        }
        return;
      } else if (action === 'export-one') {
        if (!pref.output) throw new Error('请选择输出保存文件夹');
        await request('/api/adjust/export', {source: source(), output: pref.output, settings: structuredClone(pref.settings)});
        notify('正在导出当前图片');
      } else if (action === 'batch') {
        if (!pref.output) throw new Error('请选择输出保存文件夹');
        await request('/api/adjust/batch', {
          input: pref.input,
          output: pref.output,
          settings: structuredClone(pref.settings),
          limit: Number(pref.limit) || 0,
        });
        notify(isLossless(pref.settings) ? '极速无损改名复制已开始' : '图片批量处理已开始');
      }
      await refresh();
    } catch (error) {
      notify(error.message, true);
    } finally {
      busy = false;
      locks();
      paint();
    }
  }

  function sync(next) {
    if (!loaded && next.adjust_preferences) {
      const saved = next.adjust_preferences;
      pref = {
        ...pref,
        ...saved,
        settings: mergeSettings(saved.settings),
      };
      // New untouched workspace defaults to flat output & keep format for great UX.
      if (!saved.input && !saved.output && !saved.preview_source && saved.settings?.output_layout === 'legacy_folder') {
        pref.settings.output_layout = 'flat';
      }
      loaded = true;
    }
    const task = next.task;
    if (task?.kind === 'adjust_preview' && task.status === 'done' && task.adjust_preview && task.task_id === flight?.id && task.task_id !== latestResult) {
      preview = task.adjust_preview;
      previewKey = flight.key;
      latestResult = task.task_id;
      flight = null;
    }
    if (['adjust_batch', 'adjust_export'].includes(task?.kind) && task.status === 'done' && task.results?.[0]) {
      lastCompletedOutput = task.results[0];
    }
    paint();
    locks();
  }

  function mount() {
    paintFiles();
    paint();
    paintRenamePanel();
    locks();
    void loadTemplateSlots();
    if (pref.input && !files.length) void loadFiles(offset);
    if (previewTab === 'rename' && (pref.input || pref.preview_source)) scheduleRenamePreview(30);
  }

  // Pointer drag support for interactive rect / circle crop overlays
  document.addEventListener('pointerdown', event => {
    const overlay = event.target.closest('.adjust-crop-overlay');
    if (!overlay || locked()) return;
    const wrap = overlay.closest('[data-interactive-wrap]');
    if (!wrap) return;
    event.preventDefault();
    const bounds = wrap.getBoundingClientRect();
    const kind = overlay.dataset.cropKind;
    const mode = event.target.dataset.cropHandle === 'resize' ? 'resize' : 'move';
    const startVal = kind === 'rect' ? structuredClone(currentRect()) : structuredClone(currentCircle());
    dragState = {kind, mode, startX: event.clientX, startY: event.clientY, bounds, startVal, overlay};
    overlay.setPointerCapture?.(event.pointerId);
  });

  document.addEventListener('pointermove', event => {
    if (!dragState) return;
    const {kind, mode, startX, startY, bounds, startVal, overlay} = dragState;
    const dx = (event.clientX - startX) / Math.max(1, bounds.width);
    const dy = (event.clientY - startY) / Math.max(1, bounds.height);
    const box = overlay.querySelector('[data-crop-box]');
    if (!box) return;
    const srcKey = currentOverrideKey();
    if (!srcKey) return;
    pref.settings.crop_overrides ??= {};
    if (kind === 'rect') {
      let {x, y, w, h} = startVal;
      if (mode === 'move') {
        x = Math.max(0, Math.min(1 - w, x + dx));
        y = Math.max(0, Math.min(1 - h, y + dy));
      } else {
        w = Math.max(0.05, Math.min(1 - x, w + dx));
        h = Math.max(0.05, Math.min(1 - y, h + dy));
      }
      const nextRect = {x: Number(x.toFixed(4)), y: Number(y.toFixed(4)), w: Number(w.toFixed(4)), h: Number(h.toFixed(4))};
      pref.settings.crop_overrides[srcKey] = nextRect;
      box.style.left = `${(nextRect.x * 100).toFixed(2)}%`;
      box.style.top = `${(nextRect.y * 100).toFixed(2)}%`;
      box.style.width = `${(nextRect.w * 100).toFixed(2)}%`;
      box.style.height = `${(nextRect.h * 100).toFixed(2)}%`;
    } else {
      let {cx, cy, r} = startVal;
      const [sw, sh] = preview?.crop_stage_size || preview?.source_size || [1, 1];
      const minSide = Math.min(sw, sh);
      if (mode === 'move') {
        const halfW = (minSide * r) / (2 * sw);
        const halfH = (minSide * r) / (2 * sh);
        cx = Math.max(halfW, Math.min(1 - halfW, cx + dx));
        cy = Math.max(halfH, Math.min(1 - halfH, cy + dy));
      } else {
        const delta = Math.max(dx, dy) * 2;
        r = Math.max(0.15, Math.min(1.0, r + delta));
        const halfW = (minSide * r) / (2 * sw);
        const halfH = (minSide * r) / (2 * sh);
        cx = Math.max(halfW, Math.min(1 - halfW, cx));
        cy = Math.max(halfH, Math.min(1 - halfH, cy));
      }
      const nextCircle = {cx: Number(cx.toFixed(4)), cy: Number(cy.toFixed(4)), r: Number(r.toFixed(4))};
      pref.settings.crop_overrides[srcKey] = nextCircle;
      const diamW = (minSide * nextCircle.r / sw) * 100;
      const diamH = (minSide * nextCircle.r / sh) * 100;
      box.style.left = `${(nextCircle.cx * 100 - diamW / 2).toFixed(2)}%`;
      box.style.top = `${(nextCircle.cy * 100 - diamH / 2).toFixed(2)}%`;
      box.style.width = `${diamW.toFixed(2)}%`;
      box.style.height = `${diamH.toFixed(2)}%`;
    }
  });

  document.addEventListener('pointerup', () => {
    if (!dragState) return;
    dragState = null;
    paint();
    scheduleSave();
  });

  document.addEventListener('click', event => {
    const button = event.target.closest('.adjust-page button');
    if (!button || button.disabled) return;
    if (button.dataset.adjustPreset) {
      applyPreset(button.dataset.adjustPreset);
    } else if (button.dataset.adjustAction) {
      void perform(button.dataset.adjustAction);
    } else if (button.dataset.adjustTab) {
      previewTab = button.dataset.adjustTab;
      syncFormUI();
      if (previewTab === 'rename') scheduleRenamePreview(10);
    } else if (button.dataset.adjustSource && !locked()) {
      pref.preview_source = button.dataset.adjustSource;
      syncFormValues();
      paintFiles();
      paint();
      locks();
      scheduleSave();
    } else if (button.dataset.adjustBackground) {
      background = button.dataset.adjustBackground;
      root()?.querySelectorAll('[data-adjust-background]').forEach(el => {
        el.setAttribute('aria-pressed', String(el.dataset.adjustBackground === background));
      });
      paint();
    } else if (button.dataset.adjustRotate !== undefined && !locked()) {
      pref.settings.rotate = Number(button.dataset.adjustRotate);
      syncFormUI();
      paint();
      scheduleSave();
    } else if (button.dataset.adjustToggle && !locked()) {
      const k = button.dataset.adjustToggle;
      pref.settings[k] = !pref.settings[k];
      syncFormUI();
      paint();
      scheduleSave();
    } else if (button.dataset.adjustMaxkb !== undefined && !locked()) {
      pref.settings.max_file_size_kb = Number(button.dataset.adjustMaxkb);
      syncFormValues();
      paint();
      scheduleSave();
    }
  });

  document.addEventListener('input', event => {
    const field = event.target;
    if (!field.closest('.adjust-page')) return;
    if (field.id === 'adjust-rename-search') {
      renameQuery = field.value;
      renameOffset = 0;
      scheduleRenamePreview(160);
      return;
    }
    if (locked()) return;

    const name = field.dataset.adjustSetting;
    const model = field.dataset.adjustPref;
    const ren = field.dataset.adjustRename;

    if (field.hasAttribute('data-adjust-rect-position') || field.hasAttribute('data-adjust-circle-position')) {
      if (field.value) pref.settings.crop_position = field.value;
    }
    if (name) {
      const oldUnit = pref.settings.unit;
      if (field.type === 'checkbox') {
        pref.settings[name] = field.checked;
      } else if (field.type === 'number' || name === 'white_threshold') {
        pref.settings[name] = Number(field.value);
      } else {
        pref.settings[name] = field.value;
      }
      if (name === 'unit' && oldUnit !== field.value) {
        const perPixel = {px: 1, cm: 2.54 / pref.settings.ppi, mm: 25.4 / pref.settings.ppi};
        for (const dim of ['width', 'height', 'longest']) {
          if (pref.settings[dim]) {
            pref.settings[dim] = Number((pref.settings[dim] / perPixel[oldUnit] * perPixel[field.value]).toFixed(field.value === 'px' ? 0 : 2));
          }
        }
        syncFormValues();
      }
      if (name === 'size_mode' && !['original', 'artwork_scale'].includes(field.value)) {
        const fallbackW = preview?.padded_size?.[0] || 2000;
        const fallbackH = preview?.padded_size?.[1] || 2000;
        const factor = pref.settings.unit === 'px' ? 1 : (pref.settings.unit === 'cm' ? 2.54 : 25.4) / pref.settings.ppi;
        const dec = pref.settings.unit === 'px' ? 0 : 2;
        if (field.value === 'longest' && !pref.settings.longest) {
          pref.settings.longest = Number((Math.max(fallbackW, fallbackH) * factor).toFixed(dec));
        }
        if (['width', 'box'].includes(field.value) && !pref.settings.width) {
          pref.settings.width = Number((fallbackW * factor).toFixed(dec));
        }
        if (['height', 'box'].includes(field.value) && !pref.settings.height) {
          pref.settings.height = Number((fallbackH * factor).toFixed(dec));
        }
        syncFormValues();
      }
      if (name === 'crop_mode' && field.value === 'circle' && !['auto', 'top', 'center', 'bottom'].includes(pref.settings.crop_position)) {
        pref.settings.crop_position = 'auto';
      }
    }
    if (model) {
      pref[model] = field.type === 'number' ? Number(field.value) : field.value;
    }
    if (ren) {
      pref.settings.rename[ren] = field.value;
    }

    syncFormUI();
    paint();
    locks();
    if (previewTab === 'rename' || ren || ['output_layout', 'format', 'crop_mode', 'enable_rename', 'enable_crop', 'enable_resize'].includes(name)) {
      scheduleRenamePreview(200);
    }
  });

  document.addEventListener('change', event => {
    const field = event.target;
    if (!field.closest('.adjust-page') || locked()) return;
    if (field.dataset.adjustSlotPicker !== undefined) {
      const idx = Number(field.value);
      const slot = Number.isInteger(idx) && idx >= 0 ? templateSlots[idx] : null;
      if (slot) {
        pref.settings.enable_resize = true;
        pref.settings.size_mode = 'box';
        pref.settings.unit = 'px';
        pref.settings.width = slot.width;
        pref.settings.height = slot.height;
        if (pref.settings.fit === 'stretch') pref.settings.fit = 'contain';
        syncFormValues();
        paint();
        locks();
        scheduleSave();
        notify(`已带入模板槽位尺寸：${slot.width} × ${slot.height} px`);
      }
      return;
    }
    if (field.dataset.adjustPref === 'input' || ['input_recursive', 'exclude_junk_dirs', 'prefer_png_over_jpg'].includes(field.dataset.adjustSetting)) {
      if (field.dataset.adjustPref === 'input') pref.preview_source = '';
      void loadFiles(0);
    }
    if (previewTab === 'rename') scheduleRenamePreview(60);
    scheduleSave();
  });

  return {
    render,
    mount,
    sync,
    locks,
    openOutput: async () => {
      const folder = lastCompletedOutput || state().task?.results?.[0] || pref.output;
      if (folder) await request('/api/open-output', {path: folder});
    },
    useLatestOutputForMockup: async () => {
      const folder = lastCompletedOutput || state().task?.results?.[0] || pref.output;
      if (folder && typeof useForMockup === 'function') await useForMockup(folder);
    },
  };
}

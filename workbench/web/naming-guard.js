export const DEFAULT_JUNK_DIR_KEYWORDS = [
  '参考', '预览', '备份', '成品', '输出',
  'old', 'bak', 'backup', 'preview', 'ref',
];

const INVALID_FILENAME_RE = /[\\/:*?"<>|\x00-\x1f]/;
const RESERVED_NAME_RE = /^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)/i;

export function formatFileSize(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1048576) return `${(n / 1048576).toFixed(2)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${n} B`;
}

export function folderRuleWarning(settings, activeCount) {
  if (!settings || activeCount < 2) return '';
  const folder = settings.naming?.folder;
  if (typeof folder !== 'string' || !folder.trim()) return '';
  if (!folder.includes('{name}') && !/\{index(?::[^}]*)?\}/.test(folder)) {
    return '规则未包含原图名或序号，开启自动补后缀将变为 名称 / 名称_2，或可加入 {name} / {index:03}';
  }
  return '';
}

function normPathKey(path) {
  return String(path || '').replaceAll('/', '\\').toLowerCase();
}

function validateOverrideSegment(value) {
  const trimmed = String(value || '').trim();
  if (!trimmed) return '';
  if (trimmed === '.' || trimmed === '..') return '名称不能为 . 或 ..';
  if (trimmed.length > 100) return '名称不能超过 100 个字符';
  if (INVALID_FILENAME_RE.test(trimmed)) return '不能包含 \\ / : * ? " < > | 等非法字符';
  if (trimmed.endsWith('.')) return '名称末尾不能为英文句点';
  if (RESERVED_NAME_RE.test(trimmed)) return '不能使用 Windows 保留设备名';
  return '';
}

function makeDedupedName(baseSegment, usedFolded, prefix = '') {
  let n = 2;
  while (n < 100000) {
    const suffix = `_${n}`;
    const maxPrefix = Math.max(1, 100 - suffix.length);
    const trimmed = baseSegment.slice(0, maxPrefix).replace(/[ .]+$/, '') || baseSegment.slice(0, maxPrefix);
    const candidate = `${trimmed}${suffix}`;
    const fullFolded = (prefix ? `${prefix}/${candidate}` : candidate).toLowerCase();
    if (!usedFolded.has(fullFolded)) return candidate;
    n += 1;
  }
  return `${baseSegment.slice(0, 90)}_dup`;
}

export function createNamingGuard({
  request,
  notify,
  escapeHTML: esc,
  getInput,
  getSettings,
  getBatchBody,
  applyResolution,
  switchToGroupedLayout,
  openPreviewImage,
  onReportChange,
}) {
  let report = null;
  let preflightTimer = null;
  let preflightSeq = 0;
  let lastKey = '';
  let loading = false;

  const attr = esc;

  function buildPreflightPayload() {
    const folder = getInput().trim();
    if (!folder) return null;
    const body = getBatchBody();
    return {
      input: folder,
      ids: body.ids || [],
      scene_selection: body.scene_selection || {},
      settings: body.settings,
      limit: body.limit || 0,
      ...(body.cloud ? {cloud: body.cloud} : {}),
      ...(body.nas ? {nas: body.nas} : {}),
    };
  }

  function reset() {
    clearTimeout(preflightTimer);
    preflightSeq += 1;
    report = null;
    lastKey = '';
    loading = false;
    onReportChange?.(report);
  }

  async function runPreflightNow(force = false) {
    clearTimeout(preflightTimer);
    const payload = buildPreflightPayload();
    if (!payload) {
      reset();
      return null;
    }
    const key = JSON.stringify(payload);
    if (!force && key === lastKey && report) return report;
    const seq = ++preflightSeq;
    lastKey = key;
    loading = true;
    onReportChange?.(report);
    try {
      const next = await request('/api/naming/preflight', payload);
      if (seq !== preflightSeq) return report;
      report = next;
      return report;
    } catch (error) {
      if (seq !== preflightSeq) return report;
      report = {
        ok: false,
        error: error.message,
        conflicts: [],
        auto_renamed: [],
        auto_renamed_groups: [],
        filtered_duplicates: [],
        excluded_dirs_summary: {dir_count: 0, image_count: 0, dirs: []},
        suggest_grouped_layout: false,
        rule_warning: '',
        occupied_names: [],
      };
      return report;
    } finally {
      if (seq === preflightSeq) {
        loading = false;
        onReportChange?.(report);
      }
    }
  }

  function schedulePreflight(delay = 240) {
    clearTimeout(preflightTimer);
    const payload = buildPreflightPayload();
    if (!payload) {
      reset();
      return;
    }
    preflightTimer = setTimeout(() => { void runPreflightNow(); }, delay);
  }

  function renderBanner(placement = 'step2') {
    if (!getInput().trim() || !report) return '';
    const conflicts = report.conflicts || [];
    const autoGroups = report.auto_renamed_groups || [];
    const autoCount = (report.auto_renamed || []).length;
    const overrides = getSettings()?.name_overrides || {};
    const overrideCount = Object.keys(overrides).length;
    const suggestGrouped = Boolean(report.suggest_grouped_layout);

    if (conflicts.length > 0) {
      const groupBtn = suggestGrouped
        ? '<button type="button" data-naming-guard="switch-grouped" data-edit>切换按子文件夹分款</button>'
        : '';
      return `<div class="naming-guard-banner is-danger" role="alert" data-placement="${attr(placement)}">
        <div class="naming-guard-banner-copy">
          <strong>发现 ${conflicts.length} 组重名冲突</strong>
          <span>请点此处理（跳过重复图、自动补后缀或临时改名）后再开始套图，绝不修改硬盘原文件。</span>
        </div>
        <div class="naming-guard-banner-actions">
          ${groupBtn}
          <button type="button" class="primary" data-naming-guard="open-modal" data-edit>处理重名冲突</button>
        </div>
      </div>`;
    }

    if (autoGroups.length > 0) {
      const groupBtn = suggestGrouped
        ? '<button type="button" data-naming-guard="switch-grouped" data-edit>切换按子文件夹分款</button>'
        : '';
      return `<div class="naming-guard-banner is-warning" role="status" data-placement="${attr(placement)}">
        <div class="naming-guard-banner-copy">
          <strong>发现 ${autoGroups.length} 组重名，已自动补 _2 放行（涉及 ${autoCount} 张）</strong>
          <span>未撞名的正常图保持原名不变。可点此查看缩略图、跳过重复图或手动改名。</span>
        </div>
        <div class="naming-guard-banner-actions">
          ${groupBtn}
          <button type="button" data-naming-guard="open-modal" data-edit>查看与调整</button>
        </div>
      </div>`;
    }

    if (overrideCount > 0) {
      return `<div class="naming-guard-banner is-resolved" role="status" data-placement="${attr(placement)}">
        <div class="naming-guard-banner-copy">
          <strong>已应用 ${overrideCount} 项本次临时改名（无重名冲突）</strong>
          <span>仅影响本次输出命名，硬盘原文件保持不变。</span>
        </div>
        <div class="naming-guard-banner-actions">
          <button type="button" data-naming-guard="clear-overrides" data-edit>清除临时改名</button>
        </div>
      </div>`;
    }

    return '';
  }

  async function openModal({mode = 'inspect', onContinue = null} = {}) {
    if (document.getElementById('naming-conflict-dialog')) return;
    const latest = await runPreflightNow(true);
    if (!latest) {
      notify('请先选择印花文件夹。', true);
      return;
    }

    const baseGroups = (latest.conflicts?.length ? latest.conflicts : latest.auto_renamed_groups) || [];
    if (!baseGroups.length) {
      if (mode !== 'inspect' && onContinue) {
        await onContinue();
      } else {
        notify('当前没有检测到重名冲突。');
      }
      return;
    }

    const curSettings = getSettings();
    const autoDedupeOn = Boolean(latest.auto_dedupe);
    const isGroupedInput = latest.input_layout === 'folders';

    // Snapshot initial groups & compute names owned by normal (non-displayed) images.
    const groups = structuredClone(baseGroups);
    const displayedItems = groups.flatMap(g => g.items || []);
    const displayedKeys = new Set(displayedItems.map(item => normPathKey(item.path)));
    const displayedInitialFolded = new Set(displayedItems.map(item => String(item.current_output_name || '').toLowerCase()));
    const occupiedOutside = new Set(
      (latest.occupied_names || []).filter(name => !displayedInitialFolded.has(String(name).toLowerCase()))
    );

    const skippedMap = new Map();
    for (const p of curSettings.skipped_artworks || []) {
      skippedMap.set(normPathKey(p), p);
    }
    const overrideMap = new Map();
    for (const [p, val] of Object.entries(curSettings.name_overrides || {})) {
      overrideMap.set(normPathKey(p), {path: p, value: String(val)});
    }
    // Seed any pre-existing override values present on items.
    for (const item of displayedItems) {
      const k = normPathKey(item.path);
      if (item.override_name && !overrideMap.has(k)) {
        overrideMap.set(k, {path: item.path, value: item.override_name});
      }
    }

    function itemPrefix(item) {
      if (!isGroupedInput || !item.base_output_name.includes('/')) return '';
      return item.base_output_name.slice(0, item.base_output_name.lastIndexOf('/'));
    }

    function itemBaseSegment(item) {
      if (isGroupedInput && item.base_output_name.includes('/')) {
        return item.base_output_name.slice(item.base_output_name.lastIndexOf('/') + 1);
      }
      return item.base_output_name;
    }

    function computeState() {
      const perItem = new Map();
      const activeUsage = new Map(); // foldedFull -> [itemKey, ...]
      let invalidCount = 0;

      // Pass 1: determine each active item's candidate name (respecting manual override or auto_dedupe preview).
      const reservedLocal = new Set(occupiedOutside);
      const itemBaseCandidates = [];
      for (const grp of groups) {
        for (const item of grp.items) {
          const k = normPathKey(item.path);
          const excluded = skippedMap.has(k);
          const overrideEntry = overrideMap.get(k);
          const rawOverride = overrideEntry ? overrideEntry.value : '';
          const trimmedOverride = rawOverride.trim();
          const prefix = itemPrefix(item);
          const baseSeg = itemBaseSegment(item);
          const segment = trimmedOverride || baseSeg;
          const full = prefix ? `${prefix}/${segment}` : segment;
          if (!excluded) reservedLocal.add(full.toLowerCase());
          itemBaseCandidates.push({item, k, excluded, rawOverride, trimmedOverride, prefix, baseSeg, segment, full});
        }
      }

      const assignedLocal = new Set(occupiedOutside);
      for (const entry of itemBaseCandidates) {
        const {item, k, excluded, rawOverride, trimmedOverride, prefix, baseSeg} = entry;
        let segment = entry.segment;
        let full = entry.full;
        let error = '';
        let autoSuffixApplied = false;

        if (!excluded) {
          if (trimmedOverride) {
            error = validateOverrideSegment(trimmedOverride);
          }
          const folded = full.toLowerCase();
          if (!error && !trimmedOverride && autoDedupeOn && assignedLocal.has(folded)) {
            const used = new Set([...reservedLocal, ...assignedLocal]);
            segment = makeDedupedName(baseSeg, used, prefix);
            full = prefix ? `${prefix}/${segment}` : segment;
            autoSuffixApplied = true;
          }
          if (!error) {
            const finalFolded = full.toLowerCase();
            if (occupiedOutside.has(finalFolded)) {
              error = `与批次中其他正常图片「${full}」重名，请更换名称`;
            } else {
              const list = activeUsage.get(finalFolded) || [];
              list.push(k);
              activeUsage.set(finalFolded, list);
            }
            assignedLocal.add(finalFolded);
          } else {
            invalidCount += 1;
          }
        }
        perItem.set(k, {
          excluded,
          rawOverride,
          trimmedOverride,
          segment,
          full,
          error,
          autoSuffixApplied,
        });
      }

      // Pass 2: mark any remaining duplicate collisions among active items.
      let collisionItems = 0;
      for (const [k, info] of perItem.entries()) {
        if (info.excluded || info.error) continue;
        const hits = activeUsage.get(info.full.toLowerCase()) || [];
        if (hits.length > 1) {
          info.error = `仍有 ${hits.length} 张图共用输出名「${info.full}」`;
          collisionItems += 1;
        }
      }

      let unresolvedGroups = 0;
      const groupStates = groups.map(grp => {
        const activeCount = grp.items.filter(item => !perItem.get(normPathKey(item.path)).excluded).length;
        const hasError = grp.items.some(item => Boolean(perItem.get(normPathKey(item.path)).error));
        if (hasError) unresolvedGroups += 1;
        return {activeCount, hasError};
      });

      return {perItem, groupStates, unresolvedGroups, invalidCount, collisionItems};
    }

    const dialog = document.createElement('dialog');
    dialog.id = 'naming-conflict-dialog';
    dialog.className = 'naming-conflict-dialog';
    dialog.setAttribute('aria-labelledby', 'naming-conflict-title');
    dialog.innerHTML = `
      <header class="conflict-dialog-header">
        <div>
          <h2 id="naming-conflict-title">${latest.conflicts?.length ? '处理重名冲突' : '重名自动补后缀明细'}</h2>
          <p class="conflict-dialog-subtitle">以下操作仅影响本次导出命名，绝不修改或删除硬盘原文件。</p>
        </div>
        <button type="button" class="icon" data-conflict-close aria-label="关闭">✕</button>
      </header>
      <div class="conflict-dialog-toolbar">
        <div class="conflict-toolbar-status" data-conflict-status aria-live="polite"></div>
        <div class="conflict-toolbar-actions">
          ${latest.suggest_grouped_layout ? '<button type="button" data-conflict-switch-grouped>切换按子文件夹分款</button>' : ''}
          <button type="button" data-conflict-all-suffix>一键给全部重名补后缀</button>
        </div>
      </div>
      <div class="conflict-dialog-body" data-conflict-body></div>
      <footer class="conflict-dialog-footer">
        <small>勾选＝参与本次套图；取消勾选＝本次跳过；行内可直接修改本次输出名。</small>
        <div class="conflict-footer-buttons">
          <button type="button" data-conflict-close>取消</button>
          <button type="button" class="primary" data-conflict-apply>${
            mode === 'batch' ? '应用并继续开始套图' : mode === 'enqueue' ? '应用并加入队列' : '确认调整'
          }</button>
        </div>
      </footer>
    `;

    const statusHost = dialog.querySelector('[data-conflict-status]');
    const bodyHost = dialog.querySelector('[data-conflict-body]');
    const applyBtn = dialog.querySelector('[data-conflict-apply]');

    function renderModal(preserveFocusPath = null) {
      const evalState = computeState();
      const {perItem, groupStates, unresolvedGroups, invalidCount} = evalState;
      const scrollTop = bodyHost.scrollTop;

      if (unresolvedGroups > 0 || invalidCount > 0) {
        statusHost.innerHTML = `<span class="conflict-pill is-danger">仍有 ${unresolvedGroups} 组冲突待处理</span>`;
      } else {
        statusHost.innerHTML = `<span class="conflict-pill is-ok">✓ 所有重名已解决，可以安全导出</span>`;
      }
      applyBtn.disabled = unresolvedGroups > 0 || invalidCount > 0;

      bodyHost.innerHTML = groups.map((grp, gIdx) => {
        const gs = groupStates[gIdx];
        const statusBadge = gs.hasError
          ? '<span class="conflict-group-badge is-danger">未解决</span>'
          : gs.activeCount <= 1
            ? '<span class="conflict-group-badge is-ok">已去重</span>'
            : '<span class="conflict-group-badge is-ok">已区分</span>';
        return `<section class="conflict-group ${gs.hasError ? 'has-error' : 'is-resolved'}" data-conflict-group="${gIdx}">
          <header class="conflict-group-head">
            <div class="conflict-group-title">
              <strong>目标名：${esc(grp.target_name)}</strong>
              <span class="conflict-reason-tag">${esc(grp.reason_label || '输出重名')}</span>
              ${statusBadge}
            </div>
            <button type="button" class="conflict-mini-btn" data-conflict-group-suffix="${gIdx}">本组补后缀</button>
          </header>
          <div class="conflict-item-list">
            ${grp.items.map(item => {
              const k = normPathKey(item.path);
              const info = perItem.get(k);
              const inputValue = info.rawOverride !== '' ? info.rawOverride : info.segment;
              return `<div class="conflict-item ${info.excluded ? 'is-excluded' : ''} ${info.error ? 'has-error' : ''}" data-conflict-item-key="${attr(k)}">
                <label class="conflict-check" title="${info.excluded ? '本次已跳过，勾选恢复参与' : '取消勾选即可本次跳过该图'}">
                  <input type="checkbox" data-conflict-toggle="${attr(item.path)}" ${info.excluded ? '' : 'checked'}>
                </label>
                <button type="button" class="conflict-thumb" ${item.thumb_url ? `data-conflict-thumb="${attr(item.thumb_url)}" data-conflict-thumb-title="${attr(item.rel_path)}"` : 'disabled'} aria-label="放大查看 ${attr(item.name)}">
                  ${item.thumb_url ? `<img src="${attr(item.thumb_url)}" alt="${attr(item.name)}" loading="lazy">` : '<span>无图</span>'}
                </button>
                <div class="conflict-meta">
                  <div class="conflict-meta-top">
                    <strong title="${attr(item.name)}">${esc(item.name)}</strong>
                    <span class="conflict-ext">${esc((item.ext || '').replace('.', '').toUpperCase() || 'IMG')}</span>
                    <span class="conflict-size">${esc(formatFileSize(item.size))}</span>
                  </div>
                  <div class="conflict-rel-path" title="${attr(item.rel_path)}">${esc(item.rel_path)}</div>
                  <div class="conflict-item-actions">
                    <button type="button" class="text conflict-folder-btn" data-conflict-open-folder="${attr(item.path)}">打开所在文件夹 ↗</button>
                  </div>
                </div>
                <div class="conflict-rename-box">
                  <label>
                    <span>本次输出名</span>
                    <input type="text" maxlength="100" data-conflict-rename="${attr(item.path)}" value="${attr(inputValue)}" ${info.excluded ? 'disabled' : ''} placeholder="${attr(itemBaseSegment(item))}">
                  </label>
                  <div class="conflict-rename-feedback" data-feedback-for="${attr(k)}">${
                    info.excluded
                      ? '<small class="is-muted">本次任务将跳过此图（原文件不变）</small>'
                      : info.error
                        ? `<small class="is-error">${esc(info.error)}</small>`
                        : info.autoSuffixApplied
                          ? `<small class="is-auto">已自动补后缀 → ${esc(info.full)}</small>`
                          : `<small class="is-ok">输出 → ${esc(info.full)}</small>`
                  }</div>
                </div>
              </div>`;
            }).join('')}
          </div>
        </section>`;
      }).join('');

      bodyHost.scrollTop = scrollTop;
      if (preserveFocusPath) {
        const target = [...bodyHost.querySelectorAll('[data-conflict-rename]')].find(el => el.dataset.conflictRename === preserveFocusPath);
        if (target) {
          target.focus({preventScroll: true});
          target.setSelectionRange(target.value.length, target.value.length);
        }
      }
    }

    function updateInlineFeedback() {
      const evalState = computeState();
      const {perItem, groupStates, unresolvedGroups, invalidCount} = evalState;
      if (unresolvedGroups > 0 || invalidCount > 0) {
        statusHost.innerHTML = `<span class="conflict-pill is-danger">仍有 ${unresolvedGroups} 组冲突待处理</span>`;
      } else {
        statusHost.innerHTML = `<span class="conflict-pill is-ok">✓ 所有重名已解决，可以安全导出</span>`;
      }
      applyBtn.disabled = unresolvedGroups > 0 || invalidCount > 0;
      groups.forEach((grp, gIdx) => {
        const section = bodyHost.querySelector(`[data-conflict-group="${gIdx}"]`);
        const gs = groupStates[gIdx];
        if (section) {
          section.classList.toggle('has-error', gs.hasError);
          section.classList.toggle('is-resolved', !gs.hasError);
          const badge = section.querySelector('.conflict-group-badge');
          if (badge) {
            badge.className = `conflict-group-badge ${gs.hasError ? 'is-danger' : 'is-ok'}`;
            badge.textContent = gs.hasError ? '未解决' : gs.activeCount <= 1 ? '已去重' : '已区分';
          }
        }
        for (const item of grp.items) {
          const k = normPathKey(item.path);
          const info = perItem.get(k);
          const row = bodyHost.querySelector(`[data-conflict-item-key="${CSS.escape(k)}"]`);
          if (row) row.classList.toggle('has-error', Boolean(info.error));
          const fb = bodyHost.querySelector(`[data-feedback-for="${CSS.escape(k)}"]`);
          if (fb) {
            fb.innerHTML = info.excluded
              ? '<small class="is-muted">本次任务将跳过此图（原文件不变）</small>'
              : info.error
                ? `<small class="is-error">${esc(info.error)}</small>`
                : info.autoSuffixApplied
                  ? `<small class="is-auto">已自动补后缀 → ${esc(info.full)}</small>`
                  : `<small class="is-ok">输出 → ${esc(info.full)}</small>`;
          }
        }
      });
    }

    function autoSuffixGroups(targetIndices) {
      const evalState = computeState();
      const used = new Set(occupiedOutside);
      for (const info of evalState.perItem.values()) {
        if (!info.excluded && info.full) used.add(info.full.toLowerCase());
      }
      for (const gIdx of targetIndices) {
        const grp = groups[gIdx];
        if (!grp) continue;
        const activeItems = grp.items.filter(item => !skippedMap.has(normPathKey(item.path)));
        const seenInGroup = new Set();
        for (let i = 0; i < activeItems.length; i += 1) {
          const item = activeItems[i];
          const k = normPathKey(item.path);
          const prefix = itemPrefix(item);
          const baseSeg = itemBaseSegment(item);
          const curSeg = (overrideMap.get(k)?.value || '').trim() || baseSeg;
          const curFullFolded = (prefix ? `${prefix}/${curSeg}` : curSeg).toLowerCase();
          if (i === 0 && !occupiedOutside.has(curFullFolded)) {
            seenInGroup.add(curFullFolded);
            used.add(curFullFolded);
            continue;
          }
          if (!seenInGroup.has(curFullFolded) && !occupiedOutside.has(curFullFolded)) {
            seenInGroup.add(curFullFolded);
            used.add(curFullFolded);
            continue;
          }
          const nextSeg = makeDedupedName(baseSeg, used, prefix);
          const nextFullFolded = (prefix ? `${prefix}/${nextSeg}` : nextSeg).toLowerCase();
          overrideMap.set(k, {path: item.path, value: nextSeg});
          seenInGroup.add(nextFullFolded);
          used.add(nextFullFolded);
        }
      }
      renderModal();
    }

    dialog.addEventListener('close', () => dialog.remove(), {once: true});
    dialog.addEventListener('input', (event) => {
      const inputEl = event.target.closest('[data-conflict-rename]');
      if (!inputEl) return;
      const path = inputEl.dataset.conflictRename;
      const k = normPathKey(path);
      const val = inputEl.value;
      const item = displayedItems.find(it => normPathKey(it.path) === k);
      const baseSeg = item ? itemBaseSegment(item) : '';
      if (val.trim() === '' || val.trim() === baseSeg) {
        overrideMap.delete(k);
      } else {
        overrideMap.set(k, {path, value: val});
      }
      updateInlineFeedback();
    });

    dialog.addEventListener('change', (event) => {
      const toggle = event.target.closest('[data-conflict-toggle]');
      if (!toggle) return;
      const path = toggle.dataset.conflictToggle;
      const k = normPathKey(path);
      if (toggle.checked) skippedMap.delete(k);
      else skippedMap.set(k, path);
      renderModal();
    });

    dialog.addEventListener('click', async (event) => {
      if (event.target === dialog || event.target.closest('[data-conflict-close]')) {
        dialog.close();
        return;
      }
      const thumbBtn = event.target.closest('[data-conflict-thumb]');
      if (thumbBtn) {
        openPreviewImage?.(thumbBtn.dataset.conflictThumb, thumbBtn.dataset.conflictThumbTitle || '图片预览');
        return;
      }
      const openBtn = event.target.closest('[data-conflict-open-folder]');
      if (openBtn) {
        try {
          await request('/api/open-artwork-folder', {input: getInput().trim(), path: openBtn.dataset.conflictOpenFolder});
        } catch (error) {
          notify(error.message, true);
        }
        return;
      }
      const groupSuffixBtn = event.target.closest('[data-conflict-group-suffix]');
      if (groupSuffixBtn) {
        autoSuffixGroups([Number(groupSuffixBtn.dataset.conflictGroupSuffix)]);
        return;
      }
      if (event.target.closest('[data-conflict-all-suffix]')) {
        autoSuffixGroups(groups.map((_, idx) => idx));
        return;
      }
      if (event.target.closest('[data-conflict-switch-grouped]')) {
        dialog.close();
        await switchToGroupedLayout?.();
        return;
      }
      if (event.target.closest('[data-conflict-apply]')) {
        const evalState = computeState();
        if (evalState.unresolvedGroups > 0 || evalState.invalidCount > 0) return;
        applyBtn.disabled = true;
        try {
          const nextSkipped = [...skippedMap.values()];
          const nextOverrides = {};
          for (const [k, entry] of overrideMap.entries()) {
            const trimmed = String(entry.value || '').trim();
            if (trimmed && !skippedMap.has(k)) {
              nextOverrides[entry.path] = trimmed;
            }
          }
          await applyResolution({skipped_artworks: nextSkipped, name_overrides: nextOverrides});
          const verified = await runPreflightNow(true);
          if (verified?.conflicts?.length) {
            notify(`仍有 ${verified.conflicts.length} 组重名冲突，请继续处理。`, true);
            applyBtn.disabled = false;
            return;
          }
          dialog.close();
          if (onContinue) {
            await onContinue();
          } else {
            notify('已应用本次临时命名与跳过设置（原文件未修改）');
          }
        } catch (error) {
          notify(error.message, true);
          applyBtn.disabled = false;
        }
      }
    });

    document.body.append(dialog);
    renderModal();
    dialog.showModal();
  }

  return {
    getReport: () => report,
    isLoading: () => loading,
    reset,
    schedulePreflight,
    runPreflightNow,
    renderBanner,
    openModal,
  };
}

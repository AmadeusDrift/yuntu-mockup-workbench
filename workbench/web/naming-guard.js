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

function normalizeSku(fullFolder, skuMode) {
  if (skuMode === 'dash') return fullFolder.replaceAll('/', '-');
  if (skuMode === 'top') return fullFolder.split('/')[0];
  return '';
}

function ancestorsOf(folded) {
  if (!folded || !folded.includes('/')) return [];
  const parts = folded.split('/');
  const out = [];
  for (let i = 1; i < parts.length; i += 1) {
    out.push(parts.slice(0, i).join('/'));
  }
  return out;
}

function makeDedupedName(baseSegment, usedFolded, usedParents, usedSkus, prefix = '', skuMode = null) {
  let n = 2;
  while (n < 100000) {
    const suffix = `_${n}`;
    const maxPrefix = Math.max(1, 100 - suffix.length);
    const trimmed = baseSegment.slice(0, maxPrefix).replace(/[ .]+$/, '') || baseSegment.slice(0, maxPrefix);
    const candidate = `${trimmed}${suffix}`;
    const full = prefix ? `${prefix}/${candidate}` : candidate;
    const fullFolded = full.toLowerCase();
    const skuFolded = normalizeSku(full, skuMode).toLowerCase();
    const hitsAncestor = ancestorsOf(fullFolded).some(a => usedFolded.has(a));
    if (!usedFolded.has(fullFolded) && !usedParents.has(fullFolded) && !hitsAncestor
        && (!skuFolded || !usedSkus.has(skuFolded))) {
      return candidate;
    }
    n += 1;
  }
  return `${baseSegment.slice(0, 90)}_dup`;
}

function makeDedupedOuterPrefix(basePrefix, leafSegment, usedFolded, usedParents, usedSkus, skuMode = null) {
  const parts = basePrefix.split('/');
  const head = parts[0];
  const rest = parts.slice(1).join('/');
  let n = 2;
  while (n < 100000) {
    const suffix = `_${n}`;
    const maxPrefix = Math.max(1, 100 - suffix.length);
    const trimmed = head.slice(0, maxPrefix).replace(/[ .]+$/, '') || head.slice(0, maxPrefix);
    const nextHead = `${trimmed}${suffix}`;
    const nextPrefix = rest ? `${nextHead}/${rest}` : nextHead;
    const full = `${nextPrefix}/${leafSegment}`;
    const fullFolded = full.toLowerCase();
    const skuFolded = normalizeSku(full, skuMode).toLowerCase();
    const hitsAncestor = ancestorsOf(fullFolded).some(a => usedFolded.has(a));
    if (!usedFolded.has(fullFolded) && !usedParents.has(fullFolded) && !hitsAncestor
        && (!skuFolded || !usedSkus.has(skuFolded))) {
      return nextPrefix;
    }
    n += 1;
  }
  return `${head.slice(0, 90)}_dup${rest ? '/' + rest : ''}`;
}

export function createNamingGuard({
  request,
  notify,
  escapeHTML: esc,
  getInput,
  getSettings,
  getTempResolution,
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

  function buildPreflightPayload(overrideTransient = null) {
    const folder = getInput().trim();
    if (!folder) return null;
    const body = getBatchBody();
    const payload = {
      input: folder,
      ids: body.ids || [],
      scene_selection: body.scene_selection || {},
      settings: body.settings,
      limit: body.limit || 0,
      ...(body.cloud ? {cloud: body.cloud} : {}),
      ...(body.nas ? {nas: body.nas} : {}),
    };
    if (overrideTransient) {
      if (overrideTransient.excluded_paths?.length) payload.excluded_paths = overrideTransient.excluded_paths;
      if (overrideTransient.name_overrides && Object.keys(overrideTransient.name_overrides).length) {
        payload.name_overrides = overrideTransient.name_overrides;
      }
    } else {
      if (body.excluded_paths?.length) payload.excluded_paths = body.excluded_paths;
      if (body.name_overrides && Object.keys(body.name_overrides).length) {
        payload.name_overrides = body.name_overrides;
      }
    }
    return payload;
  }

  function reset() {
    clearTimeout(preflightTimer);
    preflightSeq += 1;
    report = null;
    lastKey = '';
    loading = false;
    onReportChange?.(report);
  }

  async function verifyCandidate(candidateTransient) {
    const payload = buildPreflightPayload(candidateTransient);
    if (!payload) return null;
    return request('/api/naming/preflight', payload);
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
      if (seq !== preflightSeq) return {stale: true};
      report = next;
      return report;
    } catch (error) {
      if (seq !== preflightSeq) return {stale: true};
      report = {
        ok: false,
        error: error.message,
        conflicts: [],
        auto_renamed: [],
        auto_renamed_groups: [],
        flat_auto_renamed: [],
        filtered_duplicates: [],
        filtered_duplicates_total: 0,
        excluded_dirs_summary: {dir_count: 0, image_count: 0, dirs: []},
        suggest_grouped_layout: false,
        rule_warning: '',
        occupied_names: [],
        occupied_skus: [],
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
    const autoCount = (report.auto_renamed || []).length || (report.flat_auto_renamed || []).length;
    const temp = getTempResolution?.() || {excluded_paths: [], name_overrides: {}};
    const overrideCount = Object.keys(temp.name_overrides || {}).length;
    const tempExcludedCount = (temp.excluded_paths || []).length;
    const tempCount = overrideCount + tempExcludedCount;
    const suggestGrouped = Boolean(report.suggest_grouped_layout);

    if (conflicts.length > 0) {
      const hasOnlyRuleConflicts = conflicts.every(g => g.rule_level);
      const groupBtn = suggestGrouped
        ? '<button type="button" data-naming-guard="switch-grouped" data-edit>切换按子文件夹分款</button>'
        : '';
      return `<div class="naming-guard-banner is-danger" role="alert" data-placement="${attr(placement)}">
        <div class="naming-guard-banner-copy">
          <strong>发现 ${conflicts.length} 组重名冲突</strong>
          <span>${hasOnlyRuleConflicts
            ? esc(conflicts[0].resolution_hint || '当前平铺文件命名规则缺少区分场景或模板的变量，请在规则中加入 {scene:02} / {template} 或开启自动补后缀。')
            : '请点此处理（跳过重复图、自动补后缀或临时改名）后再开始套图，绝不修改硬盘原文件。'}</span>
        </div>
        <div class="naming-guard-banner-actions">
          ${groupBtn}
          <button type="button" class="primary" data-naming-guard="open-modal" data-edit>${hasOnlyRuleConflicts ? '查看冲突详情' : '处理重名冲突'}</button>
        </div>
      </div>`;
    }

    if (autoGroups.length > 0 || autoCount > 0) {
      const groupBtn = suggestGrouped
        ? '<button type="button" data-naming-guard="switch-grouped" data-edit>切换按子文件夹分款</button>'
        : '';
      return `<div class="naming-guard-banner is-warning" role="status" data-placement="${attr(placement)}">
        <div class="naming-guard-banner-copy">
          <strong>发现 ${autoGroups.length || 1} 组重名，已自动补 _2 放行（涉及 ${autoCount} 项）</strong>
          <span>未撞名的正常图保持原名不变。可点此查看缩略图、跳过重复图或手动改名。</span>
        </div>
        <div class="naming-guard-banner-actions">
          ${groupBtn}
          <button type="button" data-naming-guard="open-modal" data-edit>查看与调整</button>
        </div>
      </div>`;
    }

    if (tempCount > 0) {
      const parts = [];
      if (overrideCount) parts.push(`${overrideCount} 项临时改名`);
      if (tempExcludedCount) parts.push(`${tempExcludedCount} 项临时跳过`);
      return `<div class="naming-guard-banner is-resolved" role="status" data-placement="${attr(placement)}">
        <div class="naming-guard-banner-copy">
          <strong>已应用本次 ${parts.join('、')}（无重名冲突）</strong>
          <span>仅作用于当前批次内存，不写入偏好设置，硬盘原文件保持不变。</span>
        </div>
        <div class="naming-guard-banner-actions">
          <button type="button" data-naming-guard="clear-overrides" data-edit>清除本次临时调整</button>
        </div>
      </div>`;
    }

    return '';
  }

  async function openModal({mode = 'inspect', onContinue = null} = {}) {
    if (document.getElementById('naming-conflict-dialog')) return;
    const inputSnapshot = getInput().trim();
    const latest = await runPreflightNow(true);
    if (!latest || latest.stale) return;
    if (!inputSnapshot || getInput().trim() !== inputSnapshot) return;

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
    const curTemp = getTempResolution?.() || {excluded_paths: [], name_overrides: {}};
    let autoDedupeOn = Boolean(latest.auto_dedupe);
    let isGroupedInput = latest.input_layout === 'folders';
    let isFlatOutput = latest.output_layout === 'flat';
    let skuMode = latest.sku_mode || null;
    let suggestGroupedLayout = Boolean(latest.suggest_grouped_layout);
    let hasConflictsMode = Boolean(latest.conflicts?.length);
    let serverRejectReason = '';

    let groups = [];
    let displayedItems = [];
    let occupiedOutside = new Set();
    let occupiedOutsideParents = new Set();
    let occupiedSkusOutside = new Set();

    const skippedMap = new Map();
    for (const p of curTemp.excluded_paths || []) {
      skippedMap.set(normPathKey(p), p);
    }
    const baseSkippedKeys = new Set((curSettings.skipped_artworks || []).map(normPathKey));

    const overrideMap = new Map();
    for (const [p, val] of Object.entries(curTemp.name_overrides || {})) {
      overrideMap.set(normPathKey(p), {path: p, value: String(val)});
    }

    function syncFromPreflight(sourceReport) {
      const nextGroups = (sourceReport.conflicts?.length ? sourceReport.conflicts : sourceReport.auto_renamed_groups) || [];
      autoDedupeOn = Boolean(sourceReport.auto_dedupe);
      isGroupedInput = sourceReport.input_layout === 'folders';
      isFlatOutput = sourceReport.output_layout === 'flat';
      skuMode = sourceReport.sku_mode || null;
      suggestGroupedLayout = Boolean(sourceReport.suggest_grouped_layout);
      hasConflictsMode = Boolean(sourceReport.conflicts?.length);
      groups = structuredClone(nextGroups);
      displayedItems = groups.flatMap(g => g.items || []);
      const displayedInitialFolded = new Set(displayedItems.map(item => String(item.current_output_name || '').toLowerCase()));
      const displayedInitialSkus = new Set(
        displayedItems
          .map(item => normalizeSku(String(item.current_output_name || ''), skuMode).toLowerCase())
          .filter(Boolean)
      );
      occupiedOutside = new Set(
        (sourceReport.occupied_names || []).filter(name => !displayedInitialFolded.has(String(name).toLowerCase()))
      );
      occupiedOutsideParents = new Set();
      for (const name of occupiedOutside) {
        for (const anc of ancestorsOf(String(name).toLowerCase())) {
          occupiedOutsideParents.add(anc);
        }
      }
      occupiedSkusOutside = new Set(
        (sourceReport.occupied_skus || []).filter(sku => !displayedInitialSkus.has(String(sku).toLowerCase()))
      );
      for (const item of displayedItems) {
        const k = normPathKey(item.path);
        if (item.override_name && !overrideMap.has(k)) {
          overrideMap.set(k, {path: item.path, value: item.override_name});
        }
      }
    }

    syncFromPreflight(latest);

    function itemPrefix(item) {
      if (isFlatOutput && !item.base_output_name.includes('/')) return '';
      if (!isGroupedInput || !item.base_output_name.includes('/')) return '';
      return item.base_output_name.slice(0, item.base_output_name.lastIndexOf('/'));
    }

    function itemBaseSegment(item) {
      if (item.editable_name && isFlatOutput) return item.editable_name;
      if (isGroupedInput && item.base_output_name.includes('/')) {
        return item.base_output_name.slice(item.base_output_name.lastIndexOf('/') + 1);
      }
      return item.editable_name || item.base_output_name;
    }

    function computeState() {
      const perItem = new Map();
      const activeUsage = new Map();
      const activeParents = new Map();
      const activeSkuUsage = new Map();
      let invalidCount = 0;

      // Determine rule-level group status first so multi-artwork flat rules (missing_artwork_var)
      // resolve only if <= 1 artwork remains active, while missing_scene_var/missing_template_var
      // remain unresolved whenever any artwork is active.
      const ruleErrorByKey = new Map();
      const groupRuleMeta = groups.map(grp => {
        const activeCount = grp.items.filter(item => {
          const k = normPathKey(item.path);
          return !skippedMap.has(k) && !baseSkippedKeys.has(k);
        }).length;
        const ruleNeedsMultiple = grp.reason_code === 'missing_artwork_var';
        const isUnresolvedRule = Boolean(
          grp.rule_level && !autoDedupeOn && (ruleNeedsMultiple ? activeCount > 1 : activeCount > 0)
        );
        if (isUnresolvedRule) {
          const hint = grp.resolution_hint || '当前平铺文件命名规则缺少必要变量，修改单图名无法解决';
          for (const item of grp.items) {
            const k = normPathKey(item.path);
            if (!skippedMap.has(k) && !baseSkippedKeys.has(k) && !ruleErrorByKey.has(k)) {
              ruleErrorByKey.set(k, hint);
            }
          }
        }
        return {activeCount, isUnresolvedRule};
      });

      // Track natural names & ancestor directories owned by non-overridden active items inside the modal
      // so manual overrides never hijack innocent normal images or collide with directory hierarchy.
      const normalLocalFolders = new Set(occupiedOutside);
      const normalLocalParents = new Set(occupiedOutsideParents);
      const normalLocalSkus = new Set(occupiedSkusOutside);
      const reservedLocal = new Set(occupiedOutside);
      const reservedLocalParents = new Set(occupiedOutsideParents);
      const reservedSkusLocal = new Set(occupiedSkusOutside);

      const seenItemKeys = new Set();
      const itemBaseCandidates = [];
      for (const grp of groups) {
        for (const item of grp.items) {
          const k = normPathKey(item.path);
          if (seenItemKeys.has(k)) continue;
          seenItemKeys.add(k);
          const excluded = skippedMap.has(k) || baseSkippedKeys.has(k);
          const overrideEntry = overrideMap.get(k);
          const rawOverride = overrideEntry ? overrideEntry.value : '';
          const trimmedOverride = rawOverride.trim();
          const prefix = itemPrefix(item);
          const baseSeg = itemBaseSegment(item);
          const segment = trimmedOverride || baseSeg;
          const full = prefix ? `${prefix}/${segment}` : segment;
          const fullFolded = full.toLowerCase();
          const sku = normalizeSku(full, skuMode);
          if (!excluded) {
            reservedLocal.add(fullFolded);
            for (const anc of ancestorsOf(fullFolded)) reservedLocalParents.add(anc);
            if (sku) reservedSkusLocal.add(sku.toLowerCase());
            if (!trimmedOverride) {
              normalLocalFolders.add(fullFolded);
              for (const anc of ancestorsOf(fullFolded)) normalLocalParents.add(anc);
              if (sku) normalLocalSkus.add(sku.toLowerCase());
            }
          }
          itemBaseCandidates.push({
            item, k, excluded, rawOverride, trimmedOverride, prefix, baseSeg, segment, full, sku,
          });
        }
      }

      const assignedNormal = new Set(occupiedOutside);
      const assignedNormalParents = new Set(occupiedOutsideParents);
      const assignedNormalSkus = new Set(occupiedSkusOutside);
      const assignedAll = new Set(occupiedOutside);
      const assignedAllParents = new Set(occupiedOutsideParents);
      const assignedAllSkus = new Set(occupiedSkusOutside);

      for (const entry of itemBaseCandidates) {
        const {k, excluded, rawOverride, trimmedOverride, prefix, baseSeg} = entry;
        let segment = entry.segment;
        let full = entry.full;
        let sku = entry.sku;
        let error = '';
        let autoSuffixApplied = false;

        if (!excluded) {
          if (ruleErrorByKey.has(k)) {
            error = ruleErrorByKey.get(k);
          } else if (trimmedOverride) {
            error = validateOverrideSegment(trimmedOverride);
            if (!error) {
              const folded = full.toLowerCase();
              const skuFolded = sku.toLowerCase();
              const ancestorBlocked = ancestorsOf(folded).find(a => occupiedOutside.has(a) || normalLocalFolders.has(a));
              if (occupiedOutside.has(folded) || normalLocalFolders.has(folded)) {
                error = `与批次中其他正常图片「${full}」重名，请更换名称`;
              } else if (occupiedOutsideParents.has(folded) || normalLocalParents.has(folded)) {
                error = `与子目录「${full}/...」层级冲突，请更换名称`;
              } else if (ancestorBlocked) {
                error = `父目录与根图「${ancestorBlocked}」层级冲突，请更换名称`;
              } else if (skuFolded && (occupiedSkusOutside.has(skuFolded) || normalLocalSkus.has(skuFolded))) {
                error = `与批次中其他正常图片的云端 SKU「${sku}」重名，请更换名称`;
              }
            }
          } else {
            const folded = full.toLowerCase();
            const skuFolded = sku.toLowerCase();
            const hitsParent = assignedNormalParents.has(folded);
            const hitsAncestor = ancestorsOf(folded).some(a => assignedNormal.has(a));
            const hitsNormal = assignedNormal.has(folded) || hitsParent || hitsAncestor
              || (skuFolded && assignedNormalSkus.has(skuFolded));
            if (autoDedupeOn && hitsNormal) {
              const used = new Set([...reservedLocal, ...assignedAll]);
              const usedParents = new Set([...reservedLocalParents, ...assignedAllParents]);
              const usedSkus = new Set([...reservedSkusLocal, ...assignedAllSkus]);
              if (hitsAncestor && prefix) {
                const nextPrefix = makeDedupedOuterPrefix(prefix, segment, used, usedParents, usedSkus, skuMode);
                full = `${nextPrefix}/${segment}`;
              } else {
                segment = makeDedupedName(baseSeg, used, usedParents, usedSkus, prefix, skuMode);
                full = prefix ? `${prefix}/${segment}` : segment;
              }
              sku = normalizeSku(full, skuMode);
              autoSuffixApplied = true;
            }
            const nextFolded = full.toLowerCase();
            assignedNormal.add(nextFolded);
            for (const anc of ancestorsOf(nextFolded)) assignedNormalParents.add(anc);
            if (sku) assignedNormalSkus.add(sku.toLowerCase());
          }

          if (!error) {
            const finalFolded = full.toLowerCase();
            const finalSkuFolded = sku.toLowerCase();
            if (occupiedOutside.has(finalFolded)) {
              error = `与批次中其他正常图片「${full}」重名，请更换名称`;
            } else if (occupiedOutsideParents.has(finalFolded)) {
              error = `与子目录「${full}/...」层级冲突，请给该图改名或跳过`;
            } else if (finalSkuFolded && occupiedSkusOutside.has(finalSkuFolded)) {
              error = `与批次中其他正常图片的云端 SKU「${sku}」重名，请更换名称`;
            } else {
              const list = activeUsage.get(finalFolded) || [];
              list.push(k);
              activeUsage.set(finalFolded, list);
              for (const anc of ancestorsOf(finalFolded)) {
                const plist = activeParents.get(anc) || [];
                plist.push(k);
                activeParents.set(anc, plist);
              }
              if (finalSkuFolded) {
                const slist = activeSkuUsage.get(finalSkuFolded) || [];
                slist.push(k);
                activeSkuUsage.set(finalSkuFolded, slist);
              }
            }
            assignedAll.add(finalFolded);
            for (const anc of ancestorsOf(finalFolded)) assignedAllParents.add(anc);
            if (finalSkuFolded) assignedAllSkus.add(finalSkuFolded);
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
          sku,
          error,
          autoSuffixApplied,
        });
      }

      let collisionItems = 0;
      for (const [k, info] of perItem.entries()) {
        if (info.excluded || info.error) continue;
        const f = info.full.toLowerCase();
        const hits = activeUsage.get(f) || [];
        const childHits = activeParents.get(f) || [];
        const ancestorHit = ancestorsOf(f).find(a => (activeUsage.get(a) || []).length > 0 || occupiedOutside.has(a));
        const skuHits = info.sku ? (activeSkuUsage.get(info.sku.toLowerCase()) || []) : [];
        if (hits.length > 1) {
          info.error = `仍有 ${hits.length} 张图共用输出名「${info.full}」`;
          collisionItems += 1;
        } else if (childHits.length > 0 || occupiedOutsideParents.has(f)) {
          info.error = `与子目录「${info.full}/...」层级冲突，请给该图改名或跳过`;
          collisionItems += 1;
        } else if (ancestorHit) {
          info.error = `父目录与根图「${ancestorHit}」层级冲突，请给根图改名或跳过`;
          collisionItems += 1;
        } else if (skuHits.length > 1) {
          info.error = `仍有 ${skuHits.length} 张图共用云端 SKU「${info.sku}」`;
          collisionItems += 1;
        }
      }

      let unresolvedGroups = 0;
      const groupStates = groups.map((grp, gIdx) => {
        const {activeCount, isUnresolvedRule} = groupRuleMeta[gIdx];
        const hasError = isUnresolvedRule || grp.items.some(item => Boolean(perItem.get(normPathKey(item.path)).error));
        if (hasError) unresolvedGroups += 1;
        return {activeCount, hasError, isUnresolvedRule};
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
          <h2 id="naming-conflict-title"></h2>
          <p class="conflict-dialog-subtitle">以下操作仅影响本次导出内存参数，不写入偏好设置，绝不修改或删除硬盘原文件。</p>
        </div>
        <button type="button" class="icon" data-conflict-close aria-label="关闭">✕</button>
      </header>
      <div class="conflict-dialog-toolbar">
        <div class="conflict-toolbar-status" data-conflict-status aria-live="polite"></div>
        <div class="conflict-toolbar-actions" data-conflict-toolbar-actions></div>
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

    const titleEl = dialog.querySelector('#naming-conflict-title');
    const statusHost = dialog.querySelector('[data-conflict-status]');
    const toolbarActionsHost = dialog.querySelector('[data-conflict-toolbar-actions]');
    const bodyHost = dialog.querySelector('[data-conflict-body]');
    const applyBtn = dialog.querySelector('[data-conflict-apply]');
    let applying = false;

    function syncToolbarAndHeader() {
      titleEl.textContent = hasConflictsMode ? '处理重名冲突' : '重名自动补后缀明细';
      const hasEditableGroup = groups.some(g => !g.rule_level);
      toolbarActionsHost.innerHTML = `
        ${suggestGroupedLayout ? '<button type="button" data-conflict-switch-grouped>切换按子文件夹分款</button>' : ''}
        ${hasEditableGroup ? '<button type="button" data-conflict-all-suffix>一键给全部重名补后缀</button>' : ''}
      `;
    }

    function updateStatusAndApply(evalState) {
      const {unresolvedGroups, invalidCount} = evalState;
      if (unresolvedGroups > 0 || invalidCount > 0) {
        statusHost.innerHTML = `<span class="conflict-pill is-danger">仍有 ${unresolvedGroups || 1} 组冲突待处理</span>`;
        applyBtn.disabled = true;
      } else if (serverRejectReason) {
        statusHost.innerHTML = `<span class="conflict-pill is-danger">${esc(serverRejectReason)}</span>`;
        applyBtn.disabled = true;
      } else {
        statusHost.innerHTML = `<span class="conflict-pill is-ok">✓ 所有重名已解决，可以安全导出</span>`;
        applyBtn.disabled = applying;
      }
    }

    function renderModal(preserveFocusPath = null) {
      syncToolbarAndHeader();
      const evalState = computeState();
      const {perItem, groupStates} = evalState;
      const scrollTop = bodyHost.scrollTop;

      updateStatusAndApply(evalState);

      bodyHost.innerHTML = groups.map((grp, gIdx) => {
        const gs = groupStates[gIdx];
        const statusBadge = gs.hasError
          ? '<span class="conflict-group-badge is-danger">未解决</span>'
          : gs.activeCount <= 1
            ? '<span class="conflict-group-badge is-ok">已去重</span>'
            : '<span class="conflict-group-badge is-ok">已区分</span>';
        const ruleBanner = grp.rule_level
          ? `<div class="conflict-rule-banner" role="alert">${esc(grp.resolution_hint || '当前平铺文件命名规则缺少必要变量，修改单图名无法解决，请关闭弹窗调整文件规则或开启自动补后缀。')}</div>`
          : '';
        return `<section class="conflict-group ${gs.hasError ? 'has-error' : 'is-resolved'}" data-conflict-group="${gIdx}">
          <header class="conflict-group-head">
            <div class="conflict-group-title">
              <strong>目标名：${esc(grp.target_name)}</strong>
              <span class="conflict-reason-tag">${esc(grp.reason_label || '输出重名')}</span>
              ${statusBadge}
            </div>
            ${grp.rule_level ? '' : `<button type="button" class="conflict-mini-btn" data-conflict-group-suffix="${gIdx}">本组补后缀</button>`}
          </header>
          ${ruleBanner}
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
                    <span>${isFlatOutput ? '本次基础名（不含后缀）' : '本次输出名'}</span>
                    <input type="text" maxlength="100" data-conflict-rename="${attr(item.path)}" value="${attr(inputValue)}" ${info.excluded || grp.rule_level ? 'disabled' : ''} placeholder="${attr(itemBaseSegment(item))}">
                  </label>
                  <div class="conflict-rename-feedback" data-feedback-for="${attr(k)}">${
                    info.excluded
                      ? '<small class="is-muted">本次任务将跳过此图（原文件不变）</small>'
                      : info.error
                        ? `<small class="is-error">${esc(info.error)}</small>`
                        : info.autoSuffixApplied
                          ? `<small class="is-auto">已自动补后缀 → ${esc(info.full)}</small>`
                          : `<small class="is-ok">输出 → ${esc(info.full)}${info.sku && info.sku !== info.full ? `（SKU: ${esc(info.sku)}）` : ''}</small>`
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
      const {perItem, groupStates} = evalState;
      updateStatusAndApply(evalState);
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
                  : `<small class="is-ok">输出 → ${esc(info.full)}${info.sku && info.sku !== info.full ? `（SKU: ${esc(info.sku)}）` : ''}</small>`;
          }
        }
      });
    }

    function autoSuffixGroups(targetIndices) {
      serverRejectReason = '';
      const evalState = computeState();
      const used = new Set(occupiedOutside);
      const usedParents = new Set(occupiedOutsideParents);
      const usedSkus = new Set(occupiedSkusOutside);
      for (const info of evalState.perItem.values()) {
        if (!info.excluded && info.full) {
          const f = info.full.toLowerCase();
          used.add(f);
          for (const anc of ancestorsOf(f)) usedParents.add(anc);
          if (info.sku) usedSkus.add(info.sku.toLowerCase());
        }
      }
      for (const gIdx of targetIndices) {
        const grp = groups[gIdx];
        if (!grp || grp.rule_level) continue;
        const activeItems = grp.items.filter(item => {
          const k = normPathKey(item.path);
          return !skippedMap.has(k) && !baseSkippedKeys.has(k);
        });
        // Collect all ancestor directories required by nested child items in this group.
        // Any root item matching an ancestor directory (e.g. Style.png vs Style/cat.png) MUST be renamed,
        // because renaming the child's leaf (Style/cat -> Style/cat_2) never frees the ancestor folder Style!
        const groupParents = new Set();
        for (const item of activeItems) {
          const k = normPathKey(item.path);
          const prefix = itemPrefix(item);
          const baseSeg = itemBaseSegment(item);
          const curSeg = (overrideMap.get(k)?.value || '').trim() || baseSeg;
          const curFull = prefix ? `${prefix}/${curSeg}` : curSeg;
          for (const anc of ancestorsOf(curFull.toLowerCase())) {
            groupParents.add(anc);
          }
        }
        const seenInGroup = new Set();
        const seenSkusInGroup = new Set();
        for (let i = 0; i < activeItems.length; i += 1) {
          const item = activeItems[i];
          const k = normPathKey(item.path);
          const prefix = itemPrefix(item);
          const baseSeg = itemBaseSegment(item);
          const curSeg = (overrideMap.get(k)?.value || '').trim() || baseSeg;
          const curFull = prefix ? `${prefix}/${curSeg}` : curSeg;
          const curFullFolded = curFull.toLowerCase();
          const curSkuFolded = normalizeSku(curFull, skuMode).toLowerCase();
          const collidesAsAncestor = groupParents.has(curFullFolded) || occupiedOutsideParents.has(curFullFolded);
          const collidesWithAncestor = ancestorsOf(curFullFolded).some(a => seenInGroup.has(a) || occupiedOutside.has(a));
          const collidesExact = seenInGroup.has(curFullFolded) || occupiedOutside.has(curFullFolded);
          const collidesSku = Boolean(curSkuFolded && (seenSkusInGroup.has(curSkuFolded) || occupiedSkusOutside.has(curSkuFolded)));
          const curFree = !collidesAsAncestor && !collidesWithAncestor && !collidesExact && !collidesSku;
          if (curFree) {
            seenInGroup.add(curFullFolded);
            used.add(curFullFolded);
            for (const anc of ancestorsOf(curFullFolded)) usedParents.add(anc);
            if (curSkuFolded) {
              seenSkusInGroup.add(curSkuFolded);
              usedSkus.add(curSkuFolded);
            }
            continue;
          }
          const nextSeg = makeDedupedName(baseSeg, used, usedParents, usedSkus, prefix, skuMode);
          const nextFull = prefix ? `${prefix}/${nextSeg}` : nextSeg;
          const nextFullFolded = nextFull.toLowerCase();
          const nextSkuFolded = normalizeSku(nextFull, skuMode).toLowerCase();
          overrideMap.set(k, {path: item.path, value: nextSeg});
          seenInGroup.add(nextFullFolded);
          used.add(nextFullFolded);
          for (const anc of ancestorsOf(nextFullFolded)) usedParents.add(anc);
          if (nextSkuFolded) {
            seenSkusInGroup.add(nextSkuFolded);
            usedSkus.add(nextSkuFolded);
          }
        }
      }
      renderModal();
    }

    dialog.addEventListener('cancel', (event) => {
      if (applying) event.preventDefault();
    });
    dialog.addEventListener('close', () => dialog.remove(), {once: true});
    dialog.addEventListener('input', (event) => {
      if (applying) return;
      const inputEl = event.target.closest('[data-conflict-rename]');
      if (!inputEl) return;
      serverRejectReason = '';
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
      if (applying) return;
      const toggle = event.target.closest('[data-conflict-toggle]');
      if (!toggle) return;
      serverRejectReason = '';
      const path = toggle.dataset.conflictToggle;
      const k = normPathKey(path);
      if (toggle.checked) skippedMap.delete(k);
      else skippedMap.set(k, path);
      renderModal();
    });

    dialog.addEventListener('click', async (event) => {
      if (applying) return;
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
        if (evalState.unresolvedGroups > 0 || evalState.invalidCount > 0 || serverRejectReason) return;
        if (getInput().trim() !== inputSnapshot) {
          notify('印花目录已切换，请重新检查重名。', true);
          dialog.close();
          return;
        }
        applying = true;
        applyBtn.disabled = true;
        dialog.querySelectorAll('[data-conflict-close]').forEach(btn => { btn.disabled = true; });
        try {
          const nextExcluded = [...skippedMap.values()];
          const nextOverrides = {};
          for (const [k, entry] of overrideMap.entries()) {
            const trimmed = String(entry.value || '').trim();
            if (trimmed && !skippedMap.has(k) && !baseSkippedKeys.has(k)) {
              nextOverrides[entry.path] = trimmed;
            }
          }
          // Dry-run verify candidate resolution on server BEFORE touching any app state or preferences.
          const verified = await verifyCandidate({excluded_paths: nextExcluded, name_overrides: nextOverrides});
          if (!verified || verified.conflicts?.length || verified.error) {
            const msg = verified?.error || `仍有 ${verified?.conflicts?.length || 1} 组重名冲突，请继续处理。`;
            if (verified?.conflicts?.length) {
              syncFromPreflight(verified);
              const refreshedEval = computeState();
              serverRejectReason = (refreshedEval.unresolvedGroups === 0 && refreshedEval.invalidCount === 0) ? msg : '';
            } else {
              serverRejectReason = msg;
            }
            applying = false;
            dialog.querySelectorAll('[data-conflict-close]').forEach(btn => { btn.disabled = false; });
            renderModal();
            notify(msg, true);
            return;
          }
          if (getInput().trim() !== inputSnapshot) {
            notify('印花目录已切换，已取消应用旧调整。', true);
            dialog.close();
            return;
          }
          await applyResolution({excluded_paths: nextExcluded, name_overrides: nextOverrides});
          await runPreflightNow(true);
          dialog.close();
          if (onContinue) {
            await onContinue();
          } else {
            notify('已应用本次临时命名与跳过设置（不写入偏好，原文件未修改）');
          }
        } catch (error) {
          serverRejectReason = error.message || '服务端预检失败，请调整后重试';
          applying = false;
          dialog.querySelectorAll('[data-conflict-close]').forEach(btn => { btn.disabled = false; });
          renderModal();
          notify(error.message, true);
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

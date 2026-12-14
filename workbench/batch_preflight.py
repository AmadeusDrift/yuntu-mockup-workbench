"""Read-only checks for the selected scenes, source files and export destination."""
import copy
import hashlib
import json
import os
from pathlib import Path

import catalog
import compatibility
import engine
import nas_export
from artwork_sources import cached_thumbnail, group_members, signature, source_key
from artwork_selection import for_source, for_scene, select_paths
from cache import cache_key
from export_naming import plan_flat_outputs, plan_outputs
from parallel_batch import batch_inputs, discover_inputs
from PIL import Image, UnidentifiedImageError


def select_scenes(template, selection):
    """Apply one batch's selection to its private template copy."""
    if not any(s['mode'] == 'replace' and s['targets'] for s in template['scenes']):
        raise ValueError(f'「{template["name"]}」没有换图场景。请重新识别模板，或在「场景与导出顺序」中选择换图和印花图层。')
    catalog.updated_scenes(template, template['scenes'])
    available = [s for s in template['scenes'] if s['mode'] != 'skip']
    chosen = selection.get(template['id'], [s['id'] for s in available])
    if not isinstance(chosen, list) or any(not isinstance(s, str) for s in chosen):
        raise ValueError('本次套图场景选择无效，请重新选择')
    if not chosen:
        raise ValueError(f'「{template["name"]}」请至少选择一个本次套图场景')
    selected = set(chosen)
    if not selected <= {s['id'] for s in available}:
        raise ValueError(f'「{template["name"]}」的可导出场景已变化，请重新选择')
    numbers = [i for i, scene in enumerate(available, 1) if scene['id'] in selected]
    # A subset retains the imported findings on its selected scenes.
    report = compatibility.current(template)
    for scene in available:
        if scene['id'] not in selected:
            scene['mode'] = 'skip'
    if report and not compatibility.current(template):
        issues = [item for item in report['issues'] if not item.get('scene') or item['scene'] in selected]
        template['compatibility'] = compatibility.report(template, issues, report.get('warnings', ()))
        if 'scene_quality' in report:
            template['compatibility']['scene_quality'] = {key:value for key, value in report['scene_quality'].items()
                                                         if key in selected}
    return template['name'], numbers


def check_output(output):
    parent = output
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if not parent.is_dir():
        raise ValueError('保存路径上的这个位置不是文件夹：' + str(parent))
    if not os.access(parent, os.W_OK):
        raise ValueError('当前账号无法写入文件夹：' + str(parent))


def inspect_artwork(path, settings):
    members = group_members(path)
    transparent = False
    max_alpha = 0
    for item in (members or {'single': path}).values():
        # Use the renderer's decoder, including EXIF orientation and ICC handling.
        with engine.load_image(item, preserve_alpha=settings['fit'] in ('auto','cover_bleed')) as image:
            low, high = image.getchannel('A').getextrema()
            if high == 0:
                raise ValueError('图片完全透明，印花不会出现在成品中')
            transparent |= low < 255
            max_alpha = max(max_alpha, high)
    return dict(grouped=bool(members), transparent=transparent, max_alpha=max_alpha)


def inspect_template(service, template):
    current = compatibility.current(template)
    if current:
        return current
    manifest = service.cache.root / cache_key(template) / 'template.json'
    active = [s for s in template['scenes'] if s['mode'] != 'skip']
    try:
        cached = json.loads(manifest.read_bytes())
        scenes = cached['scenes']
        if cached.get('source_digest') == template['digest'] and len(scenes) == len(active):
            from accessory import scene_capabilities
            result = compatibility.report(template, [], cached.get('warnings', ()))
            result['scene_quality'] = {s['id']:scene_capabilities(compiled) for s, compiled in zip(active, scenes)}
            return result
    except (FileNotFoundError, ValueError, KeyError):
        pass
    # A legacy catalog can lack a report for the selected layers. Check only those scenes.
    return catalog.audit(catalog.PSDImage.open(template['path']), template)


def run(service, data, default_layout):
    if not isinstance(data, dict):
        raise ValueError('批次预检参数无效')
    blockers, notices = [], []
    errors = 0
    warnings = 0
    counts = dict(templates=0, artworks=0, scenes=0, images=0)

    def issue(severity, subject, message, action):
        nonlocal errors, warnings
        if severity == 'error':
            errors += 1
            items = blockers
        else:
            warnings += 1
            items = notices
        if len(items) < 100:
            items.append(dict(severity=severity, subject=subject, message=str(message), action=action))

    ids = data.get('ids', [])
    if not isinstance(ids, list) or any(not isinstance(ident, str) for ident in ids):
        raise ValueError('模板选择无效')
    ids = list(dict.fromkeys(ids))
    selected = data.get('scene_selection', {})
    if not isinstance(selected, dict) or set(selected) - set(ids):
        raise ValueError('本次套图场景选择无效，请重新选择')
    if not ids:
        issue('error', '模板', '尚未选择模板', '在第一步勾选本批需要使用的 PSD。')
    templates, numbers, quality_scenes = [], [], []
    with service.lock:
        originals = {t['id']: copy.deepcopy(t) for t in service.templates if t['id'] in ids}
    for ident in ids:
        template = originals.get(ident)
        if not template:
            issue('error', ident, '模板已移除', '重新选择本批模板。')
            continue
        counts['templates'] += 1
        name = template['name']
        source_valid = True
        try:
            path = Path(template['path'])
            stat = path.stat()
            signature = template['signature']
            if stat.st_size != signature['bytes'] or (stat.st_mtime_ns != signature['mtime']
                    and catalog.fingerprint(path)['sha256'] != template['digest']):
                raise ValueError('PSD 已修改')
        except (OSError, KeyError, ValueError) as exc:
            source_valid = False
            issue('error', name, exc, '在模板管理中重新导入原 PSD，并核对场景。')
        try:
            item = select_scenes(template, selected)
            templates.append(template)
            numbers.append(item)
            counts['scenes'] += len(item[1])
        except (KeyError, ValueError, TypeError) as exc:
            issue('error', name, exc, '在模板设置中核对场景和印花图层。')
            continue
        report = compatibility.current(template)
        if not report and source_valid:
            try:
                report = inspect_template(service, template)
            except (ValueError, OSError, KeyError, IndexError, TypeError) as exc:
                issue('error', name, '检查所选 PSD 场景失败：' + str(exc), '检查并重新导入原 PSD，核对已选场景。')
        if report:
            for scene in template['scenes']:
                caps = report.get('scene_quality', {}).get(scene['id'])
                if caps and scene['mode'] == 'replace':
                    key = f"{template['id']}/{template['digest']}/{scene['id']}"
                    quality_scenes.append((name + ' / ' + scene['name'], {'quality_key':key}, caps))
            for item in report['issues']:
                subject = ' / '.join(str(part) for part in (name, item.get('scene_name'), item.get('layer')) if part)
                issue('error', subject, item['message'], '修改 PSD 后重新导入，或取消勾选这个场景。')
            for message in report.get('warnings', []):
                issue('warning', name, message, '在「确认效果」中核对该场景的成品预览。')
        if not any(s['mode'] == 'replace' for s in template['scenes']):
            issue('warning', name, '本次选择的场景均为固定图，每张印花将得到相同画面', '如需替换印花，请勾选一个换图场景。')

    nas, cloud = data.get('nas'), data.get('cloud')
    if nas is not None and cloud is not None:
        issue('error', '交付位置', '每批只能选择一个导出位置', '在导出步骤重新选择交付方式。')
    settings = None
    try:
        merged_settings = service._merge_naming_overrides(
            data.get('settings', {}), data.get('excluded_paths'), data.get('name_overrides')
        )
        settings = engine.settings_checked(merged_settings)
        if cloud is not None or nas is not None:
            settings['format'] = 'jpg'
        for key in ('input_layout', 'input_exclude'):
            settings.setdefault(key, default_layout[key])
    except (KeyError, TypeError, ValueError) as exc:
        issue('error', '导出设置', exc, '检查尺寸、图片格式、质量及命名设置。')
    files = []
    excluded_dirs = []
    filtered_duplicates = []
    folder = data.get('input', '')
    source = Path(folder).resolve()
    try:
        if not str(folder).strip() or not source.is_dir():
            raise ValueError('请选择存在的印花文件夹')
        if settings is not None:
            discovered = discover_inputs(
                engine, source, settings,
                excluded_dirs=excluded_dirs, filtered_duplicates=filtered_duplicates,
            )
            selected_paths = select_paths(discovered, settings)
            limit_val = int(data.get('limit', 0))
            if limit_val < 0:
                raise ValueError('测试数量不能为负数')
            if limit_val:
                selected_paths = selected_paths[:limit_val]
            if not selected_paths:
                raise ValueError('输入文件夹中没有可处理的印花图片')
            from artwork_sources import signature
            files = [(path, *signature(path)) for path in selected_paths]
    except (ValueError, TypeError, OSError) as exc:
        issue('error', '印花来源', exc, '核对印花目录、勾选范围、排除词和测试数量。')
    counts['artworks'] = len(files)
    counts['images'] = len(files) * counts['scenes']
    for path, size, stamp in files:
        label = source_key(path, source)
        options = for_source(settings, path)
        try:
            pixels = inspect_artwork(path, options)
        except UnidentifiedImageError:
            issue('error', label, '无法识别印花的图片格式。', '请将原图另存为 sRGB PNG 或 JPG，或在本批跳过这张。')
            continue
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            issue('error', label, exc, '重新保存可读取的 sRGB 印花，或在本批跳过这张。')
            continue
        for subject, scene, caps in quality_scenes:
            local = for_scene(options, scene)
            if local.get('acrylic') or local.get('match_hanging'):
                from accessory import check_source
                try:
                    check_source(caps, local, **pixels)
                except ValueError as exc:
                    issue('error', subject + ' / ' + label, exc, '更换印花，或在该图该场景的「确认效果」中调整选项。')

    persistent = isinstance(cloud, dict) and 'operatorId' not in cloud
    try:
        if nas is not None or cloud is not None and not persistent:
            output = service.nas.root if nas is not None else service.cloud.root
            if source == output or source in output.parents or output in source.parents:
                raise ValueError('印花目录与本机交付工作目录重叠')
        else:
            output = service.output_directory(data.get('output', ''), folder)
            if persistent and (output == service.root or service.root in output.parents):
                raise ValueError('请选择工作台数据目录之外的成品文件夹')
        check_output(output)
    except (OSError, ValueError) as exc:
        issue('error', '输出目录', exc, '选择与印花目录分开的可写文件夹。')
    naming_report = {}
    sku_mode = 'dash' if persistent else None
    if settings and files and templates:
        try:
            flat = settings.get('output_layout') == 'flat'
            plans = plan_flat_outputs(files, numbers, settings, engine.safe_name, source, report=naming_report) if flat else None
            if nas is not None or cloud is not None:
                plan = dict(templates=templates, settings=settings, scene_numbers=numbers, flat_plans=plans,
                            input=str(source), output=str(data.get('output', '')))
                if nas is not None:
                    nas_export.prepare(nas, service.nas.share, plan, files)
                elif persistent:
                    service.cloud.prepare(cloud, plan, files, persistent=True)
                else:
                    if not isinstance(cloud, dict) or not cloud.get('operatorId') or not cloud.get('groupId'):
                        raise ValueError('请选择云图业务账号')
                    if len(str(cloud.get('product', '')).strip()) > 150:
                        raise ValueError('产品名称超过 150 个字符')
                    nas_export.product_rows(plan, files, cloud=True)
                if not flat:
                    for name, scenes in numbers[:1]:
                        plan_outputs(files, len(scenes), settings, engine.safe_name, source, name,
                                     report=naming_report, sku_mode=sku_mode)
                else:
                    sku_settings = dict(settings, naming=dict(settings.get('naming', {}), image='{scene:02}'))
                    plan_outputs(files, len(numbers[0][1]), sku_settings, engine.safe_name, source,
                                 numbers[0][0], report=naming_report, context='cloud_flat', sku_mode=sku_mode)
            elif not flat:
                for idx_t, (name, scenes) in enumerate(numbers):
                    plan_outputs(files, len(scenes), settings, engine.safe_name, source, name,
                                 report=naming_report if idx_t == 0 else None)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            issue('error', '成品命名与图位', exc, '核对导出命名规则、首图和选中的图位。')
    excluded_dirs_summary = dict(
        dir_count=len(excluded_dirs),
        image_count=sum(item['image_count'] for item in excluded_dirs),
        dirs=excluded_dirs[:100],
    )
    return dict(
        ok=not errors,
        counts=counts,
        issues=(blockers + notices)[:100],
        errorCount=errors,
        warningCount=warnings,
        conflicts=naming_report.get('conflicts', naming_report.get('flat_conflict_groups', [])),
        auto_renamed=naming_report.get('auto_renamed', naming_report.get('flat_auto_renamed', [])),
        auto_renamed_groups=naming_report.get('auto_renamed_groups', naming_report.get('flat_auto_renamed_groups', [])),
        flat_auto_renamed=naming_report.get('flat_auto_renamed', []),
        filtered_duplicates=filtered_duplicates[:200],
        filtered_duplicates_total=len(filtered_duplicates),
        excluded_dirs_summary=excluded_dirs_summary,
        suggest_grouped_layout=bool(naming_report.get('suggest_grouped_layout', False)),
        rule_warning=naming_report.get('rule_warning', ''),
    )


MAX_PREFLIGHT_THUMBS = 40


def _attach_thumbnails(service, items, *, max_generate=MAX_PREFLIGHT_THUMBS):
    cache = service.root / 'artworks'
    cache.mkdir(exist_ok=True)
    url_cache = {}
    generated = 0
    for item in items:
        raw_path = item.get('path')
        if not raw_path:
            item['thumb_url'] = ''
            continue
        if raw_path in url_cache:
            item['thumb_url'] = url_cache[raw_path]
            continue
        url = ''
        try:
            path = Path(raw_path)
            resolved = path.resolve()
            key = hashlib.sha256(('artwork-thumbnail-v2:' + str(resolved) + repr(signature(path))).encode('utf-8')).hexdigest()
            cached_file = cache / (key + '.png')
            if cached_file.is_file():
                url = '/media/artworks/' + cached_file.name
            elif generated < max_generate:
                thumb, _, _, _ = cached_thumbnail(path, cache, resolved)
                url = '/media/artworks/' + thumb.name
                generated += 1
        except (OSError, ValueError):
            url = ''
        url_cache[raw_path] = url
        item['thumb_url'] = url


def run_naming(service, data, default_layout):
    """Fast read-only naming & collision preflight unified with actual local/cloud output rules."""
    if not isinstance(data, dict):
        raise ValueError('命名预检参数无效')
    folder = str(data.get('input', '')).strip()
    empty_result = dict(
        ok=True,
        error='',
        total_artworks=0,
        total_scanned=0,
        auto_dedupe=False,
        input_layout='flat',
        output_layout='folders',
        sku_mode=None,
        conflicts=[],
        auto_renamed=[],
        auto_renamed_groups=[],
        flat_auto_renamed=[],
        filtered_duplicates=[],
        filtered_duplicates_total=0,
        excluded_total=0,
        excluded_dirs_summary=dict(dir_count=0, image_count=0, dirs=[]),
        suggest_grouped_layout=False,
        rule_warning='',
        occupied_names=[],
        occupied_skus=[],
    )
    if not folder or not Path(folder).is_dir():
        return dict(empty_result, ok=False, error='请选择存在的印花文件夹')
    source = Path(folder).resolve()
    cloud = data.get('cloud')
    nas = data.get('nas')
    is_cloud_or_nas = cloud is not None or nas is not None
    persistent_cloud = isinstance(cloud, dict) and 'operatorId' not in cloud
    sku_mode = 'dash' if persistent_cloud else None

    merged_settings = service._merge_naming_overrides(
        data.get('settings', {}), data.get('excluded_paths'), data.get('name_overrides')
    )
    try:
        settings = engine.settings_checked(merged_settings)
    except (KeyError, TypeError, ValueError) as exc:
        return dict(empty_result, ok=False, error=str(exc))
    if is_cloud_or_nas:
        settings['format'] = 'jpg'
    for key in ('input_layout', 'input_exclude'):
        settings.setdefault(key, default_layout[key])

    excluded_dirs = []
    filtered_duplicates = []
    excluded_paths = []
    discovered = discover_inputs(
        engine, source, settings,
        excluded_paths=excluded_paths,
        excluded_dirs=excluded_dirs,
        filtered_duplicates=filtered_duplicates,
    )
    excluded_dirs_summary = dict(
        dir_count=len(excluded_dirs),
        image_count=sum(item['image_count'] for item in excluded_dirs),
        dirs=excluded_dirs[:100],
    )
    base_meta = dict(
        total_scanned=len(discovered),
        auto_dedupe=bool(settings.get('naming', {}).get('auto_dedupe', False)),
        input_layout=settings.get('input_layout', 'flat'),
        output_layout=settings.get('output_layout', 'folders'),
        sku_mode=sku_mode,
        filtered_duplicates=filtered_duplicates[:200],
        filtered_duplicates_total=len(filtered_duplicates),
        excluded_total=len(excluded_paths),
        excluded_dirs_summary=excluded_dirs_summary,
    )
    try:
        selected_paths = select_paths(discovered, settings)
        limit_val = int(data.get('limit', 0))
        if limit_val < 0:
            raise ValueError('测试数量不能为负数')
        if limit_val:
            selected_paths = selected_paths[:limit_val]
    except (ValueError, TypeError) as exc:
        return dict(empty_result, **base_meta, ok=False, error=str(exc))

    files = []
    for path in selected_paths:
        try:
            size = path.stat().st_size if path.is_file() else 0
        except OSError:
            size = 0
        files.append((path, size, 0))

    if not files:
        return dict(empty_result, **base_meta, ok=True, total_artworks=0)

    ids = data.get('ids') or []
    scene_selection = data.get('scene_selection') or {}
    scene_numbers = []
    with service.lock:
        for ident in dict.fromkeys(ids):
            tpl = next((copy.deepcopy(t) for t in service.templates if t['id'] == ident), None)
            if tpl:
                try:
                    scene_numbers.append(select_scenes(tpl, scene_selection))
                except ValueError:
                    pass
    if not scene_numbers:
        scene_numbers = [('模板', [1, 2, 3])]

    flat = settings.get('output_layout') == 'flat'
    naming_report = {'_no_raise': True}
    flat_report = {'_no_raise': True}
    error = ''
    try:
        if flat and not is_cloud_or_nas:
            # Local + flat: only flat output filenames matter; sequential numbering (1.jpg..N.jpg) never collides.
            plan_flat_outputs(files, scene_numbers, settings, engine.safe_name, source, report=flat_report)
            naming_report.update(dict(
                conflicts=flat_report.get('flat_conflict_groups', []),
                auto_renamed=flat_report.get('flat_auto_renamed', []),
                auto_renamed_groups=flat_report.get('flat_auto_renamed_groups', []),
                suggest_grouped_layout=False,
                rule_warning='',
                occupied_names=flat_report.get('flat_occupied_artworks', []),
                occupied_skus=[],
            ))
        elif flat and is_cloud_or_nas:
            # Cloud/NAS + flat: check both SKU rules AND flat image filename rules.
            sku_settings = dict(settings, naming=dict(settings.get('naming', {}), image='{scene:02}'))
            plan_outputs(
                files, len(scene_numbers[0][1]), sku_settings, engine.safe_name, source,
                scene_numbers[0][0], report=naming_report, context='cloud_flat', sku_mode=sku_mode,
            )
            plan_flat_outputs(files, scene_numbers, settings, engine.safe_name, source, report=flat_report)
            sku_conflicts = list(naming_report.get('conflicts', []))
            flat_conflicts = list(flat_report.get('flat_conflict_groups', []))
            # Include any rule-level flat conflicts always, plus artwork flat conflicts not already covered by SKU conflicts.
            covered_keys = {
                tuple(sorted(item['path'] for item in grp.get('items', [])))
                for grp in sku_conflicts
            }
            for fgrp in flat_conflicts:
                fkey = tuple(sorted(item['path'] for item in fgrp.get('items', [])))
                if fgrp.get('rule_level') or fkey not in covered_keys:
                    sku_conflicts.append(fgrp)
                    covered_keys.add(fkey)
            naming_report['conflicts'] = sku_conflicts
            if not naming_report.get('auto_renamed') and flat_report.get('flat_auto_renamed'):
                naming_report['auto_renamed'] = flat_report['flat_auto_renamed']
            if not naming_report.get('auto_renamed_groups') and flat_report.get('flat_auto_renamed_groups'):
                naming_report['auto_renamed_groups'] = flat_report['flat_auto_renamed_groups']
        else:
            plan_outputs(
                files, len(scene_numbers[0][1]), settings, engine.safe_name, source,
                scene_numbers[0][0], report=naming_report, sku_mode=sku_mode,
            )
    except ValueError as exc:
        error = str(exc)

    conflicts = naming_report.get('conflicts', [])
    auto_renamed = naming_report.get('auto_renamed', [])
    auto_renamed_groups = naming_report.get('auto_renamed_groups', [])
    flat_auto_renamed = flat_report.get('flat_auto_renamed', [])

    # Attach cached thumbnails lazily (capped uncached generation for large batches).
    thumb_targets = []
    for grp in (*conflicts, *auto_renamed_groups):
        thumb_targets.extend(grp.get('items', []))
    thumb_targets.extend(auto_renamed[:MAX_PREFLIGHT_THUMBS])
    thumb_targets.extend(filtered_duplicates[:MAX_PREFLIGHT_THUMBS])
    _attach_thumbnails(service, thumb_targets)

    return dict(
        ok=not conflicts and not error,
        error=error,
        total_artworks=len(files),
        **base_meta,
        conflicts=conflicts,
        auto_renamed=auto_renamed,
        auto_renamed_groups=auto_renamed_groups,
        flat_auto_renamed=flat_auto_renamed,
        suggest_grouped_layout=bool(naming_report.get('suggest_grouped_layout', False)),
        rule_warning=naming_report.get('rule_warning', ''),
        occupied_names=naming_report.get('occupied_names', []),
        occupied_skus=naming_report.get('occupied_skus', []),
    )

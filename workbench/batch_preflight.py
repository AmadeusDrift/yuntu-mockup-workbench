"""Read-only checks for the selected scenes, source files and export destination."""
import copy
import json
import os
from pathlib import Path

import catalog
import compatibility
import engine
import nas_export
from artwork_sources import group_members, source_key
from artwork_selection import for_source, for_scene
from cache import cache_key
from export_naming import plan_flat_outputs, plan_outputs
from parallel_batch import batch_inputs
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
        settings = engine.settings_checked(copy.deepcopy(data.get('settings', {})))
        if cloud is not None or nas is not None:
            settings['format'] = 'jpg'
        for key in ('input_layout', 'input_exclude'):
            settings.setdefault(key, default_layout[key])
    except (KeyError, TypeError, ValueError) as exc:
        issue('error', '导出设置', exc, '检查尺寸、图片格式、质量及命名设置。')
    files = []
    folder = data.get('input', '')
    source = Path(folder).resolve()
    try:
        if not str(folder).strip() or not source.is_dir():
            raise ValueError('请选择存在的印花文件夹')
        if settings is not None:
            files = batch_inputs(engine, source, settings, int(data.get('limit', 0)))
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
    if settings and files and templates:
        try:
            flat = settings.get('output_layout') == 'flat'
            plans = plan_flat_outputs(files, numbers, settings, engine.safe_name, source) if flat else None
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
            elif not flat:
                for name, scenes in numbers:
                    plan_outputs(files, len(scenes), settings, engine.safe_name, source, name)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            issue('error', '成品命名与图位', exc, '核对导出命名规则、首图和选中的图位。')
    return dict(ok=not errors, counts=counts, issues=(blockers + notices)[:100], errorCount=errors, warningCount=warnings)

"""Deterministic output names planned before concurrent rendering begins."""
import re
from pathlib import Path
from string import Formatter


def plan_explicit_outputs(templates, artworks, file_format, safe_name, *, delivery=False):
    """Keep renderer order and platform positions independent of each other."""
    products, rows, positions, files = [{} for _ in templates], [], set(), set()
    sku_spelling, main = {}, set()
    for index, template in enumerate(templates):
        for artwork in artworks:
            if artwork['template_id'] != template['id']:
                continue
            sku, source = artwork['sku'], artwork['path']
            folded = sku.casefold()
            if not sku or safe_name(sku) != sku or sku in ('.', '..'):
                raise ValueError(f'SKU 不能用于成品文件名：{sku!r}')
            if sku_spelling.setdefault(folded, sku) != sku:
                raise ValueError(f'SKU 大小写不一致：{sku_spelling[folded]}、{sku}')
            if source in products[index]:
                raise ValueError(f'同一模板的印花路径重复：{source}')
            product = products[index][source] = dict(folder=sku, files=[], number=len(rows) + 1)
            for field in ('artwork_id', 'variant_id'):
                if field in artwork:
                    product[field] = artwork[field]
            for scene in template['scenes']:
                if scene['mode'] == 'skip':
                    continue
                slot = scene['platform_slot']
                if (folded, slot) in positions:
                    raise ValueError(f'SKU {sku} 的图位 {slot} 重复：{source}')
                positions.add((folded, slot))
                if slot == 1:
                    main.add(folded)
                filename = f'{sku}_{slot:02d}.{file_format}'
                relative = f'{sku}/{filename}'
                if safe_name(filename) != filename or relative.casefold() in files:
                    raise ValueError(f'成品路径过长或重名：{relative}')
                files.add(relative.casefold())
                product['files'].append(filename)
                row = dict(template=index, template_id=template['id'], source=source,
                           scene_id=scene['id'], sku=sku, slot=slot, file=relative)
                for field in ('artwork_id', 'variant_id'):
                    if field in artwork:
                        row[field] = artwork[field]
                rows.append(row)
        if not products[index]:
            raise ValueError(f'模板 {template["id"]} 没有指定印花')
    if delivery and (missing := sku_spelling.keys() - main):
        raise ValueError(f'SKU {sku_spelling[min(missing)]} 缺少图位 1 主图')
    return products, rows


def checked_flat_naming(pattern, safe_name):
    if not isinstance(pattern, str) or not pattern or len(pattern) > 150:
        raise ValueError('图片命名规则不能为空或过长')
    try:
        for _, field, spec, conversion in Formatter().parse(pattern):
            if field is None:
                continue
            if field not in ('template', 'artwork', 'scene', 'index') or conversion:
                raise ValueError('命名变量无效')
            if spec and (field not in ('scene', 'index') or not re.fullmatch(r'0[1-6]d?', spec)):
                raise ValueError('补零位数无效')
        sample = pattern.format(template='模板', artwork='印花', scene=1, index=1)
        if safe_name(sample + '.jpg') != sample + '.jpg':
            raise ValueError('命名规则包含无效字符或名称过长')
    except ValueError as exc:
        raise ValueError('导出命名规则无效：' + str(exc)) from exc
    return pattern


def plan_flat_outputs(files, templates, settings, safe_name, source_root):
    from artwork_sources import source_key

    pattern = settings.get('flat_naming')
    names_in_batch = set()
    index = 0
    plans = []
    for template, scenes in templates:
        by_source = {}
        for path, _, _ in files:
            artwork = safe_name(path.stem)
            names = []
            for scene in scenes:
                index += 1
                stem = pattern.format(template=safe_name(template), artwork=artwork,
                                      scene=scene, index=index) if pattern else str(index)
                name = stem + '.' + settings['format']
                if not stem or safe_name(name) != name:
                    raise ValueError('导出名称过长或包含无效字符，请调整图片命名规则')
                if name.casefold() in names_in_batch:
                    raise ValueError(f'导出图片重名：{name}。可在规则中加入 {{index}} 或调整命名变量')
                names_in_batch.add(name.casefold())
                names.append(name)
            by_source[source_key(path, source_root)] = dict(folder='', files=names)
        plans.append(by_source)
    return plans


def checked_naming(value, safe_name):
    if not isinstance(value, dict):
        raise ValueError('导出命名规则无效')
    start = value.get('start', 1)
    if isinstance(start, bool) or not isinstance(start, int) or not 1 <= start <= 999999:
        raise ValueError('起始编号请填写 1–999999 的整数')
    result = dict(folder=value.get('folder', '{name}'), image=value.get('image', '{scene:02}'), start=start)
    for key, allowed in [('folder', {'name', 'index'}), ('image', {'name', 'index', 'scene', 'folder', 'template', 'artwork'})]:
        pattern = result[key]
        if not isinstance(pattern, str) or not pattern or len(pattern) > 150:
            raise ValueError('命名规则不能为空或过长')
        try:
            for literal, field, spec, conversion in Formatter().parse(pattern):
                if field is None: continue
                if field not in allowed or conversion or (spec and (field not in ('index', 'scene') or not re.fullmatch(r'0[1-6]d?', spec))):
                    raise ValueError('命名变量或补零位数无效')
            sample = pattern.format(name='印花', index=start, scene=1, folder='001', template='模板', artwork='印花')
            if safe_name(sample) != sample:
                raise ValueError('命名规则包含无效文件名字符或超出长度限制')
        except (ValueError, KeyError, IndexError) as exc:
            raise ValueError('导出命名规则无效：' + str(exc)) from exc
    return result


def plan_outputs(files, scenes, settings, safe_name, source_root=None, template_name='模板', *, index_offset=0):
    rules = checked_naming(settings['naming'], safe_name) if 'naming' in settings else dict(folder='{name}', image='{name}_{scene:02}', start=1)
    from artwork_sources import group_members, ROLES
    plans, folders, parents, products, members_cache = {}, set(), set(), {}, {}
    for offset, (path, _, _) in enumerate(files):
        role=None
        if 'input_layout' not in settings:
            if path.parent not in members_cache:
                try:members_cache[path.parent]=group_members(path.parent,allow_single=True)
                except ValueError:members_cache[path.parent]=None
            role=next((r for r,p in (members_cache[path.parent] or {}).items() if p==path),None)
        grouped=settings.get('input_layout')=='folders' and source_root is not None and path.parent!=Path(source_root)
        product_key=path.parent if grouped or role else path
        if product_key not in products:products[product_key]=len(products)
        values = dict(name=safe_name(('__'.join(path.parent.relative_to(source_root).parts) if grouped else path.parent.name) if grouped or role else path.stem), index=rules['start'] + index_offset + products[product_key])
        folder = rules['folder'].format(**values)
        image_values = dict(values, folder=folder, template=safe_name(template_name), artwork=safe_name(path.stem))
        names = [rules['image'].format(**image_values, scene=i) + '.' + settings['format'] for i in range(1, scenes + 1)]
        if safe_name(folder) != folder or ('naming' in settings and any(safe_name(name) != name for name in names)):
            raise ValueError('导出名称过长或包含无效字符，请缩短命名规则')
        folder = folder + '/' + safe_name(path.stem) if grouped else folder + '/' + ROLES[role] if role else folder
        folded = folder.casefold()
        components = folded.split('/')
        ancestors = ['/'.join(components[:i]) for i in range(1, len(components))]
        if folded in folders or folded in parents or any(parent in folders for parent in ancestors):
            raise ValueError('发现重名产品文件夹，请在规则中加入 {index:03} 或调整原图名称')
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError('导出图片重名，请在规则中加入 {scene:02}')
        folders.add(folded)
        parents.update(ancestors)
        from artwork_sources import source_key
        plans[source_key(path,source_root) if source_root else path.name] = dict(folder=folder, files=names)
    return plans

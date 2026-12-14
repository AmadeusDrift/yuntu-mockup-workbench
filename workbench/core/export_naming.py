"""Deterministic output names planned before concurrent rendering begins."""
import os
import re
from pathlib import Path
from string import Formatter


class NamingConflictError(ValueError):
    """Raised when output naming collides in strict mode (auto_dedupe disabled)."""
    def __init__(self, message, conflicts=None):
        super().__init__(message)
        self.conflicts = conflicts or []


def _path_key(path):
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _override_for(overrides, path, rel_key):
    if not overrides:
        return None
    val = overrides.get(_path_key(path))
    if val:
        return val
    if rel_key:
        val = overrides.get(rel_key)
        if val:
            return val
    return None


def _ancestors(folded_path):
    components = folded_path.split('/')
    return ['/'.join(components[:i]) for i in range(1, len(components))]


def _dedupe_segment(segment, number, safe_name):
    suffix = f'_{number}'
    max_prefix = max(1, 100 - len(suffix))
    prefix = segment[:max_prefix].rstrip(' .') or segment[:max_prefix]
    candidate = prefix + suffix
    if safe_name(candidate) != candidate:
        candidate = safe_name(candidate)
    return candidate


def _dedupe_folder(folder, number, safe_name):
    if '/' in folder:
        head, tail = folder.rsplit('/', 1)
        return head + '/' + _dedupe_segment(tail, number, safe_name)
    return _dedupe_segment(folder, number, safe_name)


def folder_rule_warning(folder_pattern, file_count):
    if file_count < 2 or not isinstance(folder_pattern, str):
        return ''
    try:
        has_var = any(field in ('name', 'index') for _, field, _, _ in Formatter().parse(folder_pattern))
    except ValueError:
        return ''
    if not has_var:
        return '规则未包含原图名或序号，开启自动补后缀将变为 名称 / 名称_2，或可加入 {name} / {index:03}'
    return ''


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


def plan_flat_outputs(files, templates, settings, safe_name, source_root, *, report=None):
    from artwork_sources import source_key

    pattern = settings.get('flat_naming')
    auto_dedupe = bool(settings.get('naming', {}).get('auto_dedupe', False))
    overrides = settings.get('name_overrides') or {}
    ext = '.' + settings['format']

    # Pass 1: compute all intended base image names so auto_dedupe never steals a non-colliding name.
    entries = []
    reserved = set()
    index = 0
    for t_idx, (template, scenes) in enumerate(templates):
        safe_tpl = safe_name(template)
        for path, _, _ in files:
            rel_key = source_key(path, source_root)
            override = _override_for(overrides, path, rel_key)
            artwork = override if override else safe_name(path.stem)
            for scene in scenes:
                index += 1
                stem = pattern.format(template=safe_tpl, artwork=artwork,
                                      scene=scene, index=index) if pattern else str(index)
                name = stem + ext
                if not stem or safe_name(name) != name:
                    raise ValueError('导出名称过长或包含无效字符，请调整图片命名规则')
                reserved.add(name.casefold())
                entries.append((t_idx, rel_key, path, stem, name))

    # Pass 2: assign final names and detect/resolve collisions.
    assigned = set()
    first_owner = {}
    conflict_sources = {}
    plans = [{} for _ in templates]
    auto_renamed = []
    for t_idx, rel_key, path, stem, name in entries:
        folded = name.casefold()
        if folded not in assigned:
            resolved_name = name
            first_owner[folded] = (rel_key, name)
        elif auto_dedupe:
            n = 2
            while True:
                cand_stem = _dedupe_segment(stem, n, safe_name)
                cand_name = cand_stem + ext
                if safe_name(cand_name) != cand_name:
                    max_base = max(1, 100 - len(ext) - len(f'_{n}'))
                    cand_stem = (stem[:max_base].rstrip(' .') or stem[:max_base]) + f'_{n}'
                    cand_name = cand_stem + ext
                cand_folded = cand_name.casefold()
                if cand_folded not in reserved and cand_folded not in assigned:
                    break
                n += 1
            resolved_name = cand_name
            auto_renamed.append(dict(
                path=str(path.resolve()),
                rel_path=rel_key,
                original_name=name,
                resolved_name=resolved_name,
            ))
        else:
            conflict_sources.setdefault(folded, [first_owner[folded][0]])
            if rel_key not in conflict_sources[folded]:
                conflict_sources[folded].append(rel_key)
            resolved_name = name
        assigned.add(resolved_name.casefold())
        plans[t_idx].setdefault(rel_key, dict(folder='', files=[]))['files'].append(resolved_name)

    if report is not None:
        report['flat_auto_renamed'] = auto_renamed
        report['flat_conflicts'] = conflict_sources

    if conflict_sources and not (report is not None and report.get('_no_raise')):
        sample_parts = []
        for folded, sources in list(conflict_sources.items())[:3]:
            display_name = first_owner[folded][1]
            sample_parts.append(f'{display_name}（{"、".join(sources[:3])}）')
        extra = f'等共 {len(conflict_sources)} 组' if len(conflict_sources) > 3 else ''
        raise NamingConflictError(
            f'导出图片重名：{"；".join(sample_parts)}{extra}。可开启“重名自动补后缀”、在规则中加入 {{index}} 或调整命名变量'
        )
    return plans


def checked_naming(value, safe_name):
    if not isinstance(value, dict):
        raise ValueError('导出命名规则无效')
    start = value.get('start', 1)
    if isinstance(start, bool) or not isinstance(start, int) or not 1 <= start <= 999999:
        raise ValueError('起始编号请填写 1–999999 的整数')
    result = dict(folder=value.get('folder', '{name}'), image=value.get('image', '{scene:02}'), start=start)
    if 'auto_dedupe' in value:
        if type(value['auto_dedupe']) is not bool:
            raise ValueError('重名自动补后缀设置无效')
        result['auto_dedupe'] = value['auto_dedupe']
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


def _classify_group(entries, rules, grouped, is_ancestor_clash):
    if any(e['override'] for e in entries):
        return 'override_collision', '手动改名冲突'
    if is_ancestor_clash:
        return 'ancestor_collision', '目录层级冲突'
    parents = {os.path.normcase(str(e['path'].parent)) for e in entries}
    stems = {e['path'].stem.casefold() for e in entries}
    if len(parents) == 1 and len(stems) == 1:
        return 'same_dir_multi_ext', '同目录同主名不同后缀'
    if not grouped:
        has_var = any(f in ('name', 'index') for _, f, _, _ in Formatter().parse(rules['folder']))
        if not has_var:
            return 'constant_rule', '命名规则未区分原图'
        if len(parents) > 1:
            return 'cross_subfolder', '跨子目录同名'
    elif len(parents) > 1:
        has_var = any(f in ('name', 'index') for _, f, _, _ in Formatter().parse(rules['folder']))
        if not has_var:
            return 'constant_rule', '命名规则未区分原图'
    return 'same_name', '输出重名'


def _format_conflict_item(entry):
    path = entry['path']
    return dict(
        path=str(path.resolve()),
        rel_path=entry['rel_key'],
        name=path.name,
        stem=path.stem,
        ext=path.suffix.lower(),
        size=entry['size'],
        base_output_name=entry['base_folder'],
        current_output_name=entry['resolved_folder'],
        editable_name=entry['resolved_folder'].rsplit('/', 1)[-1] if entry['grouped'] else entry['resolved_folder'],
        override_name=entry['override'] or '',
        excluded=False,
    )


def plan_outputs(files, scenes, settings, safe_name, source_root=None, template_name='模板', *, index_offset=0, report=None, context=None):
    rules = checked_naming(settings['naming'], safe_name) if 'naming' in settings else dict(folder='{name}', image='{name}_{scene:02}', start=1)
    auto_dedupe = bool(rules.get('auto_dedupe', False))
    overrides = settings.get('name_overrides') or {}
    from artwork_sources import group_members, ROLES, source_key

    # Pass 1: compute base target folders & reserve every file's intended base name.
    products, members_cache = {}, {}
    entries = []
    reserved_folders = set()
    reserved_parents = set()
    source_root_path = Path(source_root) if source_root is not None else None
    for path, size, _ in files:
        role = None
        if 'input_layout' not in settings:
            if path.parent not in members_cache:
                try:
                    members_cache[path.parent] = group_members(path.parent, allow_single=True)
                except ValueError:
                    members_cache[path.parent] = None
            role = next((r for r, p in (members_cache[path.parent] or {}).items() if p == path), None)
        grouped = settings.get('input_layout') == 'folders' and source_root_path is not None and path.parent != source_root_path
        product_key = path.parent if grouped or role else path
        if product_key not in products:
            products[product_key] = len(products)
        rel_key = source_key(path, source_root) if source_root else path.name
        override = _override_for(overrides, path, rel_key)
        base_name_val = safe_name(('__'.join(path.parent.relative_to(source_root_path).parts) if grouped else path.parent.name) if grouped or role else path.stem)
        values = dict(name=base_name_val, index=rules['start'] + index_offset + products[product_key])
        outer_folder = rules['folder'].format(**values)
        if override:
            if grouped:
                leaf = override
                base_folder = outer_folder + '/' + leaf
            elif role:
                outer_folder = override
                leaf = ROLES[role]
                base_folder = outer_folder + '/' + leaf
            else:
                outer_folder = override
                leaf = None
                base_folder = outer_folder
        else:
            if grouped:
                leaf = safe_name(path.stem)
                base_folder = outer_folder + '/' + leaf
            elif role:
                leaf = ROLES[role]
                base_folder = outer_folder + '/' + leaf
            else:
                leaf = None
                base_folder = outer_folder
        if safe_name(outer_folder) != outer_folder or (leaf is not None and safe_name(leaf) != leaf):
            raise ValueError('导出名称过长或包含无效字符，请缩短命名规则')
        folded = base_folder.casefold()
        reserved_folders.add(folded)
        reserved_parents.update(_ancestors(folded))
        entries.append(dict(
            path=path,
            size=size,
            rel_key=rel_key,
            role=role,
            grouped=grouped,
            values=values,
            outer_folder=outer_folder,
            base_folder=base_folder,
            resolved_folder=base_folder,
            override=override,
        ))

    # Pass 2: assign final folders deterministically without stealing non-colliding names.
    plans = {}
    assigned_folders = set()
    assigned_parents = set()
    owner_by_folder = {}
    owner_by_parent = {}
    conflict_groups_map = {}
    conflict_ancestor_flags = {}
    dedupe_groups_map = {}
    dedupe_ancestor_flags = {}
    auto_renamed = []

    for entry in entries:
        base_folder = entry['base_folder']
        folded = base_folder.casefold()
        ancestors = _ancestors(folded)
        direct_hit = folded in assigned_folders
        parent_hit = folded in assigned_parents
        ancestor_hit = next((p for p in ancestors if p in assigned_folders), None)
        collides = direct_hit or parent_hit or ancestor_hit is not None
        is_ancestor_clash = (not direct_hit) and (parent_hit or ancestor_hit is not None)

        if not collides:
            resolved_folder = base_folder
            owner_by_folder.setdefault(folded, entry)
            for anc in ancestors:
                owner_by_parent.setdefault(anc, entry)
        else:
            if direct_hit:
                anchor = owner_by_folder[folded]
                group_key = folded
            elif parent_hit:
                anchor = owner_by_parent[folded]
                group_key = anchor['base_folder'].casefold()
            else:
                anchor = owner_by_folder[ancestor_hit]
                group_key = ancestor_hit

            if auto_dedupe:
                n = 2
                while True:
                    cand = _dedupe_folder(base_folder, n, safe_name)
                    cand_folded = cand.casefold()
                    cand_anc = _ancestors(cand_folded)
                    if (cand_folded not in reserved_folders
                            and cand_folded not in reserved_parents
                            and cand_folded not in assigned_folders
                            and cand_folded not in assigned_parents
                            and not any(p in reserved_folders or p in assigned_folders for p in cand_anc)):
                        break
                    n += 1
                resolved_folder = cand
                group_list = dedupe_groups_map.setdefault(group_key, [anchor])
                group_list.append(entry)
                dedupe_ancestor_flags[group_key] = dedupe_ancestor_flags.get(group_key, False) or is_ancestor_clash
                auto_renamed.append(dict(
                    path=str(entry['path'].resolve()),
                    rel_path=entry['rel_key'],
                    name=entry['path'].name,
                    ext=entry['path'].suffix.lower(),
                    size=entry['size'],
                    original_name=base_folder,
                    resolved_name=resolved_folder,
                ))
            else:
                resolved_folder = base_folder
                group_list = conflict_groups_map.setdefault(group_key, [anchor])
                group_list.append(entry)
                conflict_ancestor_flags[group_key] = conflict_ancestor_flags.get(group_key, False) or is_ancestor_clash

        entry['resolved_folder'] = resolved_folder
        res_folded = resolved_folder.casefold()
        assigned_folders.add(res_folded)
        assigned_parents.update(_ancestors(res_folded))

        folder_var = resolved_folder.split('/')[0] if (entry['grouped'] or entry['role']) else resolved_folder
        image_values = dict(entry['values'], folder=folder_var, template=safe_name(template_name),
                            artwork=safe_name(entry['path'].stem))
        names = [rules['image'].format(**image_values, scene=i) + '.' + settings['format'] for i in range(1, scenes + 1)]
        if 'naming' in settings and any(safe_name(name) != name for name in names):
            raise ValueError('导出名称过长或包含无效字符，请缩短命名规则')
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError('导出图片重名，请在规则中加入 {scene:02}')
        plans[entry['rel_key']] = dict(folder=resolved_folder, files=names)

    def build_groups(group_map, ancestor_flags):
        groups = []
        for gkey, gentries in group_map.items():
            reason_code, reason_label = _classify_group(
                gentries, rules, any(e['grouped'] for e in gentries), ancestor_flags.get(gkey, False)
            )
            groups.append(dict(
                target_name=gentries[0]['base_folder'],
                reason_code=reason_code,
                reason_label=reason_label,
                items=[_format_conflict_item(e) for e in gentries],
            ))
        return groups

    conflict_groups = build_groups(conflict_groups_map, conflict_ancestor_flags)
    dedupe_groups = build_groups(dedupe_groups_map, dedupe_ancestor_flags)

    # Enrich flat auto_renamed with group reason tags.
    reason_by_path = {}
    for grp in dedupe_groups:
        for item in grp['items']:
            reason_by_path[item['path']] = (grp['reason_code'], grp['reason_label'])
    for item in auto_renamed:
        rc, rl = reason_by_path.get(item['path'], ('same_name', '输出重名'))
        item['reason_code'] = rc
        item['reason_label'] = rl

    suggest_grouped_layout = (
        settings.get('input_layout', 'flat') == 'flat'
        and any(
            len({os.path.normcase(str(e['path'].parent)) for e in gentries}) > 1
            for gentries in (*conflict_groups_map.values(), *dedupe_groups_map.values())
        )
    )

    if report is not None:
        report.update(dict(
            conflicts=conflict_groups,
            auto_renamed=auto_renamed,
            auto_renamed_groups=dedupe_groups,
            suggest_grouped_layout=suggest_grouped_layout,
            rule_warning=folder_rule_warning(rules['folder'], len(files)),
            occupied_names=sorted({e['resolved_folder'].casefold() for e in entries}),
            auto_dedupe=auto_dedupe,
        ))

    if conflict_groups and not (report is not None and report.get('_no_raise')):
        prefix = '发现重名产品文件夹 / 链接表 SKU' if context == 'cloud_flat' else '发现重名产品文件夹'
        snippets = []
        for grp in conflict_groups[:3]:
            rels = [item['rel_path'] for item in grp['items'][:3]]
            more = '等' if len(grp['items']) > 3 else ''
            snippets.append(f'「{grp["target_name"]}」（{"、".join(rels)}{more}）')
        suffix_count = f'等共 {len(conflict_groups)} 组' if len(conflict_groups) > 3 else ''
        detail = '；'.join(snippets) + suffix_count
        if all(grp['reason_code'] == 'same_dir_multi_ext' for grp in conflict_groups):
            message = (f'{prefix}（同目录存在同主名多后缀文件）：{detail}。'
                       '请开启“同名 PNG 优先”、开启“重名自动补后缀”，或跳过/重命名重复文件。')
        elif suggest_grouped_layout:
            message = (f'{prefix}：{detail}。'
                       '可开启“重名自动补后缀”、切换“按子文件夹分款”，或在规则中加入 {index:03}。')
        else:
            message = (f'{prefix}：{detail}。'
                       '可开启“重名自动补后缀”、在规则中加入 {index:03}，或调整原图名称。')
        raise NamingConflictError(message, conflicts=conflict_groups)

    return plans

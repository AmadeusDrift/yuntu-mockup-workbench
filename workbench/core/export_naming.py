"""Deterministic output names planned before concurrent rendering begins."""
import hashlib
import os
import re
from pathlib import Path
from string import Formatter

_INVALID_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_RESERVED_DEVICE_RE = re.compile(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', re.I)


class NamingConflictError(ValueError):
    """Raised when output naming collides in strict mode or manual override conflicts."""
    def __init__(self, message, conflicts=None):
        super().__init__(message)
        self.conflicts = conflicts or []


def _path_key(path):
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _normalize_overrides(raw_overrides):
    if not raw_overrides:
        return {}
    normalized = {}
    for k, v in raw_overrides.items():
        normalized[k] = v
        normalized[_path_key(k)] = v
    return normalized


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


def _utf16_len(value):
    return len(value.encode('utf-16-le')) // 2


def _truncate_utf16(value, max_units):
    if _utf16_len(value) <= max_units:
        return value
    out = []
    used = 0
    for ch in value:
        w = len(ch.encode('utf-16-le')) // 2
        if used + w > max_units:
            break
        out.append(ch)
        used += w
    return ''.join(out)


def cloud_sku_name(folder, *, sku_mode='dash', max_len=100):
    """Normalize a planned product folder into a safe cloud/NAS SKU within max_len UTF-16 units."""
    if sku_mode == 'dash':
        raw = folder.replace('/', '-')
    elif sku_mode == 'top':
        raw = folder.split('/')[0]
    else:
        return None
    if _utf16_len(raw) <= max_len:
        return raw
    digest = '_' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:6]
    max_prefix = max(1, max_len - _utf16_len(digest))
    prefix = _truncate_utf16(raw, max_prefix).rstrip(' .') or _truncate_utf16(raw, max_prefix)
    return prefix + digest


def _sku_for_folder(folder, sku_mode):
    return cloud_sku_name(folder, sku_mode=sku_mode, max_len=100)


def _dedupe_segment(segment, number, safe_name, *, max_len=100):
    suffix = f'_{number}'
    max_prefix = max(1, max_len - len(suffix))
    prefix = segment[:max_prefix].rstrip(' .') or segment[:max_prefix]
    candidate = prefix + suffix
    if safe_name(candidate) != candidate:
        candidate = safe_name(candidate)
    return candidate


def _dedupe_folder(folder, number, safe_name, *, dedupe_outer=False):
    if '/' in folder:
        if dedupe_outer:
            head, tail = folder.split('/', 1)
            return _dedupe_segment(head, number, safe_name) + '/' + tail
        head, tail = folder.rsplit('/', 1)
        return head + '/' + _dedupe_segment(tail, number, safe_name)
    return _dedupe_segment(folder, number, safe_name)


def _safe_flat_filename(stem, ext, safe_name):
    if not stem or _INVALID_CHARS_RE.search(stem) or stem.strip() != stem or _RESERVED_DEVICE_RE.match(stem):
        raise ValueError('导出名称过长或包含无效字符，请调整图片命名规则')
    name = stem + ext
    if len(name) > 100:
        digest = '_' + hashlib.sha256(stem.encode('utf-8')).hexdigest()[:6]
        max_prefix = max(1, 100 - len(ext) - len(digest))
        stem = (stem[:max_prefix].rstrip(' .') or stem[:max_prefix]) + digest
        name = stem + ext
    if safe_name(name) != name:
        raise ValueError('导出名称过长或包含无效字符，请调整图片命名规则')
    return stem, name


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
    pattern_fields = (
        {field for _, field, _, _ in Formatter().parse(pattern) if field is not None}
        if pattern else {'index'}
    )
    flat_distinguishes_artwork = ('artwork' in pattern_fields) or ('index' in pattern_fields)
    auto_dedupe = bool(settings.get('naming', {}).get('auto_dedupe', False))
    overrides = _normalize_overrides(settings.get('name_overrides'))
    ext = '.' + settings['format']

    # Pass 1: compute all intended base image names & separate normal vs overridden ownership.
    entries = []
    reserved = set()
    normal_reserved = set()
    normal_owner = {}
    index = 0
    for t_idx, (template, scenes) in enumerate(templates):
        safe_tpl = safe_name(template)
        for path, size, _ in files:
            rel_key = source_key(path, source_root)
            override = _override_for(overrides, path, rel_key)
            base_artwork = safe_name(path.stem)
            artwork = override if override else base_artwork
            for scene in scenes:
                index += 1
                raw_stem = pattern.format(template=safe_tpl, artwork=artwork,
                                          scene=scene, index=index) if pattern else str(index)
                stem, name = _safe_flat_filename(raw_stem, ext, safe_name)
                folded = name.casefold()
                reserved.add(folded)
                entry = dict(
                    t_idx=t_idx, rel_key=rel_key, path=path, size=size,
                    base_artwork=base_artwork, artwork=artwork, override=override,
                    stem=stem, name=name, resolved_name=name,
                )
                if not override:
                    normal_reserved.add(folded)
                    normal_owner.setdefault(folded, entry)
                entries.append(entry)

    # Pass 2: assign final names deterministically with O(N) cursors & manual-override protection.
    assigned_normal = set()
    assigned_override = set()
    assigned_all = set()
    first_normal_owner = {}
    first_override_owner = {}
    dedupe_cursors = {}
    conflict_groups_map = {}  # key -> dict(target_name, reason_code, reason_label, rule_level, resolution_hint, entries_by_rel)
    dedupe_groups_map = {}
    plans = [{} for _ in templates]
    auto_renamed = []
    rule_conflict_messages = []

    def add_group_member(gmap, gkey, target_name, reason_code, reason_label, members, *, rule_level=False, resolution_hint=''):
        grp = gmap.get(gkey)
        if grp is None:
            grp = dict(
                target_name=target_name,
                reason_code=reason_code,
                reason_label=reason_label,
                rule_level=rule_level,
                resolution_hint=resolution_hint,
                entries=[],
                seen_rels=set(),
            )
            gmap[gkey] = grp
        for m in members:
            if m['rel_key'] not in grp['seen_rels']:
                grp['seen_rels'].add(m['rel_key'])
                grp['entries'].append(m)

    max_suffix_tries = len(entries) + 1000
    for entry in entries:
        folded = entry['name'].casefold()
        rel_key = entry['rel_key']
        t_idx = entry['t_idx']
        is_override = bool(entry['override'])

        if is_override:
            # Manual override colliding with any innocent normal image or another override is ALWAYS a conflict.
            normal_hit = normal_owner.get(folded) if folded in normal_reserved else None
            override_hit = first_override_owner.get(folded) if folded in assigned_override else None
            if normal_hit is not None and normal_hit['rel_key'] != rel_key:
                if not flat_distinguishes_artwork:
                    rc = 'missing_artwork_var'
                    rl = '文件规则缺少 {artwork} 或 {index} 变量'
                    hint = '多图平铺输出请在文件命名规则中加入 {artwork} 或 {index}（当前规则无法区分不同印花，修改单图名无效）'
                    if auto_dedupe:
                        cursor_key = entry['stem'].casefold()
                        n = dedupe_cursors.get(cursor_key, 2)
                        cand_name = None
                        for _ in range(max_suffix_tries):
                            cand_stem = _dedupe_segment(entry['stem'], n, safe_name, max_len=100 - len(ext))
                            cand = cand_stem + ext
                            cand_folded = cand.casefold()
                            n += 1
                            if cand_folded not in reserved and cand_folded not in assigned_all:
                                cand_name = cand
                                break
                        dedupe_cursors[cursor_key] = n
                        if cand_name is None:
                            digest = hashlib.sha256(f'{entry["name"]}:{len(assigned_all)}'.encode('utf-8')).hexdigest()[:6]
                            cand_name = _dedupe_segment(entry['stem'], digest, safe_name, max_len=100 - len(ext)) + ext
                        resolved_name = cand_name
                        auto_renamed.append(dict(
                            path=str(entry['path'].resolve()),
                            rel_path=rel_key,
                            name=entry['path'].name,
                            ext=entry['path'].suffix.lower(),
                            size=entry['size'],
                            original_name=entry['name'],
                            resolved_name=resolved_name,
                            reason_code=rc,
                            reason_label=rl,
                        ))
                        add_group_member(dedupe_groups_map, ('rule', rc), pattern, rc, rl, [normal_hit, entry], rule_level=True, resolution_hint=hint)
                    else:
                        add_group_member(conflict_groups_map, ('rule', rc), pattern, rc, rl, [normal_hit, entry], rule_level=True, resolution_hint=hint)
                        if hint not in rule_conflict_messages:
                            rule_conflict_messages.append(hint)
                        resolved_name = entry['name']
                else:
                    gkey = ('override', entry['artwork'].casefold())
                    add_group_member(
                        conflict_groups_map, gkey, entry['artwork'],
                        'override_collision', '手动改名冲突', [normal_hit, entry],
                    )
                    resolved_name = entry['name']
            elif override_hit is not None and override_hit['rel_key'] != rel_key:
                if not flat_distinguishes_artwork:
                    rc = 'missing_artwork_var'
                    rl = '文件规则缺少 {artwork} 或 {index} 变量'
                    hint = '多图平铺输出请在文件命名规则中加入 {artwork} 或 {index}（当前规则无法区分不同印花，修改单图名无效）'
                    if auto_dedupe:
                        cursor_key = entry['stem'].casefold()
                        n = dedupe_cursors.get(cursor_key, 2)
                        cand_name = None
                        for _ in range(max_suffix_tries):
                            cand_stem = _dedupe_segment(entry['stem'], n, safe_name, max_len=100 - len(ext))
                            cand = cand_stem + ext
                            cand_folded = cand.casefold()
                            n += 1
                            if cand_folded not in reserved and cand_folded not in assigned_all:
                                cand_name = cand
                                break
                        dedupe_cursors[cursor_key] = n
                        if cand_name is None:
                            digest = hashlib.sha256(f'{entry["name"]}:{len(assigned_all)}'.encode('utf-8')).hexdigest()[:6]
                            cand_name = _dedupe_segment(entry['stem'], digest, safe_name, max_len=100 - len(ext)) + ext
                        resolved_name = cand_name
                        auto_renamed.append(dict(
                            path=str(entry['path'].resolve()),
                            rel_path=rel_key,
                            name=entry['path'].name,
                            ext=entry['path'].suffix.lower(),
                            size=entry['size'],
                            original_name=entry['name'],
                            resolved_name=resolved_name,
                            reason_code=rc,
                            reason_label=rl,
                        ))
                        add_group_member(dedupe_groups_map, ('rule', rc), pattern, rc, rl, [override_hit, entry], rule_level=True, resolution_hint=hint)
                    else:
                        add_group_member(conflict_groups_map, ('rule', rc), pattern, rc, rl, [override_hit, entry], rule_level=True, resolution_hint=hint)
                        if hint not in rule_conflict_messages:
                            rule_conflict_messages.append(hint)
                        resolved_name = entry['name']
                else:
                    gkey = ('override', entry['artwork'].casefold())
                    add_group_member(
                        conflict_groups_map, gkey, entry['artwork'],
                        'override_collision', '手动改名冲突', [override_hit, entry],
                    )
                    resolved_name = entry['name']
            elif override_hit is not None and override_hit['rel_key'] == rel_key:
                # Same overridden artwork colliding across multiple scenes/templates -> rule-level conflict!
                same_tpl = override_hit['t_idx'] == t_idx
                rc = 'missing_scene_var' if same_tpl else 'missing_template_var'
                rl = '文件规则缺少 {scene} 变量' if same_tpl else '文件规则缺少 {template} 变量'
                hint = ('多场景平铺输出请在文件命名规则中加入 {scene:02}（当前规则无法区分同一印花的多个场景）'
                        if same_tpl else '多模板平铺输出请在文件命名规则中加入 {template} 或 {index}')
                if auto_dedupe:
                    cursor_key = entry['stem'].casefold()
                    n = dedupe_cursors.get(cursor_key, 2)
                    cand_name = None
                    for _ in range(max_suffix_tries):
                        cand_stem = _dedupe_segment(entry['stem'], n, safe_name, max_len=100 - len(ext))
                        cand = cand_stem + ext
                        cand_folded = cand.casefold()
                        n += 1
                        if cand_folded not in reserved and cand_folded not in assigned_all:
                            cand_name = cand
                            break
                    dedupe_cursors[cursor_key] = n
                    if cand_name is None:
                        digest = hashlib.sha256(f'{entry["name"]}:{len(assigned_all)}'.encode('utf-8')).hexdigest()[:6]
                        cand_name = _dedupe_segment(entry['stem'], digest, safe_name, max_len=100 - len(ext)) + ext
                    resolved_name = cand_name
                    auto_renamed.append(dict(
                        path=str(entry['path'].resolve()),
                        rel_path=rel_key,
                        name=entry['path'].name,
                        ext=entry['path'].suffix.lower(),
                        size=entry['size'],
                        original_name=entry['name'],
                        resolved_name=resolved_name,
                        reason_code=rc,
                        reason_label=rl,
                    ))
                    add_group_member(dedupe_groups_map, ('rule', rc, rel_key), entry['artwork'], rc, rl, [override_hit, entry], rule_level=True, resolution_hint=hint)
                else:
                    resolved_name = entry['name']
                    add_group_member(conflict_groups_map, ('rule', rc, rel_key), entry['artwork'], rc, rl, [override_hit, entry], rule_level=True, resolution_hint=hint)
                    if hint not in rule_conflict_messages:
                        rule_conflict_messages.append(hint)
            else:
                resolved_name = entry['name']
                first_override_owner.setdefault(folded, entry)
                assigned_override.add(folded)
        else:
            if folded not in assigned_normal:
                resolved_name = entry['name']
                first_normal_owner[folded] = entry
                assigned_normal.add(folded)
            else:
                anchor = first_normal_owner[folded]
                same_source = anchor['rel_key'] == rel_key
                same_tpl = anchor['t_idx'] == t_idx
                if same_source:
                    is_rule_level = True
                    rc = 'missing_scene_var' if same_tpl else 'missing_template_var'
                    rl = '文件规则缺少 {scene} 变量' if same_tpl else '文件规则缺少 {template} 变量'
                    hint = ('多场景平铺输出请在文件命名规则中加入 {scene:02}（当前规则无法区分同一印花的多个场景）'
                            if same_tpl else '多模板平铺输出请在文件命名规则中加入 {template} 或 {index}')
                    gkey = ('rule', rc, rel_key)
                    target_name = anchor['artwork']
                elif not flat_distinguishes_artwork:
                    is_rule_level = True
                    rc = 'missing_artwork_var'
                    rl = '文件规则缺少 {artwork} 或 {index} 变量'
                    hint = '多图平铺输出请在文件命名规则中加入 {artwork} 或 {index}（当前规则无法区分不同印花，修改单图名无效）'
                    gkey = ('rule', rc)
                    target_name = pattern
                else:
                    is_rule_level = False
                    parents = {os.path.normcase(str(anchor['path'].parent)), os.path.normcase(str(entry['path'].parent))}
                    stems = {anchor['path'].stem.casefold(), entry['path'].stem.casefold()}
                    if len(parents) == 1 and len(stems) == 1:
                        rc, rl = 'same_dir_multi_ext', '同目录同主名不同后缀'
                    elif len(parents) > 1:
                        rc, rl = 'cross_subfolder', '跨子目录同名'
                    else:
                        rc, rl = 'same_name', '导出图片重名'
                    hint = ''
                    gkey = ('art', anchor['artwork'].casefold())
                    target_name = anchor['artwork']

                if auto_dedupe:
                    cursor_key = entry['stem'].casefold()
                    n = dedupe_cursors.get(cursor_key, 2)
                    cand_name = None
                    for _ in range(max_suffix_tries):
                        cand_stem = _dedupe_segment(entry['stem'], n, safe_name, max_len=100 - len(ext))
                        cand = cand_stem + ext
                        cand_folded = cand.casefold()
                        n += 1
                        if cand_folded not in reserved and cand_folded not in assigned_all:
                            cand_name = cand
                            break
                    dedupe_cursors[cursor_key] = n
                    if cand_name is None:
                        digest = hashlib.sha256(f'{entry["name"]}:{len(assigned_all)}'.encode('utf-8')).hexdigest()[:6]
                        cand_name = _dedupe_segment(entry['stem'], digest, safe_name, max_len=100 - len(ext)) + ext
                    resolved_name = cand_name
                    auto_renamed.append(dict(
                        path=str(entry['path'].resolve()),
                        rel_path=rel_key,
                        name=entry['path'].name,
                        ext=entry['path'].suffix.lower(),
                        size=entry['size'],
                        original_name=entry['name'],
                        resolved_name=resolved_name,
                        reason_code=rc,
                        reason_label=rl,
                    ))
                    add_group_member(dedupe_groups_map, gkey, target_name, rc, rl, [anchor, entry], rule_level=is_rule_level, resolution_hint=hint)
                else:
                    resolved_name = entry['name']
                    add_group_member(conflict_groups_map, gkey, target_name, rc, rl, [anchor, entry], rule_level=is_rule_level, resolution_hint=hint)
                    if is_rule_level and hint not in rule_conflict_messages:
                        rule_conflict_messages.append(hint)

        entry['resolved_name'] = resolved_name
        assigned_all.add(resolved_name.casefold())
        plans[t_idx].setdefault(rel_key, dict(folder='', files=[]))['files'].append(resolved_name)

    def materialize_flat_groups(gmap):
        groups = []
        for grp in gmap.values():
            items = []
            for e in grp['entries']:
                p = e['path']
                items.append(dict(
                    path=str(p.resolve()),
                    rel_path=e['rel_key'],
                    name=p.name,
                    stem=p.stem,
                    ext=p.suffix.lower(),
                    size=e['size'],
                    base_output_name=e['base_artwork'],
                    current_output_name=e['artwork'],
                    editable_name=e['artwork'],
                    sample_output=e['resolved_name'],
                    override_name=e['override'] or '',
                    excluded=False,
                ))
            groups.append(dict(
                target_name=grp['target_name'],
                reason_code=grp['reason_code'],
                reason_label=grp['reason_label'],
                rule_level=grp['rule_level'],
                resolution_hint=grp['resolution_hint'],
                items=items,
            ))
        return groups

    flat_conflict_groups = materialize_flat_groups(conflict_groups_map)
    flat_dedupe_groups = materialize_flat_groups(dedupe_groups_map)

    if report is not None:
        report['flat_auto_renamed'] = auto_renamed
        report['flat_auto_renamed_groups'] = flat_dedupe_groups
        report['flat_conflict_groups'] = flat_conflict_groups
        report['flat_occupied_artworks'] = sorted({e['artwork'].casefold() for e in entries})
        report['flat_conflicts'] = {
            grp['target_name']: [item['rel_path'] for item in grp['items']]
            for grp in flat_conflict_groups
        }

    if flat_conflict_groups and not (report is not None and report.get('_no_raise')):
        if rule_conflict_messages and all(grp['rule_level'] for grp in flat_conflict_groups):
            raise NamingConflictError('导出图片重名：' + '；'.join(rule_conflict_messages), conflicts=flat_conflict_groups)
        sample_parts = []
        for grp in flat_conflict_groups[:3]:
            rels = [item['rel_path'] for item in grp['items'][:3]]
            sample_parts.append(f'{grp["target_name"]}（{"、".join(rels)}）')
        extra = f'等共 {len(flat_conflict_groups)} 组' if len(flat_conflict_groups) > 3 else ''
        rule_tail = ('；' + '；'.join(rule_conflict_messages)) if rule_conflict_messages else ''
        raise NamingConflictError(
            f'导出图片重名：{"；".join(sample_parts)}{extra}{rule_tail}。可开启“重名自动补后缀”、在规则中加入 {{index}} 或调整命名变量',
            conflicts=flat_conflict_groups,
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


def _classify_group(entries, rules, grouped, is_ancestor_clash, is_sku_clash=False):
    if any(e['override'] for e in entries):
        return 'override_collision', '手动改名冲突'
    if is_sku_clash:
        return 'cloud_sku_collision', '云端 SKU 规范化重名'
    if is_ancestor_clash:
        return 'ancestor_collision', '目录层级冲突'
    parents = {os.path.normcase(str(e['path'].parent)) for e in entries}
    stems = {e['path'].stem.casefold() for e in entries}
    if len(parents) == 1 and len(stems) == 1:
        return 'same_dir_multi_ext', '同目录同主名不同后缀'
    has_var = any(f in ('name', 'index') for _, f, _, _ in Formatter().parse(rules['folder']))
    if not has_var:
        return 'constant_rule', '命名规则未区分原图'
    if not grouped and len(parents) > 1:
        return 'cross_subfolder', '跨子目录同名'
    return 'same_name', '输出重名'


def _format_conflict_item(entry):
    path = entry['path']
    return dict(
        path=entry.get('resolved_path') or str(path.resolve()),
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


def plan_outputs(files, scenes, settings, safe_name, source_root=None, template_name='模板', *, index_offset=0, report=None, context=None, sku_mode=None):
    rules = checked_naming(settings['naming'], safe_name) if 'naming' in settings else dict(folder='{name}', image='{name}_{scene:02}', start=1)
    auto_dedupe = bool(rules.get('auto_dedupe', False))
    overrides = _normalize_overrides(settings.get('name_overrides'))
    from artwork_sources import group_members, ROLES, source_key

    # Pass 1: compute base target folders & SKUs, separating innocent normal entries from manual overrides.
    products, members_cache = {}, {}
    entries = []
    reserved_folders = set()
    reserved_parents = set()
    reserved_skus = set()
    normal_folders = set()
    normal_parents = set()
    normal_skus = set()
    normal_owner_by_folder = {}
    normal_owner_by_parent = {}
    normal_owner_by_sku = {}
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
        ancs = _ancestors(folded)
        base_sku = _sku_for_folder(base_folder, sku_mode)
        sku_folded = base_sku.casefold() if base_sku else None
        entry = dict(
            path=path,
            resolved_path=os.path.abspath(str(path)),
            size=size,
            rel_key=rel_key,
            role=role,
            grouped=grouped,
            values=values,
            outer_folder=outer_folder,
            base_folder=base_folder,
            resolved_folder=base_folder,
            base_sku=base_sku,
            override=override,
        )
        reserved_folders.add(folded)
        reserved_parents.update(ancs)
        if sku_folded:
            reserved_skus.add(sku_folded)
        if not override:
            normal_folders.add(folded)
            normal_parents.update(ancs)
            normal_owner_by_folder.setdefault(folded, entry)
            for anc in ancs:
                normal_owner_by_parent.setdefault(anc, entry)
            if sku_folded:
                normal_skus.add(sku_folded)
                normal_owner_by_sku.setdefault(sku_folded, entry)
        entries.append(entry)

    # Pass 2: assign final folders deterministically without stealing innocent normal names,
    # with O(N) dedupe cursors and hard upper bounds (never infinite loop, never KeyError).
    plans = {}
    assigned_normal_folders = set()
    assigned_normal_parents = set()
    assigned_normal_skus = set()
    assigned_override_folders = set()
    assigned_override_parents = set()
    assigned_override_skus = set()
    assigned_all_folders = set()
    assigned_all_parents = set()
    assigned_all_skus = set()

    owner_by_folder = {}
    owner_by_parent = {}
    owner_by_sku = {}
    override_owner_by_folder = {}
    override_owner_by_parent = {}
    override_owner_by_sku = {}

    conflict_groups_map = {}
    conflict_ancestor_flags = {}
    conflict_sku_flags = {}
    dedupe_groups_map = {}
    dedupe_ancestor_flags = {}
    dedupe_sku_flags = {}
    dedupe_cursors = {}
    auto_renamed = []

    seen_group_ids = {}

    def append_unique(gmap, gkey, anchor, item):
        lst = gmap.setdefault(gkey, [])
        map_key = (id(gmap), gkey)
        seen_ids = seen_group_ids.setdefault(map_key, set())
        if anchor is not None and id(anchor) not in seen_ids:
            lst.append(anchor)
            seen_ids.add(id(anchor))
        if id(item) not in seen_ids:
            lst.append(item)
            seen_ids.add(id(item))

    max_suffix_tries = len(entries) + 1000
    for entry in entries:
        base_folder = entry['base_folder']
        folded = base_folder.casefold()
        ancestors = _ancestors(folded)
        base_sku = entry['base_sku']
        sku_folded = base_sku.casefold() if base_sku else None
        is_override = bool(entry['override'])

        if is_override:
            # Manual override MUST NOT hijack any normal image's name/ancestor/SKU or collide with another override.
            norm_direct = folded in normal_folders
            norm_parent = folded in normal_parents
            norm_anc = next((p for p in ancestors if p in normal_folders), None)
            norm_sku = bool(sku_folded and sku_folded in normal_skus)

            ovr_direct = folded in assigned_override_folders
            ovr_parent = folded in assigned_override_parents
            ovr_anc = next((p for p in ancestors if p in assigned_override_folders), None)
            ovr_sku = bool(sku_folded and sku_folded in assigned_override_skus)

            if norm_direct or norm_parent or norm_anc is not None or norm_sku:
                anchor = (normal_owner_by_folder.get(folded)
                          or normal_owner_by_parent.get(folded)
                          or (normal_owner_by_folder.get(norm_anc) if norm_anc else None)
                          or (normal_owner_by_sku.get(sku_folded) if norm_sku else None))
                gkey = ('override', anchor['base_folder'].casefold() if anchor else folded)
                append_unique(conflict_groups_map, gkey, anchor, entry)
                conflict_ancestor_flags[gkey] = conflict_ancestor_flags.get(gkey, False) or bool(norm_parent or norm_anc)
                conflict_sku_flags[gkey] = conflict_sku_flags.get(gkey, False) or bool(norm_sku and not norm_direct)
                resolved_folder = base_folder
            elif ovr_direct or ovr_parent or ovr_anc is not None or ovr_sku:
                anchor = (override_owner_by_folder.get(folded)
                          or override_owner_by_parent.get(folded)
                          or (override_owner_by_folder.get(ovr_anc) if ovr_anc else None)
                          or (override_owner_by_sku.get(sku_folded) if ovr_sku else None))
                gkey = ('override', anchor['base_folder'].casefold() if anchor else folded)
                append_unique(conflict_groups_map, gkey, anchor, entry)
                conflict_ancestor_flags[gkey] = conflict_ancestor_flags.get(gkey, False) or bool(ovr_parent or ovr_anc)
                conflict_sku_flags[gkey] = conflict_sku_flags.get(gkey, False) or bool(ovr_sku and not ovr_direct)
                resolved_folder = base_folder
            else:
                resolved_folder = base_folder
                override_owner_by_folder.setdefault(folded, entry)
                for anc in ancestors:
                    override_owner_by_parent.setdefault(anc, entry)
                if sku_folded:
                    override_owner_by_sku.setdefault(sku_folded, entry)
                assigned_override_folders.add(folded)
                assigned_override_parents.update(ancestors)
                if sku_folded:
                    assigned_override_skus.add(sku_folded)
        else:
            direct_hit = folded in assigned_normal_folders
            parent_hit = folded in assigned_normal_parents
            ancestor_hit = next((p for p in ancestors if p in assigned_normal_folders), None)
            sku_hit = bool(sku_folded and sku_folded in assigned_normal_skus)
            collides = direct_hit or parent_hit or ancestor_hit is not None or sku_hit
            is_ancestor_clash = (not direct_hit) and (parent_hit or ancestor_hit is not None)
            is_sku_clash = (not direct_hit) and (not is_ancestor_clash) and sku_hit

            if not collides:
                resolved_folder = base_folder
                owner_by_folder.setdefault(folded, entry)
                for anc in ancestors:
                    owner_by_parent.setdefault(anc, entry)
                if sku_folded:
                    owner_by_sku.setdefault(sku_folded, entry)
            else:
                if direct_hit:
                    anchor = owner_by_folder.get(folded) or owner_by_parent.get(folded)
                    group_key = anchor['base_folder'].casefold() if anchor else folded
                elif parent_hit:
                    anchor = owner_by_parent.get(folded) or owner_by_folder.get(folded)
                    group_key = anchor['base_folder'].casefold() if anchor else folded
                elif ancestor_hit is not None:
                    anchor = owner_by_folder.get(ancestor_hit) or owner_by_parent.get(ancestor_hit)
                    group_key = anchor['base_folder'].casefold() if anchor else ancestor_hit
                else:
                    anchor = owner_by_sku.get(sku_folded)
                    group_key = ('sku', sku_folded)

                if auto_dedupe:
                    # If an ancestor directory itself is blocked as a file/folder leaf, dedupe the outer segment!
                    dedupe_outer = ('/' in base_folder) and any(
                        p in reserved_folders or p in assigned_all_folders for p in ancestors
                    )
                    cursor_key = (dedupe_outer, folded)
                    n = dedupe_cursors.get(cursor_key, 2)
                    cand = None
                    for _ in range(max_suffix_tries):
                        trial = _dedupe_folder(base_folder, n, safe_name, dedupe_outer=dedupe_outer)
                        t_folded = trial.casefold()
                        t_anc = _ancestors(t_folded)
                        t_sku = _sku_for_folder(trial, sku_mode)
                        t_sku_folded = t_sku.casefold() if t_sku else None
                        n += 1
                        if (t_folded not in reserved_folders
                                and t_folded not in reserved_parents
                                and t_folded not in assigned_all_folders
                                and t_folded not in assigned_all_parents
                                and not any(p in reserved_folders or p in assigned_all_folders for p in t_anc)
                                and (not t_sku_folded or (t_sku_folded not in reserved_skus and t_sku_folded not in assigned_all_skus))):
                            cand = trial
                            break
                    dedupe_cursors[cursor_key] = n
                    if cand is None:
                        digest = hashlib.sha256(f'{base_folder}:{len(assigned_all_folders)}'.encode('utf-8')).hexdigest()[:6]
                        cand = _dedupe_folder(base_folder, digest, safe_name, dedupe_outer=dedupe_outer)
                    resolved_folder = cand
                    append_unique(dedupe_groups_map, group_key, anchor, entry)
                    dedupe_ancestor_flags[group_key] = dedupe_ancestor_flags.get(group_key, False) or is_ancestor_clash
                    dedupe_sku_flags[group_key] = dedupe_sku_flags.get(group_key, False) or is_sku_clash
                    auto_renamed.append(dict(
                        path=entry['resolved_path'],
                        rel_path=entry['rel_key'],
                        name=entry['path'].name,
                        ext=entry['path'].suffix.lower(),
                        size=entry['size'],
                        original_name=base_folder,
                        resolved_name=resolved_folder,
                    ))
                else:
                    resolved_folder = base_folder
                    # Keep owner maps populated even on collision so 3rd+ items never KeyError.
                    owner_by_folder.setdefault(folded, anchor or entry)
                    if sku_folded:
                        owner_by_sku.setdefault(sku_folded, anchor or entry)
                    append_unique(conflict_groups_map, group_key, anchor, entry)
                    conflict_ancestor_flags[group_key] = conflict_ancestor_flags.get(group_key, False) or is_ancestor_clash
                    conflict_sku_flags[group_key] = conflict_sku_flags.get(group_key, False) or is_sku_clash

            res_folded_n = resolved_folder.casefold()
            res_sku_n = _sku_for_folder(resolved_folder, sku_mode)
            assigned_normal_folders.add(res_folded_n)
            assigned_normal_parents.update(_ancestors(res_folded_n))
            if res_sku_n:
                assigned_normal_skus.add(res_sku_n.casefold())

        entry['resolved_folder'] = resolved_folder
        res_folded = resolved_folder.casefold()
        res_sku = _sku_for_folder(resolved_folder, sku_mode)
        assigned_all_folders.add(res_folded)
        assigned_all_parents.update(_ancestors(res_folded))
        if res_sku:
            assigned_all_skus.add(res_sku.casefold())

        folder_var = resolved_folder.split('/')[0] if (entry['grouped'] or entry['role']) else resolved_folder
        image_values = dict(entry['values'], folder=folder_var, template=safe_name(template_name),
                            artwork=safe_name(entry['path'].stem))
        names = [rules['image'].format(**image_values, scene=i) + '.' + settings['format'] for i in range(1, scenes + 1)]
        if 'naming' in settings and any(safe_name(name) != name for name in names):
            raise ValueError('导出名称过长或包含无效字符，请缩短命名规则')
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError('导出图片重名，请在规则中加入 {scene:02}')
        plans[entry['rel_key']] = dict(folder=resolved_folder, files=names)

    def build_groups(group_map, ancestor_flags, sku_flags):
        groups = []
        for gkey, gentries in group_map.items():
            reason_code, reason_label = _classify_group(
                gentries, rules, any(e['grouped'] for e in gentries),
                ancestor_flags.get(gkey, False), sku_flags.get(gkey, False),
            )
            target_label = (
                _sku_for_folder(gentries[0]['base_folder'], sku_mode)
                if reason_code == 'cloud_sku_collision' and sku_mode
                else gentries[0]['base_folder']
            )
            groups.append(dict(
                target_name=target_label,
                reason_code=reason_code,
                reason_label=reason_label,
                rule_level=False,
                resolution_hint='',
                items=[_format_conflict_item(e) for e in gentries],
            ))
        return groups

    conflict_groups = build_groups(conflict_groups_map, conflict_ancestor_flags, conflict_sku_flags)
    dedupe_groups = build_groups(dedupe_groups_map, dedupe_ancestor_flags, dedupe_sku_flags)

    # Enrich flat auto_renamed with group reason tags.
    reason_by_path = {}
    for grp in dedupe_groups:
        for item in grp['items']:
            reason_by_path[item['path']] = (grp['reason_code'], grp['reason_label'])
    for item in auto_renamed:
        rc, rl = reason_by_path.get(item['path'], ('same_name', '输出重名'))
        item['reason_code'] = rc
        item['reason_label'] = rl

    folder_uses_name = any(field == 'name' for _, field, _, _ in Formatter().parse(rules['folder']))
    suggest_grouped_layout = (
        settings.get('input_layout', 'flat') == 'flat'
        and folder_uses_name
        and any(
            len({os.path.normcase(str(e['path'].parent)) for e in gentries}) > 1
            for gentries in (*conflict_groups_map.values(), *dedupe_groups_map.values())
        )
    )

    if report is not None:
        occupied_names = sorted({e['resolved_folder'].casefold() for e in entries})
        occupied_skus = sorted({
            _sku_for_folder(e['resolved_folder'], sku_mode).casefold()
            for e in entries
            if _sku_for_folder(e['resolved_folder'], sku_mode)
        }) if sku_mode else []
        report.update(dict(
            conflicts=conflict_groups,
            auto_renamed=auto_renamed,
            auto_renamed_groups=dedupe_groups,
            suggest_grouped_layout=suggest_grouped_layout,
            rule_warning=folder_rule_warning(rules['folder'], len(files)),
            occupied_names=occupied_names,
            occupied_skus=occupied_skus,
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
        elif all(grp['reason_code'] == 'cloud_sku_collision' for grp in conflict_groups):
            message = (f'{prefix}（云端 SKU 规范化重名）：{detail}。'
                       '可开启“重名自动补后缀”，或跳过/临时改名重复项。')
        elif all(grp['reason_code'] == 'override_collision' for grp in conflict_groups):
            message = f'{prefix}（手动改名与其他图片冲突）：{detail}。请更换其他名称。'
        elif suggest_grouped_layout:
            message = (f'{prefix}：{detail}。'
                       '可开启“重名自动补后缀”、切换“按子文件夹分款”，或在规则中加入 {index:03}。')
        else:
            message = (f'{prefix}：{detail}。'
                       '可开启“重名自动补后缀”、在规则中加入 {index:03}，或调整原图名称。')
        raise NamingConflictError(message, conflicts=conflict_groups)

    return plans

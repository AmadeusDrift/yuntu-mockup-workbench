"""Per-source placement and explicit export selection, shared by preview/batch."""
import math
import os
from pathlib import Path
from accessory import OPTION_KEYS as QUALITY_FIELDS, checked_option
from artwork_sources import fast_resolved_str


def path_key(path):
    return os.path.normcase(fast_resolved_str(path))


def checked_paths(paths, label):
    if not isinstance(paths, list) or len(paths) > 10000 or any(
            not isinstance(path, str) or not path or len(path) > 4096 for path in paths):
        raise ValueError(label + '列表无效')
    return paths


def checked(settings):
    result = dict(settings)
    if '_source_scenes' in result:
        raise ValueError('印花构图设置无效')
    if result.get('export_scope', 'all') not in ('all', 'selected'):
        raise ValueError('套图范围无效')
    checked_paths(result.get('selected_artworks', []), '选中印花')
    checked_paths(result.get('skipped_artworks', []), '跳过印花')
    if 'restored_duplicate_artworks' in result:
        checked_paths(result['restored_duplicate_artworks'], '恢复副本印花')
    if 'name_overrides' in result:
        overrides = result['name_overrides']
        if not isinstance(overrides, dict) or len(overrides) > 10000:
            raise ValueError('临时命名覆盖设置无效')
        normalized_overrides = {}
        for path, name in overrides.items():
            if not isinstance(path, str) or not path or len(path) > 4096:
                raise ValueError('临时命名覆盖路径无效')
            if not isinstance(name, str) or not name.strip() or len(name) > 100:
                raise ValueError('临时输出名称不能为空或超过 100 个字符')
            normalized_overrides[path_key(path)] = name.strip()
        result['name_overrides'] = normalized_overrides
    if 'artwork_page_size' in result and (type(result['artwork_page_size']) is not int
                                         or not 1 <= result['artwork_page_size'] <= 100):
        raise ValueError('每页数量应为 1 到 100 的整数')
    for field in ('artwork_placements', 'artwork_scene_placements'):
        if field not in result:
            continue
        rows = result[field]
        if not isinstance(rows, dict) or len(rows) > 10000:
            raise ValueError('单独印花设置无效')
        normalized = {}
        count = 0
        for path, values in rows.items():
            if not isinstance(path, str) or not path or len(path) > 4096 or not isinstance(values, dict):
                raise ValueError('单独印花设置无效')
            if field == 'artwork_placements':
                normalized[path_key(path)] = checked_overrides(values)
                continue
            count += len(values)
            if count > 50000 or any(not isinstance(key, str) or not key or len(key) > 256 for key in values):
                raise ValueError('印花场景设置无效或超出数量上限')
            normalized[path_key(path)] = {key: checked_overrides(fields) for key, fields in values.items()}
        result[field] = normalized
    for key in QUALITY_FIELDS.intersection(result):
        result[key] = checked_option(key, result[key])
    return result


def checked_overrides(values):
    if not isinstance(values, dict):
        raise ValueError('单独印花设置无效')
    output = {}
    for key, value in values.items():
        if key in QUALITY_FIELDS:
            output[key] = checked_option(key, value)
        else:
            if key not in ('scale', 'offset_x', 'offset_y') or type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError('单独印花位置设置无效')
            low, high = (10, 300) if key == 'scale' else (-100, 100)
            if not low <= value <= high:
                raise ValueError('单独印花位置超出范围')
            output[key] = value
    return output


def for_source(settings, source):
    result = dict(settings)
    if 'artwork_placements' in result or 'artwork_scene_placements' in result:
        key = path_key(source)
        result.update(result.pop('artwork_placements', {}).get(key, {}))
        # Batch workers copy inputs to a staging directory. Resolve the real
        # source once so a subsequent render of that copy keeps the same rules.
        result['_source_scenes'] = result.pop('artwork_scene_placements', {}).get(key, {})
    return result


def for_scene(settings, scene):
    rules = settings.get('_source_scenes', {}).get(scene.get('quality_key'))
    return {**settings, **rules} if rules else settings


def select_paths(paths, settings):
    paths = list(paths)
    skipped = {path_key(path) for path in settings.get('skipped_artworks', [])}
    if settings.get('export_scope','all') == 'all':
        return [path for path in paths if path_key(path) not in skipped] if skipped else paths
    wanted = {path_key(p) for p in settings.get('selected_artworks', [])}
    if not wanted:
        raise ValueError('请选择至少一张需要套图的印花，或切换为全部印花')
    wanted -= skipped
    keyed = [(p, path_key(p)) for p in paths]
    available = {k for _, k in keyed}
    if not wanted <= available:
        raise ValueError('部分选中印花不在当前文件夹中、已被排除或已移动，请重新勾选')
    return [p for p, k in keyed if k in wanted]

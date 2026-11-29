"""Per-source placement and explicit export selection, shared by preview/batch."""
import math
import os
from pathlib import Path


def path_key(path):
    return os.path.normcase(str(Path(path).resolve()))


def checked_paths(paths, label):
    if not isinstance(paths, list) or len(paths) > 10000 or any(
            not isinstance(path, str) or not path or len(path) > 4096 for path in paths):
        raise ValueError(label + '列表无效')
    return paths


def checked(settings):
    result = dict(settings)
    if result.get('export_scope', 'all') not in ('all', 'selected'):
        raise ValueError('套图范围无效')
    checked_paths(result.get('selected_artworks', []), '选中印花')
    checked_paths(result.get('skipped_artworks', []), '跳过印花')
    if 'artwork_page_size' in result and (type(result['artwork_page_size']) is not int
                                         or not 1 <= result['artwork_page_size'] <= 100):
        raise ValueError('每页数量应为 1 到 100 的整数')
    overrides = result.get('artwork_placements', {})
    if not isinstance(overrides, dict) or len(overrides)>10000:
        raise ValueError('单独印花位置设置无效')
    normalized = {}
    for path, values in overrides.items():
        if not isinstance(path, str) or not path or len(path)>4096 or not isinstance(values, dict):
            raise ValueError('单独印花位置设置无效')
        for key, value in values.items():
            if key not in ('scale', 'offset_x', 'offset_y') or isinstance(value, bool) or not isinstance(value, (int,float)) or not math.isfinite(value):
                raise ValueError('单独印花位置设置无效')
            low, high = (10, 300) if key == 'scale' else (-100,100)
            if not low <= value <= high:
                raise ValueError('单独印花位置超出范围')
        normalized[path_key(path)] = dict(values)
    if 'artwork_placements' in result: result['artwork_placements'] = normalized
    return result


def for_source(settings, source):
    result = dict(settings)
    result.update(settings.get('artwork_placements', {}).get(path_key(source), {}))
    return result


def select_paths(paths, settings):
    paths = list(paths)
    skipped = {path_key(path) for path in settings.get('skipped_artworks', [])}
    if settings.get('export_scope','all') == 'all':
        return [path for path in paths if path_key(path) not in skipped] if skipped else paths
    wanted = {path_key(p) for p in settings.get('selected_artworks', [])}
    if not wanted:
        raise ValueError('请选择至少一张需要套图的印花，或切换为全部印花')
    wanted -= skipped
    available = {path_key(p) for p in paths}
    if not wanted <= available:
        raise ValueError('部分选中印花不在当前文件夹中、已被排除或已移动，请重新勾选')
    return [p for p in paths if path_key(p) in wanted]

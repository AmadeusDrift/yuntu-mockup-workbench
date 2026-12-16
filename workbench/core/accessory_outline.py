"""Transparent exterior acrylic edges using the artwork's exact Euclidean distance field."""
import math

import numpy as np
from PIL import Image

_FAST_SHIFT_REACH_LIMIT = 180
_TILE_HEIGHT = 32
_TILE_WIDTH = 128


def filled_silhouette(mask):
    """Fill enclosed holes, keeping every notch connected to the exterior open."""
    exterior = np.pad(~mask, 1, constant_values=True)
    rows = [bytearray(row) for row in exterior.astype(np.uint8)]
    height, width = exterior.shape
    pending = [(0, 0)]
    while pending:
        y, x = pending.pop()
        row = rows[y]
        if row[x] != 1:
            continue
        left = row.rfind(b'\0', 0, x + 1) + 1
        right = row.find(b'\0', x)
        if right == -1:
            right = width
        row[left:right] = bytes(right - left)
        exterior[y, left:right] = False
        for neighbor in (y - 1, y + 1):
            if not 0 <= neighbor < height:
                continue
            adjacent = rows[neighbor]
            start = left
            while start < right:
                seed = adjacent.find(b'\1', start, right)
                if seed == -1:
                    break
                pending.append((neighbor, seed))
                end = adjacent.find(b'\0', seed, right)
                if end == -1:
                    break
                start = end + 1
    return mask | exterior[1:-1, 1:-1]


def _vertical_distances(cost):
    """Squared Euclidean transform of horizontal squared distances, by column."""
    height, width = cost.shape
    columns = np.arange(width)
    # The lower envelope of parabolas stores one row and its start per interval.
    centers = np.zeros((height, width), dtype=np.int32)
    starts = np.full((height, width), -np.inf, dtype=np.float64)
    last = np.zeros(width, dtype=np.int32)
    for y in range(1, height):
        active = columns
        while active.size:
            previous = centers[last[active], active]
            crossing = ((cost[y, active] - cost[previous, active]) / (2 * (y - previous))
                        + (y + previous) * 0.5)
            keep = crossing > starts[last[active], active]
            accepted = active[keep]
            last[accepted] += 1
            centers[last[accepted], accepted] = y
            starts[last[accepted], accepted] = crossing[keep]
            active = active[~keep]
            last[active] -= 1
    interval = np.zeros(width, dtype=np.int32)
    result = np.empty_like(cost)
    for y in range(height):
        while True:
            step = (interval < last) & (starts[np.minimum(interval + 1, height - 1), columns] < y)
            if not step.any():
                break
            interval[step] += 1
        source = centers[interval, columns]
        result[y] = (y - source)**2 + cost[source, columns]
    return result


def _horizontal_squared_distances(mask, reach, *, row_start=0, row_end=None):
    """Exact bounded horizontal squared distances in cache-friendly row strips."""
    height, width = mask.shape
    cap = reach * reach
    if row_end is None:
        row_end = height
    if row_start == 0 and row_end == height:
        horizontal = np.empty((height, width), dtype=np.int32)
    else:
        horizontal = np.full((height, width), cap, dtype=np.int32)
    x = np.arange(width, dtype=np.int32)[None, :]
    for start in range(row_start, row_end, 256):
        end = min(row_end, start + 256)
        strip = mask[start:end]
        left = x - np.maximum.accumulate(np.where(strip, x, -reach), axis=1)
        right = np.minimum.accumulate(np.where(strip, x, width + reach)[:, ::-1], axis=1)[:, ::-1] - x
        np.minimum(left, right, out=left)
        np.minimum(left, reach, out=left)
        np.multiply(left, left, out=left)
        horizontal[start:end] = left
    return horizontal


def _vertical_tile_squared(cost, row_has, y0, y1, reach, cap, scratch):
    """Exact bounded vertical squared distances for rows [y0:y1] of a column strip."""
    height = cost.shape[0]
    out_h = y1 - y0
    if reach <= _FAST_SHIFT_REACH_LIMIT:
        squared = cost[y0:y1].copy()
        lim = min(reach, height)
        for dy in range(1, lim):
            d2 = dy * dy
            if y1 > dy:
                src_t = max(0, y0 - dy)
                src_b = y1 - dy
                if row_has[src_t:src_b].any():
                    dst_t = src_t + dy - y0
                    buf = scratch[dst_t:out_h]
                    np.add(cost[src_t:src_b], d2, out=buf)
                    np.minimum(squared[dst_t:out_h], buf, out=squared[dst_t:out_h])
            if y0 + dy < height:
                src_t = y0 + dy
                src_b = min(height, y1 + dy)
                if row_has[src_t:src_b].any():
                    dst_b = src_b - dy - y0
                    buf = scratch[0:dst_b]
                    np.add(cost[src_t:src_b], d2, out=buf)
                    np.minimum(squared[0:dst_b], buf, out=squared[0:dst_b])
        np.minimum(squared, cap, out=squared)
        return squared
    win_t = max(0, y0 - reach)
    win_b = min(height, y1 + reach)
    full = _vertical_distances(cost[win_t:win_b])
    return np.minimum(full[y0 - win_t:y1 - win_t], cap)


def _distance_tiles(mask, reach):
    """Exact bounded Euclidean distance in strips, with bounded working memory."""
    height, width = mask.shape
    cap = reach**2
    horizontal = _horizontal_squared_distances(mask, reach)
    for left in range(0, width, 512):
        right = min(width, left + 512)
        # One neighboring column supplies the bevel normal on either strip edge.
        start, end = max(0, left - 1), min(width, right + 1)
        cost = horizontal[:, start:end]
        if reach <= _FAST_SHIFT_REACH_LIMIT:
            squared = cost.copy()
            tmp = np.empty_like(cost)
            for dy in range(1, min(reach, height)):
                d2 = dy * dy
                np.add(cost[:-dy], d2, out=tmp[dy:])
                np.minimum(squared[dy:], tmp[dy:], out=squared[dy:])
                np.add(cost[dy:], d2, out=tmp[:-dy])
                np.minimum(squared[:-dy], tmp[:-dy], out=squared[:-dy])
        else:
            squared = _vertical_distances(cost)
        distance = np.sqrt(np.minimum(squared, cap), dtype=np.float32)
        yield left, right, left - start, distance


def checked_width(value):
    if type(value) not in (int, float) or not 0.3 <= value <= 8:
        raise ValueError('亚克力边宽请输入 0.3～8 的数字，单位为图案最长边的百分比')
    return round(value, 2)


def apply_acrylic(image, width, *, source_transparent=False):
    width = checked_width(width)
    if max(image.size) > 8192 or image.width * image.height > 32_000_000:
        raise ValueError('亚克力描边支持最长边 8192 像素、面积 3200 万像素以内的印花')
    artwork = image if image.mode == 'RGBA' else image.convert('RGBA')
    alpha = artwork.getchannel('A')
    if alpha.getextrema()[0] == 255 and not source_transparent:
        raise ValueError('亚克力描边需要透明背景，请选择已抠图的印花')
    visible = alpha.point([0] * 16 + [255] * 240)
    box = visible.getbbox()
    if box is None:
        raise ValueError('印花没有可见主体，无法生成亚克力边')
    left, top, right, bottom = box
    radius = max(0.75, max(right-left, bottom-top) * width / 100)
    pad = math.ceil(radius) + 2
    mask = np.pad(np.asarray(visible.crop(box)) != 0, pad)
    shape = filled_silhouette(mask)
    height, width_px = shape.shape
    reach = pad + 1
    cap = reach * reach
    horizontal = _horizontal_squared_distances(shape, reach, row_start=pad, row_end=height - pad)

    # A neutral clear plate under the print. Antialias the circular exterior and
    # light the bevel from the upper left, preserving enclosed holes as clear glass.
    bevel = min(4.5, max(1.0, radius * .32))
    outer_lim = radius + 1.0
    inner_lim = radius + 0.5 - bevel
    outer_sq = outer_lim * outer_lim
    inner_sq = max(0.0, inner_lim) ** 2

    rgba_full = np.zeros((height, width_px, 4), dtype=np.uint8)
    for tx in range(0, width_px, _TILE_WIDTH):
        tx1 = min(width_px, tx + _TILE_WIDTH)
        wx0 = max(0, tx - 1)
        wx1 = min(width_px, tx1 + 1)
        col_cost = horizontal[:, wx0:wx1]
        col_has = (col_cost < cap).any(axis=1)
        if not col_has.any():
            continue
        scratch = np.empty((_TILE_HEIGHT + 2, wx1 - wx0), dtype=np.int32)
        for ty in range(0, height, _TILE_HEIGHT):
            ty1 = min(height, ty + _TILE_HEIGHT)
            if inner_lim > 0 and shape[ty:ty1, tx:tx1].all():
                rgba_full[ty:ty1, tx:tx1] = (235, 244, 247, 45)
                continue
            wy0 = max(0, ty - 1)
            wy1 = min(height, ty1 + 1)
            src_y0 = max(0, wy0 - reach + 1)
            src_y1 = min(height, wy1 + reach - 1)
            if not col_has[src_y0:src_y1].any():
                continue
            sq = _vertical_tile_squared(col_cost, col_has, wy0, wy1, reach, cap, scratch[:wy1 - wy0])
            oy = ty - wy0
            ox = tx - wx0
            th = ty1 - ty
            tw = tx1 - tx
            sq_view = sq[oy:oy + th, ox:ox + tw]
            out_tile = rgba_full[ty:ty1, tx:tx1]
            if inner_lim > 0:
                flat_mask = sq_view <= inner_sq
                out_tile[flat_mask] = (235, 244, 247, 45)
                ring_mask = (~flat_mask) & (sq_view < outer_sq)
            else:
                ring_mask = sq_view < outer_sq
            ry_l, rx_l = np.nonzero(ring_mask)
            if ry_l.size:
                ry = ry_l + oy
                rx = rx_l + ox
                d_ring = np.sqrt(sq[ry, rx], dtype=np.float32)

                gy_abs = ty + ry_l
                ym = np.maximum(0, ry - 1)
                yp = np.minimum(sq.shape[0] - 1, ry + 1)
                dy_step = np.where((gy_abs == 0) | (gy_abs == height - 1), 1.0, 2.0).astype(np.float32)
                gy = (np.sqrt(sq[yp, rx], dtype=np.float32) - np.sqrt(sq[ym, rx], dtype=np.float32)) / dy_step

                gx_abs = tx + rx_l
                xm = np.maximum(0, rx - 1)
                xp = np.minimum(sq.shape[1] - 1, rx + 1)
                dx_step = np.where((gx_abs == 0) | (gx_abs == width_px - 1), 1.0, 2.0).astype(np.float32)
                gx = (np.sqrt(sq[ry, xp], dtype=np.float32) - np.sqrt(sq[ry, xm], dtype=np.float32)) / dx_step

                light = np.clip(.5 - .36 * gx - .38 * gy, 0, 1)
                inside = outer_lim - d_ring
                coverage = np.clip(inside, 0, 1)
                strength = np.clip(1 - np.maximum(0, inside - .5) / bevel, 0, 1)
                for i, (base, shade, highlight) in enumerate(((235, 82, 253), (244, 105, 255), (247, 119, 255))):
                    out_tile[ry_l, rx_l, i] = np.rint(base + strength * (shade + light * (highlight - shade) - base))
                out_tile[ry_l, rx_l, 3] = np.rint(coverage * (45 + strength * (100 + light * 35)))

    glass = Image.new('RGBA', (artwork.width + 2*pad, artwork.height + 2*pad))
    glass.paste(Image.fromarray(rgba_full), (left, top))
    glass.alpha_composite(artwork, dest=(pad, pad))
    return glass


def _connected_component_areas(mask):
    """Fast 4-connected component areas on a small boolean mask (row-run flood fill)."""
    height, width = mask.shape
    rows = [bytearray(row) for row in mask.astype(np.uint8)]
    areas = []
    for y in range(height):
        row = rows[y]
        seed = row.find(b'\1')
        while seed != -1:
            pending = [(y, seed)]
            area = 0
            while pending:
                cy, x = pending.pop()
                cur = rows[cy]
                if not cur[x]:
                    continue
                left = cur.rfind(b'\0', 0, x + 1) + 1
                right = cur.find(b'\0', x)
                if right == -1:
                    right = width
                count = right - left
                cur[left:right] = bytes(count)
                area += count
                for ny in (cy - 1, cy + 1):
                    if 0 <= ny < height:
                        nbr = rows[ny]
                        pos = left
                        while pos < right:
                            pos = nbr.find(b'\1', pos, right)
                            if pos == -1:
                                break
                            pending.append((ny, pos))
                            end = nbr.find(b'\0', pos, right)
                            if end == -1:
                                break
                            pos = end + 1
            areas.append(area)
            seed = row.find(b'\1', seed + 1)
    areas.sort(reverse=True)
    return areas


def inspect_acrylic_artwork(image, *, max_edge=192):
    """Fast (<5ms) thumbnail pre-check for acrylic outline readiness.

    Checks:
      1) Missing transparent background (opaque alpha);
      2) Foreground or specks touching the canvas border;
      3) Separated tiny island specks or disconnected components.
    """
    rgba = image.convert('RGBA')
    try:
        if max(rgba.size) > max_edge:
            thumb = rgba.copy()
            thumb.thumbnail((max_edge, max_edge), Image.Resampling.BILINEAR)
        else:
            thumb = rgba
        try:
            alpha = np.asarray(thumb.getchannel('A'))
        finally:
            if thumb is not rgba:
                thumb.close()
    finally:
        if rgba is not image:
            rgba.close()

    warnings = []
    has_transparency = bool(int(alpha.min()) < 255)
    if not has_transparency:
        warnings.append({
            'code': 'opaque',
            'message': '当前印花没有透明背景，亚克力边只能沿外框生成；建议先去白底/抠图。',
        })

    mask = alpha >= 16
    if not mask.any():
        warnings.append({
            'code': 'empty',
            'message': '当前印花没有可见主体像素，无法生成亚克力边。',
        })
        return {
            'ok': False,
            'has_transparency': has_transparency,
            'touches_edge': False,
            'component_count': 0,
            'island_count': 0,
            'warnings': warnings,
        }

    touches_edge = bool(
        mask[0, :].any() or mask[-1, :].any() or mask[:, 0].any() or mask[:, -1].any()
    )
    if has_transparency and touches_edge:
        warnings.append({
            'code': 'edge_touch',
            'message': '主体或边缘杂点紧贴画布边缘，亚克力边可能被裁断，建议先适当留边。',
        })

    areas = _connected_component_areas(mask)
    component_count = len(areas)
    main_area = areas[0] if areas else 0
    speck_limit = max(24, int(main_area * 0.04))
    small_islands = [a for a in areas[1:] if a <= speck_limit]
    if small_islands:
        warnings.append({
            'code': 'isolated_specks',
            'message': f'检测到 {len(small_islands)} 处分离孤岛杂点，生成亚克力边时可能出现多余小泡，建议清理杂点。',
        })
    elif component_count >= 2:
        warnings.append({
            'code': 'disconnected_parts',
            'message': f'检测到 {component_count} 块分离主体，请确认各块是否需要独立亚克力描边。',
        })

    return {
        'ok': not warnings,
        'has_transparency': has_transparency,
        'touches_edge': touches_edge,
        'component_count': component_count,
        'island_count': len(small_islands),
        'warnings': warnings,
    }

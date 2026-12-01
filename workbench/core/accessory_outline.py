"""Transparent exterior acrylic edges using the artwork's full-resolution alpha."""
import math

import numpy as np
from PIL import Image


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


def _distance_tiles(mask, reach):
    """Exact bounded Euclidean distance in strips, with bounded working memory."""
    height, width = mask.shape
    cap = reach**2
    horizontal = np.empty(mask.shape, dtype=np.int32)
    x = np.arange(width, dtype=np.int32)[None, :]
    for start in range(0, height, 128):
        strip = mask[start:start + 128]
        left = x - np.maximum.accumulate(np.where(strip, x, -reach), axis=1)
        right = np.minimum.accumulate(np.where(strip, x, width + reach)[:, ::-1], axis=1)[:, ::-1] - x
        distance = np.minimum(np.minimum(left, right), reach)
        horizontal[start:start + 128] = distance**2
    for left in range(0, width, 512):
        right = min(width, left + 512)
        # One neighboring column supplies the bevel normal on either strip edge.
        start, end = max(0, left - 1), min(width, right + 1)
        cost = horizontal[:, start:end]
        if reach <= 48:
            squared = cost.copy()
            for dy in range(1, min(reach, height)):
                np.minimum(squared[dy:], cost[:-dy] + dy*dy, out=squared[dy:])
                np.minimum(squared[:-dy], cost[dy:] + dy*dy, out=squared[:-dy])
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
    # A neutral clear plate under the print. Antialias the circular exterior and
    # light the bevel from the upper left, preserving enclosed holes as clear glass.
    glass = Image.new('RGBA', (artwork.width + 2*pad, artwork.height + 2*pad))
    bevel = min(4.5, max(1.0, radius * .32))
    for start, end, offset, distance in _distance_tiles(shape, pad + 1):
        gy, gx = np.gradient(distance)
        light = np.clip(.5 - .36*gx - .38*gy, 0, 1)
        inside = radius + 1.0 - distance
        coverage = np.clip(inside, 0, 1)
        strength = np.clip(1 - np.maximum(0, inside - .5) / bevel, 0, 1)
        rgba = np.empty((*distance.shape, 4), dtype=np.uint8)
        for i, (base, shade, highlight) in enumerate(((235, 82, 253), (244, 105, 255), (247, 119, 255))):
            rgba[:, :, i] = np.rint(base + strength * (shade + light*(highlight-shade) - base))
        rgba[:, :, 3] = np.rint(coverage * (45 + strength * (100 + light * 35)))
        strip = Image.fromarray(rgba[:, offset:offset + end-start])
        glass.paste(strip, (left + start, top))
    glass.alpha_composite(artwork, dest=(pad, pad))
    return glass

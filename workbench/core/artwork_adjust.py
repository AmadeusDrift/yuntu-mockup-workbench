"""Standalone artwork preparation & image studio processing; source files are never modified."""
import copy
import json
import math
import os
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter, ImageDraw, ImageOps
import engine
from batch_rename import DEFAULT_RENAME, checked_rename_config
from export_naming import checked_naming
from image_export import resize_canvas

MAX_EDGE = 20_000
MAX_PIXELS = 100_000_000
WHITE_THRESHOLDS = (245, 235, 225)
ASPECT_RATIOS = {
    '1:1': (1.0, 1.0),
    '4:5': (4.0, 5.0),
    '3:4': (3.0, 4.0),
    '4:3': (4.0, 3.0),
    '16:9': (16.0, 9.0),
}

DEFAULT_SETTINGS = {
    'trim': 'transparent',
    'white_threshold': 235,
    'padding': 0,
    'size_mode': 'original',
    'unit': 'px',
    'width': 0,
    'height': 0,
    'longest': 0,
    'artwork_scale': 100,
    'fit': 'contain',
    'ppi': 300,
    'quality': 100,
    'format': 'png',
    'sharpen': 0,
    'max_file_size_kb': 0,
    'enable_crop': True,
    'enable_resize': True,
    'enable_rename': False,
    'rotate': 0,
    'flip_h': False,
    'flip_v': False,
    'crop_mode': 'none',        # 'none' | 'rect' | 'circle' | 'triptych' | 'squares'
    'crop_aspect': 'free',      # 'free' | '1:1' | '4:5' | '3:4' | '4:3' | '16:9' | 'custom'
    'crop_aspect_w': 1,
    'crop_aspect_h': 1,
    'crop_position': 'center',  # 'center' | 'top' | 'bottom' | 'auto'
    'crop_rect': None,          # None or {'x': float, 'y': float, 'w': float, 'h': float}
    'circle_center': None,      # None or {'cx': float, 'cy': float, 'r': float}
    'crop_overrides': {},       # per-file normalized crop/circle overrides
    'naming': {'folder': '{name}', 'image': '{name}', 'start': 1},
    'rename': copy.deepcopy(DEFAULT_RENAME),
    'output_layout': 'legacy_folder',  # 'legacy_folder' | 'flat' | 'preserve_tree'
    'input_layout': 'flat',
    'input_exclude': [],
    'input_recursive': True,
    'exclude_junk_dirs': False,
    'prefer_png_over_jpg': False,
    'allow_nested_output': False,
    'workers': 0,
}
MANIFEST = {'kind': 'artwork_adjust', 'version': 1, 'scenes': [{'name': '印花调整'}]}

Control = engine.Control
EXTENSIONS = engine.EXTENSIONS
safe_name = engine.safe_name
write_json = engine.write_json
PLACEMENT_VERSION = 1


def _number(value, label, minimum=0, maximum=None, integer=False):
    try:
        if isinstance(value, bool) or value is None:
            raise ValueError()
        number = float(value)
        if not math.isfinite(number) or number < minimum or (maximum is not None and number > maximum):
            raise ValueError()
        if integer and not number.is_integer():
            raise ValueError()
    except (ValueError, TypeError, OverflowError) as exc:
        suffix = f' {minimum}～{maximum}' if maximum is not None else f'不小于 {minimum}'
        raise ValueError(label + '请填写' + suffix + (' 的整数' if integer else '的有限数值')) from exc
    return int(number) if integer or number.is_integer() else number


def _bool(value, label):
    if not isinstance(value, bool):
        raise ValueError(label + '须为布尔值')
    return value


def checked_size(size, label='输出'):
    width, height = size
    if min(width, height) < 1 or max(width, height) > MAX_EDGE or width * height > MAX_PIXELS:
        raise ValueError(label + '尺寸每边应为 1～20000 像素，总像素不能超过 1 亿')
    return int(width), int(height)


def _pixels(value, settings):
    divisor = {'px': None, 'cm': 2.54, 'mm': 25.4}[settings['unit']]
    number = value if divisor is None else value / divisor * settings['ppi']
    if not math.isfinite(number) or number > MAX_EDGE:
        raise ValueError('输出尺寸每边不能超过 20000 像素')
    pixels = round(number)
    if pixels < 1:
        raise ValueError('输出尺寸换算后至少需要 1 像素')
    return pixels


def _checked_rect(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError('矩形裁切框参数无效')
    x = _number(raw.get('x', 0), '裁切起点 X', 0, 1)
    y = _number(raw.get('y', 0), '裁切起点 Y', 0, 1)
    w = _number(raw.get('w', 1), '裁切宽度比例', 0.01, 1)
    h = _number(raw.get('h', 1), '裁切高度比例', 0.01, 1)
    w = min(w, max(0.01, 1.0 - x))
    h = min(h, max(0.01, 1.0 - y))
    return {'x': round(float(x), 6), 'y': round(float(y), 6), 'w': round(float(w), 6), 'h': round(float(h), 6)}


def _checked_circle(raw):
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) in (2, 3):
        cx = _number(raw[0], '圆心 X', 0, 1)
        cy = _number(raw[1], '圆心 Y', 0, 1)
        r = _number(raw[2] if len(raw) == 3 else 1.0, '圆形半径比例', 0.1, 1.0)
        return {'cx': round(float(cx), 6), 'cy': round(float(cy), 6), 'r': round(float(r), 6)}
    if not isinstance(raw, dict):
        raise ValueError('圆形取景参数无效')
    cx = _number(raw.get('cx', 0.5), '圆心 X', 0, 1)
    cy = _number(raw.get('cy', 0.5), '圆心 Y', 0, 1)
    r = _number(raw.get('r', 1.0), '圆形半径比例', 0.1, 1.0)
    return {'cx': round(float(cx), 6), 'cy': round(float(cy), 6), 'r': round(float(r), 6)}


def _checked_overrides(raw):
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError('单图裁切覆盖参数无效')
    cleaned = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip() or not isinstance(v, dict):
            continue
        item = {}
        if 'x' in v and 'y' in v and 'w' in v and 'h' in v:
            item.update(_checked_rect(v))
        if 'cx' in v and 'cy' in v:
            item.update(_checked_circle(v))
        if item:
            cleaned[k] = item
    return cleaned


def settings_checked(settings):
    if not isinstance(settings, dict):
        raise ValueError('印花调整设置无效')
    result = copy.deepcopy(DEFAULT_SETTINGS)
    result.update({key: value for key, value in settings.items() if key in result})
    for key, choices in [
        ('trim', ('transparent', 'white', 'cutout', 'black_cutout', 'none')),
        ('size_mode', ('original', 'width', 'height', 'box', 'longest', 'artwork_scale')),
        ('unit', ('px', 'cm', 'mm')),
        ('fit', ('contain', 'cover', 'stretch', 'tight')),
        ('format', ('png', 'jpg', 'webp', 'keep')),
        ('crop_mode', ('none', 'rect', 'circle', 'triptych', 'squares')),
        ('crop_aspect', ('free', '1:1', '4:5', '3:4', '4:3', '16:9', 'custom')),
        ('crop_position', ('center', 'top', 'bottom', 'auto')),
        ('output_layout', ('legacy_folder', 'flat', 'preserve_tree')),
    ]:
        if result[key] not in choices:
            raise ValueError('印花调整设置无效：' + key)
    if result['white_threshold'] not in WHITE_THRESHOLDS:
        result['white_threshold'] = _number(result['white_threshold'], '白底阈值', 200, 254, integer=True)
    if result['rotate'] not in (0, 90, 180, 270):
        raise ValueError('旋转角度只能为 0、90、180 或 270')
    for key, label in [
        ('enable_crop', '裁图开关'),
        ('enable_resize', '改尺寸开关'),
        ('enable_rename', '批量改命名开关'),
        ('flip_h', '水平翻转'),
        ('flip_v', '垂直翻转'),
        ('input_recursive', '包含子目录'),
        ('exclude_junk_dirs', '排除杂项目录'),
        ('prefer_png_over_jpg', '同名 PNG 优先'),
        ('allow_nested_output', '允许输出到输入子目录'),
    ]:
        result[key] = _bool(result[key], label)
    for key, label, low, high in [
        ('padding', '透明边距', 0, MAX_EDGE),
        ('ppi', 'PPI', 1, 2400),
        ('quality', '导出质量', 1, 100),
        ('sharpen', '锐化强度', 0, 100),
        ('artwork_scale', '画布内缩放比例', 1, 200),
        ('max_file_size_kb', '目标体积上限', 0, 512_000),
        ('workers', '并发线程数', 0, 16),
    ]:
        result[key] = _number(result[key], label, low, high, integer=True)
    for key, label in [('width', '宽度'), ('height', '高度'), ('longest', '最长边')]:
        result[key] = _number(result[key], label)
    result['crop_aspect_w'] = _number(result['crop_aspect_w'], '自定义比例宽', 0.01, 1000)
    result['crop_aspect_h'] = _number(result['crop_aspect_h'], '自定义比例高', 0.01, 1000)
    result['crop_rect'] = _checked_rect(result['crop_rect'])
    result['circle_center'] = _checked_circle(result['circle_center'])
    result['crop_overrides'] = _checked_overrides(result['crop_overrides'])
    result['naming'] = checked_naming(result['naming'], safe_name)
    result['rename'] = checked_rename_config(result.get('rename'))
    # Every image is one independent output, including names such as left/right.
    result['input_layout'] = 'flat'
    result['input_exclude'] = []

    if result['enable_resize']:
        mode = result['size_mode']
        requested = {}
        for dimension in ('width', 'height'):
            if mode in (dimension, 'box'):
                requested[dimension] = _pixels(result[dimension], result)
        if mode == 'longest':
            val = result['longest'] if result['longest'] > 0 else result['width']
            requested['longest'] = _pixels(val, result)
        if mode == 'box':
            checked_size((requested['width'], requested['height']))
    return result


def is_lossless_rename_only(settings):
    """True when no pixel edits or re-encoding are requested (pure rename copy channel)."""
    s = settings_checked(settings) if not isinstance(settings, dict) or 'enable_crop' not in settings else settings
    crop_noop = (
        not s.get('enable_crop', True)
        or (
            s.get('trim', 'none') == 'none'
            and int(s.get('padding', 0) or 0) == 0
            and int(s.get('rotate', 0) or 0) == 0
            and not s.get('flip_h', False)
            and not s.get('flip_v', False)
            and s.get('crop_mode', 'none') == 'none'
        )
    )
    if not crop_noop:
        return False
    if not s.get('enable_resize', True):
        return True
    return (
        s.get('size_mode', 'original') == 'original'
        and int(s.get('sharpen', 0) or 0) == 0
        and s.get('format', 'keep') == 'keep'
        and int(s.get('max_file_size_kb', 0) or 0) == 0
    )


def resolve_output_format(settings, source_path=None, *, image=None, produced_alpha=False):
    """Determine concrete output format ('png' | 'jpg' | 'webp') and fallback flag."""
    requested = settings.get('format', 'png') if settings.get('enable_resize', True) else 'keep'
    if requested != 'keep':
        return requested, False
    ext = Path(source_path).suffix.lower() if source_path else '.png'
    native = {'png': 'png', '.png': 'png', '.jpg': 'jpg', '.jpeg': 'jpg', '.webp': 'webp'}.get(ext, 'png')
    needs_alpha = bool(produced_alpha)
    if not needs_alpha and image is not None and 'A' in image.getbands():
        try:
            needs_alpha = image.getchannel('A').getextrema()[0] < 255
        except Exception:
            needs_alpha = False
    if native == 'jpg' and needs_alpha:
        return 'png', True
    return native, False


def _target_size(source_size, settings):
    if not settings.get('enable_resize', True):
        return checked_size(source_size)
    mode = settings['size_mode']
    width, height = source_size
    if mode == 'width':
        target_width = _pixels(settings['width'], settings)
        target = target_width, max(1, round(height * target_width / width))
    elif mode == 'height':
        target_height = _pixels(settings['height'], settings)
        target = max(1, round(width * target_height / height)), target_height
    elif mode == 'longest':
        val = settings['longest'] if settings.get('longest', 0) > 0 else settings['width']
        target_long = _pixels(val, settings)
        scale = target_long / max(width, height)
        target = max(1, round(width * scale)), max(1, round(height * scale))
    elif mode == 'box':
        target = _pixels(settings['width'], settings), _pixels(settings['height'], settings)
        if settings['fit'] == 'tight':
            scale = min(target[0] / width, target[1] / height)
            target = max(1, round(width * scale)), max(1, round(height * scale))
    else:
        target = source_size
    return checked_size(target)


def _trim_white_margins(image, threshold=250):
    """Crop visible non-white bounds without altering any retained pixels."""
    left, top, right, bottom = image.width, image.height, 0, 0
    chroma_tol = max(2, min(12, 255 - threshold))
    for y in range(0, image.height, 256):
        with image.crop((0, y, image.width, min(y + 256, image.height))) as patch:
            tile = np.asarray(patch)
            colors = tile[:, :, :3]
            low, high = colors.min(axis=2), colors.max(axis=2)
            content = (tile[:, :, 3] > 0) & ((low < threshold) | ((high - low) > chroma_tol))
            rows = np.flatnonzero(content.any(axis=1))
            if rows.size:
                columns = np.flatnonzero(content.any(axis=0))
                top, bottom = min(top, y + int(rows[0])), max(bottom, y + int(rows[-1]) + 1)
                left, right = min(left, int(columns[0])), max(right, int(columns[-1]) + 1)
    bounds = left, top, right, bottom
    if right > left and bottom > top and bounds != (0, 0, *image.size):
        return image.crop(bounds)
    return image


def _remove_white_background(image, threshold=235):
    """Remove near-white connected to the outside, never enclosed white details."""
    pixels = np.array(image)
    rgb = pixels[:, :, :3]
    low, high = rgb.min(axis=2), rgb.max(axis=2)
    chroma_tol = max(8, min(28, (255 - threshold) + 4))
    candidates = ((low >= threshold) & ((high - low) <= chroma_tol)) | (pixels[:, :, 3] == 0)
    mask = Image.new('L', (image.width + 2, image.height + 2), 255)
    with Image.fromarray(candidates.astype('uint8') * 255) as inside:
        mask.paste(inside, (1, 1))
    ImageDraw.floodfill(mask, (0, 0), 128)
    with mask.crop((1, 1, image.width + 1, image.height + 1)) as inside:
        background = np.asarray(inside) == 128
        pixels[:, :, 3][background] = 0
    mask.close()
    rim_low = max(180, threshold - 20)
    with Image.fromarray(background.astype('uint8') * 255) as removed:
        with removed.filter(ImageFilter.MaxFilter(3)) as expanded:
            rim = (np.asarray(expanded) > 0) & ~background & (low > rim_low) & ((high - low) <= chroma_tol + 4)
    span = float(max(1, threshold - rim_low))
    coverage = np.clip((float(threshold) - low[rim].astype('float32')) / span, 0, 1)
    pixels[:, :, 3][rim] = np.rint(pixels[:, :, 3][rim] * coverage).astype('uint8')
    colors = pixels[:, :, :3][rim].astype('float32')
    pixels[:, :, :3][rim] = np.clip(
        (colors - 255 * (1 - coverage[:, None])) / np.maximum(coverage[:, None], 0.001), 0, 255
    ).astype('uint8')
    result = Image.fromarray(pixels)
    with result.getchannel('A') as alpha:
        bounds = alpha.getbbox()
    if bounds is None:
        result.close()
        raise ValueError('去白底后没有可识别的印花，请改用保留原画布')
    cropped = result.crop(bounds)
    result.close()
    return cropped


def _remove_black_background(image, threshold=24):
    """Remove exterior-connected near-black background without touching enclosed black details."""
    pixels = np.array(image)
    rgb = pixels[:, :, :3]
    low, high = rgb.min(axis=2), rgb.max(axis=2)
    candidates = ((high <= threshold) & ((high - low) <= 14)) | (pixels[:, :, 3] == 0)
    mask = Image.new('L', (image.width + 2, image.height + 2), 255)
    with Image.fromarray(candidates.astype('uint8') * 255) as inside:
        mask.paste(inside, (1, 1))
    ImageDraw.floodfill(mask, (0, 0), 128)
    with mask.crop((1, 1, image.width + 1, image.height + 1)) as inside:
        background = np.asarray(inside) == 128
        pixels[:, :, 3][background] = 0
    mask.close()
    rim_high = min(90, threshold + 20)
    with Image.fromarray(background.astype('uint8') * 255) as removed:
        with removed.filter(ImageFilter.MaxFilter(3)) as expanded:
            rim = (np.asarray(expanded) > 0) & ~background & (high < rim_high) & ((high - low) <= 18)
    span = float(max(1, rim_high - threshold))
    coverage = np.clip((high[rim].astype('float32') - float(threshold)) / span, 0, 1)
    pixels[:, :, 3][rim] = np.rint(pixels[:, :, 3][rim] * coverage).astype('uint8')
    result = Image.fromarray(pixels)
    with result.getchannel('A') as alpha:
        bounds = alpha.getbbox()
    if bounds is None:
        result.close()
        raise ValueError('去黑底后没有可识别的印花，请改用保留原画布')
    cropped = result.crop(bounds)
    result.close()
    return cropped


def _apply_rotate_flip(image, settings):
    current = image
    rotate = settings.get('rotate', 0)
    if rotate == 90:
        nxt = current.transpose(Image.Transpose.ROTATE_270)
        if current is not image:
            current.close()
        current = nxt
    elif rotate == 180:
        nxt = current.transpose(Image.Transpose.ROTATE_180)
        if current is not image:
            current.close()
        current = nxt
    elif rotate == 270:
        nxt = current.transpose(Image.Transpose.ROTATE_90)
        if current is not image:
            current.close()
        current = nxt
    if settings.get('flip_h'):
        nxt = current.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        if current is not image:
            current.close()
        current = nxt
    if settings.get('flip_v'):
        nxt = current.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        if current is not image:
            current.close()
        current = nxt
    return current


def _find_override(settings, source_key):
    overrides = settings.get('crop_overrides') or {}
    if not overrides or not source_key:
        return None
    candidates = [str(source_key)]
    p = Path(source_key)
    candidates.append(p.name)
    try:
        candidates.append(str(p.resolve()))
    except OSError:
        pass
    norm_map = {os.path.normcase(k): v for k, v in overrides.items()}
    for cand in candidates:
        if cand in overrides:
            return overrides[cand]
        nk = os.path.normcase(cand)
        if nk in norm_map:
            return norm_map[nk]
    return None


def _crop_rect(image, settings, source_key=None):
    w, h = image.size
    override = _find_override(settings, source_key)
    rect = override if (override and 'w' in override and 'h' in override) else settings.get('crop_rect')
    if rect is not None:
        x0 = max(0, min(w - 1, round(rect['x'] * w)))
        y0 = max(0, min(h - 1, round(rect['y'] * h)))
        cw = max(1, min(w - x0, round(rect['w'] * w)))
        ch = max(1, min(h - y0, round(rect['h'] * h)))
        return image.crop((x0, y0, x0 + cw, y0 + ch)), {
            'x': round(x0 / w, 6), 'y': round(y0 / h, 6), 'w': round(cw / w, 6), 'h': round(ch / h, 6)
        }
    aspect_key = settings.get('crop_aspect', 'free')
    if aspect_key == 'free':
        return image, {'x': 0.0, 'y': 0.0, 'w': 1.0, 'h': 1.0}
    if aspect_key == 'custom':
        ar = float(settings.get('crop_aspect_w', 1)) / max(1e-6, float(settings.get('crop_aspect_h', 1)))
    else:
        aw, ah = ASPECT_RATIOS[aspect_key]
        ar = aw / ah
    cur_ar = w / h
    if cur_ar > ar:
        cw = max(1, min(w, round(h * ar)))
        ch = h
    else:
        cw = w
        ch = max(1, min(h, round(w / ar)))
    pos = settings.get('crop_position', 'center')
    if pos == 'top':
        x0, y0 = (w - cw) // 2, 0
    elif pos == 'bottom':
        x0, y0 = (w - cw) // 2, h - ch
    else:
        x0, y0 = (w - cw) // 2, (h - ch) // 2
    return image.crop((x0, y0, x0 + cw, y0 + ch)), {
        'x': round(x0 / w, 6), 'y': round(y0 / h, 6), 'w': round(cw / w, 6), 'h': round(ch / h, 6)
    }


def _auto_circle_framing(image):
    """Score candidate circle positions on a <=240px thumbnail using chroma + edge saliency.

    Minimizes cutting across high-edge subject regions (such as heads/borders) while maximizing
    subject energy inside the circle. Returns normalized {'cx', 'cy', 'r'}.
    """
    w, h = image.size
    if w == h:
        return {'cx': 0.5, 'cy': 0.5, 'r': 1.0}
    thumb = image.copy()
    thumb.thumbnail((240, 240), Image.Resampling.BILINEAR)
    arr = np.asarray(thumb, dtype=np.float32)
    thumb.close()
    th, tw = arr.shape[:2]
    rgb = arr[:, :, :3]
    alpha = arr[:, :, 3] / 255.0

    # Background estimate from four corners
    corners = np.stack([rgb[0, 0], rgb[0, -1], rgb[-1, 0], rgb[-1, -1]], axis=0)
    bg = np.median(corners, axis=0)
    color_dist = np.linalg.norm(rgb - bg[None, None, :], axis=2) / 442.0
    chroma = (rgb.max(axis=2) - rgb.min(axis=2)) / 255.0

    # Gradient / edge density
    gray = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    gx = np.abs(np.diff(gray, axis=1, prepend=gray[:, :1])) / 255.0
    gy = np.abs(np.diff(gray, axis=0, prepend=gray[:1, :])) / 255.0
    edges = np.hypot(gx, gy)

    saliency = (0.45 * color_dist + 0.35 * chroma + 0.65 * edges) * alpha
    if float(saliency.max()) <= 1e-4:
        return {'cx': 0.5, 'cy': 0.5, 'r': 1.0}

    diameter = min(tw, th)
    radius = diameter * 0.5
    yy, xx = np.indices((th, tw), dtype=np.float32)

    best_score = -1e18
    best_cx, best_cy = 0.5, 0.5
    steps = np.linspace(0.0, 1.0, 9)
    for frac in steps:
        if th > tw:
            cy_px = radius + frac * (th - diameter)
            cx_px = tw * 0.5
            # Slight upper-center composition preference to avoid clipping portraits/heads.
            prior = -0.06 * abs(frac - 0.32)
        else:
            cx_px = radius + frac * (tw - diameter)
            cy_px = th * 0.5
            prior = -0.04 * abs(frac - 0.5)
        dist = np.hypot(xx + 0.5 - cx_px, yy + 0.5 - cy_px)
        inside = dist <= radius - 1.5
        rim = (dist > radius - max(2.0, radius * 0.08)) & (dist <= radius + max(2.0, radius * 0.08))
        inside_energy = float(saliency[inside].sum())
        rim_penalty = float((edges[rim] * alpha[rim]).sum()) * 1.45
        score = inside_energy - rim_penalty + prior * max(1.0, inside_energy)
        if score > best_score:
            best_score = score
            best_cx = cx_px / tw
            best_cy = cy_px / th
    return {'cx': round(float(best_cx), 6), 'cy': round(float(best_cy), 6), 'r': 1.0}


def _crop_circle(image, settings, source_key=None):
    """Apply antialiased circular alpha mask with smart auto-framing or manual override."""
    w, h = image.size
    override = _find_override(settings, source_key)
    circle = override if (override and 'cx' in override and 'cy' in override) else settings.get('circle_center')
    if circle is None:
        pos = settings.get('crop_position', 'center')
        if pos == 'auto':
            circle = _auto_circle_framing(image)
        else:
            side = min(w, h)
            rad = side * 0.5
            if h > w:
                cy_px = rad if pos == 'top' else (h - rad if pos == 'bottom' else h * 0.5)
                cx_px = w * 0.5
            else:
                cx_px = rad if pos == 'top' else (w - rad if pos == 'bottom' else w * 0.5)
                cy_px = h * 0.5
            circle = {'cx': round(cx_px / w, 6), 'cy': round(cy_px / h, 6), 'r': 1.0}

    max_diam = min(w, h)
    r_frac = max(0.1, min(1.0, float(circle.get('r', 1.0))))
    diam = max(2, min(max_diam, round(max_diam * r_frac)))
    radius = diam * 0.5
    cx_px = float(circle['cx']) * w
    cy_px = float(circle['cy']) * h
    cx_px = max(radius, min(w - radius, cx_px))
    cy_px = max(radius, min(h - radius, cy_px))
    x0 = max(0, min(w - diam, round(cx_px - radius)))
    y0 = max(0, min(h - diam, round(cy_px - radius)))

    patch = image.crop((x0, y0, x0 + diam, y0 + diam)).convert('RGBA')
    pixels = np.array(patch)
    yy, xx = np.indices((diam, diam), dtype=np.float32)
    center = (diam - 1) * 0.5
    dist = np.hypot(xx - center, yy - center)
    aa_radius = diam * 0.5 - 0.5
    coverage = np.clip(aa_radius + 0.5 - dist, 0.0, 1.0)
    pixels[:, :, 3] = np.rint(pixels[:, :, 3].astype(np.float32) * coverage).astype(np.uint8)
    patch.close()
    result = Image.fromarray(pixels, mode='RGBA')
    meta = {
        'cx': round((x0 + diam * 0.5) / w, 6),
        'cy': round((y0 + diam * 0.5) / h, 6),
        'r': round(diam / max_diam, 6),
    }
    return result, meta


def _split_triptych(image, settings):
    """Center-crop shared canvas and split evenly into 3 vertical panels."""
    w, h = image.size
    if w < 3:
        raise ValueError('原图宽度不足 3 像素，无法进行三联竖图切分')
    # If resize specifies target panel aspect ratio (box), crop shared 3*pw : ph first.
    if settings.get('enable_resize', True) and settings.get('size_mode') == 'box':
        tw = _pixels(settings['width'], settings)
        th = _pixels(settings['height'], settings)
        desired_ar = (3.0 * tw) / max(1.0, float(th))
        cur_ar = w / h
        if cur_ar > desired_ar:
            cw = max(3, min(w, round(h * desired_ar)))
            ch = h
        else:
            cw = w
            ch = max(1, min(h, round(w / desired_ar)))
        cw = (cw // 3) * 3
        x0 = (w - cw) // 2
        y0 = (h - ch) // 2
        shared = image.crop((x0, y0, x0 + cw, y0 + ch))
    else:
        cw = (w // 3) * 3
        x0 = (w - cw) // 2
        shared = image.crop((x0, 0, x0 + cw, h)) if cw != w else image.copy()
    panel_w = shared.width // 3
    panels = []
    try:
        for idx in range(3):
            panels.append(shared.crop((idx * panel_w, 0, (idx + 1) * panel_w, shared.height)))
    finally:
        shared.close()
    return panels


def _split_squares(image):
    """Split along long edge into square tiles; overlap the last tile backward if needed."""
    w, h = image.size
    side = min(w, h)
    if w == h:
        return [image.copy()]
    tiles = []
    if w > h:
        count = math.ceil(w / side)
        for idx in range(count):
            start = idx * side
            if start + side > w:
                start = w - side
            tiles.append(image.crop((start, 0, start + side, side)))
    else:
        count = math.ceil(h / side)
        for idx in range(count):
            start = idx * side
            if start + side > h:
                start = h - side
            tiles.append(image.crop((0, start, side, start + side)))
    return tiles


def _scale_inside_canvas(image, percent):
    """Scale artwork inside its unchanged canvas (1%–200%), centered."""
    if percent == 100:
        return image.copy()
    w, h = image.size
    sw = max(1, round(w * percent / 100.0))
    sh = max(1, round(h * percent / 100.0))
    checked_size((sw, sh), '缩放后主体')
    scaled = image.resize((sw, sh), Image.Resampling.LANCZOS)
    canvas = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    try:
        if sw <= w and sh <= h:
            canvas.paste(scaled, ((w - sw) // 2, (h - sh) // 2))
        else:
            src_x0 = max(0, (sw - w) // 2)
            src_y0 = max(0, (sh - h) // 2)
            dst_x0 = max(0, (w - sw) // 2)
            dst_y0 = max(0, (h - sh) // 2)
            copy_w = min(w, sw)
            copy_h = min(h, sh)
            cropped = scaled.crop((src_x0, src_y0, src_x0 + copy_w, src_y0 + copy_h))
            canvas.paste(cropped, (dst_x0, dst_y0))
            cropped.close()
    finally:
        scaled.close()
    return canvas


def _apply_resize_and_sharpen(image, settings):
    current = image
    produced_alpha = False
    if settings.get('enable_resize', True):
        mode = settings['size_mode']
        if mode == 'artwork_scale':
            scaled = _scale_inside_canvas(current, settings['artwork_scale'])
            if current is not image:
                current.close()
            current = scaled
            if settings['artwork_scale'] < 100:
                produced_alpha = True
        else:
            target = _target_size(current.size, settings)
            if current.size != target:
                fit = settings['fit'] if mode == 'box' else 'stretch'
                if fit == 'tight':
                    fit = 'stretch'
                fmt_for_canvas = settings['format'] if settings['format'] in ('png', 'jpg') else 'png'
                resized = resize_canvas(current, target, fit=fit, format=fmt_for_canvas, resample=Image.Resampling.LANCZOS)
                if fit == 'contain' and fmt_for_canvas != 'jpg':
                    if current.width / current.height != target[0] / target[1]:
                        produced_alpha = True
                if current is not image:
                    current.close()
                current = resized
        if settings['sharpen']:
            with current.convert('RGB') as rgb, current.getchannel('A') as alpha:
                sharpened = rgb.filter(ImageFilter.UnsharpMask(radius=1, percent=settings['sharpen'], threshold=2))
                sharpened.putalpha(alpha)
            if current is not image:
                current.close()
            current = sharpened
    if current is image:
        current = image.copy()
    return current, produced_alpha


def build_crop_stage_image(image, settings):
    """Return RGBA image after EXIF transpose, rotate/flip, and auto-trim (interactive crop coordinate frame)."""
    settings = settings_checked(settings)
    checked_size(image.size, '原图')
    current = ImageOps.exif_transpose(image).convert('RGBA')
    produced_alpha = False
    try:
        if settings['enable_crop']:
            if settings['rotate'] or settings['flip_h'] or settings['flip_v']:
                turned = _apply_rotate_flip(current, settings)
                if turned is not current:
                    current.close()
                    current = turned
            with current.getchannel('A') as alpha:
                bounds = alpha.getbbox()
            if bounds is None:
                raise ValueError('印花图片完全透明，没有可处理的内容')
            trim = settings['trim']
            if trim == 'transparent':
                cropped = current.crop(bounds)
            elif trim == 'white':
                cropped = _trim_white_margins(current, threshold=max(230, min(252, settings['white_threshold'] + 15)))
            elif trim == 'cutout':
                cropped = _remove_white_background(current, threshold=settings['white_threshold'])
                produced_alpha = True
            elif trim == 'black_cutout':
                cropped = _remove_black_background(current)
                produced_alpha = True
            else:
                cropped = current
            if cropped is not current:
                current.close()
                current = cropped
        result, current = current, None
        return result, produced_alpha
    finally:
        if current is not None:
            current.close()


def _predict_rect_size(stage_size, settings, source_key=None):
    w, h = stage_size
    override = _find_override(settings, source_key)
    rect = override if (override and 'w' in override and 'h' in override) else settings.get('crop_rect')
    if rect is not None:
        x0 = max(0, min(w - 1, round(rect['x'] * w)))
        y0 = max(0, min(h - 1, round(rect['y'] * h)))
        cw = max(1, min(w - x0, round(rect['w'] * w)))
        ch = max(1, min(h - y0, round(rect['h'] * h)))
        return cw, ch
    aspect_key = settings.get('crop_aspect', 'free')
    if aspect_key == 'free':
        return w, h
    if aspect_key == 'custom':
        ar = float(settings.get('crop_aspect_w', 1)) / max(1e-6, float(settings.get('crop_aspect_h', 1)))
    else:
        aw, ah = ASPECT_RATIOS[aspect_key]
        ar = aw / ah
    if w / h > ar:
        return max(1, min(w, round(h * ar))), h
    return w, max(1, min(h, round(w / ar)))


def _predict_circle_size(stage_size, settings, source_key=None):
    w, h = stage_size
    override = _find_override(settings, source_key)
    circle = override if (override and 'cx' in override and 'cy' in override) else settings.get('circle_center')
    max_diam = min(w, h)
    r_frac = max(0.1, min(1.0, float(circle.get('r', 1.0)))) if circle else 1.0
    diam = max(2, min(max_diam, round(max_diam * r_frac)))
    return diam, diam


def _predict_triptych_panel_size(size, settings):
    w, h = size
    if w < 3:
        return max(1, w), h
    if settings.get('enable_resize', True) and settings.get('size_mode') == 'box':
        tw = _pixels(settings['width'], settings)
        th = _pixels(settings['height'], settings)
        desired_ar = (3.0 * tw) / max(1.0, float(th))
        if w / h > desired_ar:
            cw = max(3, min(w, round(h * desired_ar)))
            ch = h
        else:
            cw = w
            ch = max(1, min(h, round(w / desired_ar)))
        cw = (cw // 3) * 3
        return max(1, cw // 3), ch
    cw = (w // 3) * 3
    return max(1, cw // 3), h


def predict_output_spec(source_path, settings):
    """Predict exact (output_size, split_count, ext) matching process_file_outputs without full encode."""
    settings = settings_checked(settings)
    path = Path(source_path)
    orig_ext = path.suffix.lower() or '.png'

    if is_lossless_rename_only(settings):
        with Image.open(path) as hdr:
            w, h = hdr.size
            exif = hdr.getexif()
            if exif and exif.get(274) in (5, 6, 7, 8):
                w, h = h, w
        return {'output_size': (w, h), 'split_count': 1, 'ext': orig_ext}

    enable_crop = settings['enable_crop']
    trim = settings['trim'] if enable_crop else 'none'
    need_pixel_stage = enable_crop and trim != 'none'
    produced_alpha = False
    stage_has_alpha = False

    if need_pixel_stage:
        with load_source(path) as img:
            stage_img, stage_alpha_prod = build_crop_stage_image(img, settings)
            try:
                stage_w, stage_h = stage_img.size
                produced_alpha |= stage_alpha_prod
                if settings['format'] == 'keep' and orig_ext in ('.jpg', '.jpeg', '.bmp'):
                    stage_has_alpha = stage_img.getchannel('A').getextrema()[0] < 255
            finally:
                stage_img.close()
    else:
        with Image.open(path) as hdr:
            stage_w, stage_h = hdr.size
            exif = hdr.getexif()
            if exif and exif.get(274) in (5, 6, 7, 8):
                stage_w, stage_h = stage_h, stage_w
            if enable_crop and settings['rotate'] in (90, 270):
                stage_w, stage_h = stage_h, stage_w

    cur_w, cur_h = stage_w, stage_h
    split_count = 1
    if enable_crop:
        crop_mode = settings['crop_mode']
        if crop_mode == 'rect':
            cur_w, cur_h = _predict_rect_size((cur_w, cur_h), settings, source_key=str(path))
        elif crop_mode == 'circle':
            cur_w, cur_h = _predict_circle_size((cur_w, cur_h), settings, source_key=str(path))
            produced_alpha = True
        padding = settings['padding']
        if padding:
            cur_w += padding * 2
            cur_h += padding * 2
            produced_alpha = True
        if crop_mode == 'triptych':
            cur_w, cur_h = _predict_triptych_panel_size((cur_w, cur_h), settings)
            split_count = 3
        elif crop_mode == 'squares':
            side = max(1, min(cur_w, cur_h))
            long_edge = max(cur_w, cur_h)
            split_count = 1 if cur_w == cur_h else max(1, math.ceil(long_edge / side))
            cur_w, cur_h = side, side

    out_w, out_h = cur_w, cur_h
    if settings['enable_resize']:
        mode = settings['size_mode']
        if mode == 'artwork_scale':
            if settings['artwork_scale'] < 100:
                produced_alpha = True
        else:
            out_w, out_h = _target_size((cur_w, cur_h), settings)
            if (out_w, out_h) != (cur_w, cur_h):
                fit = settings['fit'] if mode == 'box' else 'stretch'
                fmt_for_canvas = settings['format'] if settings['format'] in ('png', 'jpg') else 'png'
                if fit == 'contain' and fmt_for_canvas != 'jpg' and (cur_w / cur_h != out_w / out_h):
                    produced_alpha = True

    eff_fmt, _ = resolve_output_format(
        settings, path, produced_alpha=(produced_alpha or stage_has_alpha)
    )
    if settings['format'] == 'keep' and eff_fmt == 'jpg' and orig_ext == '.jpeg':
        ext = '.jpeg'
    else:
        ext = '.' + eff_fmt
    return {'output_size': (out_w, out_h), 'split_count': split_count, 'ext': ext}


def process_image_outputs(image, settings, *, source_key=None):
    """Process one PIL image into 1 or more RGBA outputs + full metadata. Never mutates input."""
    settings = settings_checked(settings)
    checked_size(image.size, '原图')
    info = {
        'source_size': list(image.size),
        'split_mode': 'none',
        'split_count': 1,
        'produced_alpha': False,
    }
    current = ImageOps.exif_transpose(image).convert('RGBA')
    outputs = []
    try:
        info['source_size'] = list(current.size)
        info['crop_stage_size'] = list(current.size)
        if settings['enable_crop']:
            # 1. Rotation & flip
            if settings['rotate'] or settings['flip_h'] or settings['flip_v']:
                turned = _apply_rotate_flip(current, settings)
                if turned is not current:
                    current.close()
                    current = turned

            # 2. Auto trim / background removal
            with current.getchannel('A') as alpha:
                bounds = alpha.getbbox()
            if bounds is None:
                raise ValueError('印花图片完全透明，没有可处理的内容')
            trim = settings['trim']
            if trim == 'transparent':
                cropped = current.crop(bounds)
            elif trim == 'white':
                cropped = _trim_white_margins(current, threshold=max(230, min(252, settings['white_threshold'] + 15)))
            elif trim == 'cutout':
                cropped = _remove_white_background(current, threshold=settings['white_threshold'])
                info['produced_alpha'] = True
            elif trim == 'black_cutout':
                cropped = _remove_black_background(current)
                info['produced_alpha'] = True
            else:
                cropped = current
            if cropped is not current:
                current.close()
                current = cropped

            info['crop_stage_size'] = list(current.size)

            # 3. Interactive / aspect / circle / split crop
            crop_mode = settings['crop_mode']
            if crop_mode == 'rect':
                cropped, rect_meta = _crop_rect(current, settings, source_key=source_key)
                info['applied_rect'] = rect_meta
                if cropped is not current:
                    current.close()
                    current = cropped
            elif crop_mode == 'circle':
                cropped, circle_meta = _crop_circle(current, settings, source_key=source_key)
                info['auto_circle'] = circle_meta
                info['produced_alpha'] = True
                if cropped is not current:
                    current.close()
                    current = cropped

            info['cropped_size'] = list(current.size)

            # 4. Padding
            padding = settings['padding']
            padded_size = checked_size((current.width + padding * 2, current.height + padding * 2), '加边距后')
            if padding:
                padded = Image.new('RGBA', padded_size)
                padded.paste(current, (padding, padding))
                current.close()
                current = padded
                info['produced_alpha'] = True
            info['padded_size'] = list(padded_size)

            # 5. Multi-output split (triptych / squares)
            if crop_mode == 'triptych':
                pieces = _split_triptych(current, settings)
                info['split_mode'] = 'triptych'
            elif crop_mode == 'squares':
                pieces = _split_squares(current)
                info['split_mode'] = 'squares'
            else:
                pieces = [current]
                current = None
        else:
            info['cropped_size'] = list(current.size)
            info['padded_size'] = list(current.size)
            pieces = [current]
            current = None

        try:
            for piece in pieces:
                final_img, extra_alpha = _apply_resize_and_sharpen(piece, settings)
                if extra_alpha:
                    info['produced_alpha'] = True
                outputs.append(final_img)
        finally:
            for piece in pieces:
                piece.close()

        first = outputs[0]
        info.update(
            split_count=len(outputs),
            split_sizes=[list(img.size) for img in outputs],
            output_size=list(first.size),
            width=first.width,
            height=first.height,
            ppi=settings['ppi'],
        )
        result_list, outputs = outputs, []
        return result_list, info
    finally:
        if current is not None:
            current.close()
        for img in outputs:
            img.close()


def process_image(image, settings, *, source_key=None):
    """Return a single processed RGBA image and metadata, preserving backward compatibility."""
    outputs, info = process_image_outputs(image, settings, source_key=source_key)
    first = outputs[0]
    for extra in outputs[1:]:
        extra.close()
    return first, info


def load_source(source):
    path = Path(source)
    if not path.is_file() or path.suffix.lower() not in EXTENSIONS:
        raise ValueError('请选择一张支持的印花图片（PNG、JPG、TIFF、WebP 或 BMP）')
    with Image.open(path) as header:
        checked_size(header.size, '原图')
    return engine.load_image(path, preserve_alpha=True)


def process_file(source, settings):
    with load_source(source) as image:
        return process_image(image, settings, source_key=str(source))


def process_file_outputs(source, settings):
    with load_source(source) as image:
        return process_image_outputs(image, settings, source_key=str(source))


def ensure_manifest(root):
    path = Path(root) / 'adjust-manifest.json'
    if not path.exists() or json.loads(path.read_text(encoding='utf-8')) != MANIFEST:
        write_json(path, MANIFEST)
    return path


class Renderer:
    def __init__(self, manifest):
        self.data = json.loads(Path(manifest).read_text(encoding='utf-8'))
        if self.data != MANIFEST:
            raise ValueError('印花调整批次版本无效，请新建批次')

    def render(self, source, settings):
        image, _ = process_file(source, settings)
        yield self.data['scenes'][0]['name'], image


def unique_dir(parent, prefix='印花调整'):
    label = '印花调整' if not prefix or prefix == '高速套图' else prefix
    return engine.unique_dir(parent, label)


def batch(manifest, input_folder, output_folder, settings, limit=0, resume=None,
          control=None, progress=lambda *args: None, workers=2):
    from parallel_batch import run_batch
    return run_batch(sys.modules[__name__], manifest, input_folder, output_folder, settings,
                     limit=limit, resume=resume, control=control, progress=progress, workers=workers)

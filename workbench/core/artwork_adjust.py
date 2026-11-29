"""Standalone artwork preparation; source files are never modified."""
import copy
import json
import math
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter, ImageDraw
import engine
from export_naming import checked_naming
from image_export import resize_canvas

MAX_EDGE = 8192
MAX_PIXELS = 32_000_000
DEFAULT_SETTINGS = {
    'trim': 'transparent', 'padding': 0, 'size_mode': 'original', 'unit': 'px',
    'width': 0, 'height': 0, 'fit': 'contain', 'ppi': 300, 'quality': 100,
    'format': 'png', 'sharpen': 0,
    'naming': {'folder': '{name}', 'image': '{name}', 'start': 1},
    'input_layout': 'flat', 'input_exclude': [],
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


def checked_size(size, label='输出'):
    width, height = size
    if min(width, height) < 1 or max(width, height) > MAX_EDGE or width * height > MAX_PIXELS:
        raise ValueError(label + '尺寸每边应为 1～8192 像素，总像素不能超过 3200 万')
    return int(width), int(height)


def _pixels(value, settings):
    divisor = {'px': None, 'cm': 2.54, 'mm': 25.4}[settings['unit']]
    number = value if divisor is None else value / divisor * settings['ppi']
    if not math.isfinite(number) or number > MAX_EDGE:
        raise ValueError('输出尺寸每边不能超过 8192 像素')
    pixels = round(number)
    if pixels < 1:
        raise ValueError('输出尺寸换算后至少需要 1 像素')
    return pixels


def settings_checked(settings):
    if not isinstance(settings, dict):
        raise ValueError('印花调整设置无效')
    result = copy.deepcopy(DEFAULT_SETTINGS)
    result.update({key: value for key, value in settings.items() if key in result})
    for key, choices in [('trim', ('transparent', 'white', 'cutout', 'none')),
                         ('size_mode', ('original', 'width', 'height', 'box')),
                         ('unit', ('px', 'cm', 'mm')), ('fit', ('contain', 'cover', 'stretch', 'tight')),
                         ('format', ('png', 'jpg'))]:
        if result[key] not in choices:
            raise ValueError('印花调整设置无效：' + key)
    for key, label, low, high in [('padding', '透明边距', 0, MAX_EDGE), ('ppi', 'PPI', 1, 2400),
                                  ('quality', 'JPG 质量', 1, 100), ('sharpen', '锐化强度', 0, 100)]:
        result[key] = _number(result[key], label, low, high, integer=True)
    for key, label in [('width', '宽度'), ('height', '高度')]:
        result[key] = _number(result[key], label)
    result['naming'] = checked_naming(result['naming'], safe_name)
    # Every image is one independent output, including names such as left/right.
    result['input_layout'] = 'flat'
    result['input_exclude'] = []
    mode = result['size_mode']
    requested = {}
    for dimension in ('width', 'height'):
        if mode in (dimension, 'box'):
            requested[dimension] = _pixels(result[dimension], result)
    if mode == 'box':
        checked_size((requested['width'], requested['height']))
    return result


def _target_size(source_size, settings):
    mode = settings['size_mode']
    width, height = source_size
    if mode == 'width':
        target_width = _pixels(settings['width'], settings)
        target = target_width, max(1, round(height * target_width / width))
    elif mode == 'height':
        target_height = _pixels(settings['height'], settings)
        target = max(1, round(width * target_height / height)), target_height
    elif mode == 'box':
        target = _pixels(settings['width'], settings), _pixels(settings['height'], settings)
        if settings['fit'] == 'tight':
            scale = min(target[0] / width, target[1] / height)
            target = max(1, round(width * scale)), max(1, round(height * scale))
    else:
        target = source_size
    return checked_size(target)


def _trim_white_margins(image):
    """Crop visible non-white bounds without altering any retained pixels."""
    left, top, right, bottom = image.width, image.height, 0, 0
    # Scan bounded tiles; a full-size color mask can be expensive at 32 MP.
    for y in range(0, image.height, 256):
        with image.crop((0, y, image.width, min(y + 256, image.height))) as patch:
            tile = np.asarray(patch)
            colors = tile[:, :, :3]
            low, high = colors.min(axis=2), colors.max(axis=2)
            content = (tile[:, :, 3] > 0) & ((low < 250) | ((high - low) > 2))
            rows = np.flatnonzero(content.any(axis=1))
            if rows.size:
                columns = np.flatnonzero(content.any(axis=0))
                top, bottom = min(top, y + int(rows[0])), max(bottom, y + int(rows[-1]) + 1)
                left, right = min(left, int(columns[0])), max(right, int(columns[-1]) + 1)
    bounds = left, top, right, bottom
    # A white-only artwork has no distinguishable margin; keep its full canvas.
    if right > left and bottom > top and bounds != (0, 0, *image.size):
        return image.crop(bounds)
    return image


def _remove_white_background(image):
    """Remove near-white connected to the outside, never enclosed white details."""
    pixels = np.array(image)
    rgb = pixels[:, :, :3]
    low, high = rgb.min(axis=2), rgb.max(axis=2)
    candidates = ((low >= 245) & ((high - low) <= 8)) | (pixels[:, :, 3] == 0)
    # A sentinel border lets a single flood reach every exterior-connected region.
    mask = Image.new('L', (image.width + 2, image.height + 2), 255)
    with Image.fromarray(candidates.astype('uint8') * 255) as inside:
        mask.paste(inside, (1, 1))
    ImageDraw.floodfill(mask, (0, 0), 128)
    with mask.crop((1, 1, image.width + 1, image.height + 1)) as inside:
        background = np.asarray(inside) == 128
        pixels[:, :, 3][background] = 0
    mask.close()
    # Soften only the near-white rim touching removed background. Interior snow
    # remains unchanged; undo the white matte on these partly covered pixels.
    with Image.fromarray(background.astype('uint8') * 255) as removed:
        with removed.filter(ImageFilter.MaxFilter(3)) as expanded:
            rim = (np.asarray(expanded) > 0) & ~background & (low > 225) & ((high - low) <= 12)
    coverage = np.clip((245.0 - low[rim].astype('float32')) / 20.0, 0, 1)
    pixels[:, :, 3][rim] = np.rint(pixels[:, :, 3][rim] * coverage).astype('uint8')
    colors = pixels[:, :, :3][rim].astype('float32')
    pixels[:, :, :3][rim] = np.clip((colors - 255 * (1 - coverage[:, None])) / np.maximum(coverage[:, None], .001), 0, 255).astype('uint8')
    result = Image.fromarray(pixels)
    with result.getchannel('A') as alpha:
        bounds = alpha.getbbox()
    if bounds is None:
        result.close()
        raise ValueError('去白底后没有可识别的印花，请改用保留原画布')
    cropped = result.crop(bounds)
    result.close()
    return cropped


def process_image(image, settings):
    """Return a new RGBA image and full-size metadata, leaving input untouched.

    Padding is measured in source pixels, after trimming and before resizing.
    White trimming only crops the outer rectangle; white subjects stay opaque.
    """
    settings = settings_checked(settings)
    checked_size(image.size, '原图')
    info = {'source_size': list(image.size)}
    current = image.convert('RGBA')
    try:
        with current.getchannel('A') as alpha:
            bounds = alpha.getbbox()
        if bounds is None:
            raise ValueError('印花图片完全透明，没有可处理的内容')
        if settings['trim'] == 'transparent':
            cropped = current.crop(bounds)
        elif settings['trim'] == 'white':
            cropped = _trim_white_margins(current)
        elif settings['trim'] == 'cutout':
            cropped = _remove_white_background(current)
        else:
            cropped = current
        if cropped is not current:
            current.close()
            current = cropped
        info['cropped_size'] = list(current.size)
        padding = settings['padding']
        padded_size = checked_size((current.width + padding * 2, current.height + padding * 2), '加边距后')
        target = _target_size(padded_size, settings)
        if padding:
            padded = Image.new('RGBA', padded_size)
            padded.paste(current, (padding, padding))
            current.close()
            current = padded
        info['padded_size'] = list(padded_size)
        if current.size != target:
            fit = settings['fit'] if settings['size_mode'] == 'box' else 'stretch'
            if fit == 'tight':
                fit = 'stretch'
            resized = resize_canvas(current, target, fit=fit, format='png', resample=Image.Resampling.LANCZOS)
            current.close()
            current = resized
        if settings['sharpen']:
            with current.convert('RGB') as rgb, current.getchannel('A') as alpha:
                sharpened = rgb.filter(ImageFilter.UnsharpMask(radius=1, percent=settings['sharpen'], threshold=2))
                sharpened.putalpha(alpha)
            current.close()
            current = sharpened
        info.update(output_size=list(current.size), width=current.width, height=current.height, ppi=settings['ppi'])
        result, current = current, None
        return result, info
    finally:
        if current is not None:
            current.close()


def load_source(source):
    path = Path(source)
    if not path.is_file() or path.suffix.lower() not in EXTENSIONS:
        raise ValueError('请选择一张支持的印花图片（PNG、JPG、TIFF、WebP 或 BMP）')
    with Image.open(path) as header:
        checked_size(header.size, '原图')
    return engine.load_image(path, preserve_alpha=True)


def process_file(source, settings):
    with load_source(source) as image:
        return process_image(image, settings)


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


def unique_dir(parent, prefix):
    return engine.unique_dir(parent, '印花调整')


def batch(manifest, input_folder, output_folder, settings, limit=0, resume=None,
          control=None, progress=lambda *args: None, workers=2):
    from parallel_batch import run_batch
    return run_batch(sys.modules[__name__], manifest, input_folder, output_folder, settings,
                     limit=limit, resume=resume, control=control, progress=progress, workers=workers)

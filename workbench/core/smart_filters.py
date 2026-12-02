"""Read enabled Photoshop smart filters and apply document-space Gaussian blur."""
import math

from PIL import Image, ImageFilter
from psd_tools.constants import Compression, Tag


GAUSSIAN_BLUR = 1198747202  # GsnB
PERSPECTIVE_WARP = 640
FILTER_BLOCKS = (Tag.FILTER_EFFECTS1, Tag.FILTER_EFFECTS2, Tag.FILTER_EFFECTS3)


def _filter_masks(layer, descriptor):
    """Find this placed instance's mask, including document-level FEid records."""
    placed = descriptor.get(b'placed')
    identifier = str(getattr(placed, 'value', placed)).rstrip('\x00')
    document = getattr(layer, '_psd', None)
    layer_info = getattr(getattr(document, '_record', None), 'layer_and_mask_information', None)
    for blocks, local in ((layer.tagged_blocks, True), (getattr(layer_info, 'tagged_blocks', None), False)):
        if not blocks:
            continue
        for tag in FILTER_BLOCKS:
            if tag not in blocks:
                continue
            effects = blocks.get_data(tag)
            if isinstance(effects, bytes):
                raise ValueError('智能滤镜蒙版记录无法读取')
            for item in effects:
                if local or item.uuid == identifier:
                    yield item


def _check_filter_mask(layer, descriptor, fx, size):
    if not bool(fx.get(b'filterMaskEnable', True)):
        return
    from psd_tools.compression import decompress
    white_outside = bool(fx.get(b'filterMaskExtendWithWhite', True))
    for item in _filter_masks(layer, descriptor):
        mask = item.extra
        if mask is None or not mask.is_written:
            continue
        top, left, bottom, right = mask.rectangle
        width, height = right - left, bottom - top
        covers_document = left <= 0 and top <= 0 and right >= size[0] and bottom >= size[1]
        if not white_outside and not covers_document:
            raise ValueError('暂不支持局部智能滤镜蒙版，请在副本中停用该滤镜蒙版')
        if width == 0 or height == 0:
            continue
        if item.depth != 8 or min(width, height) < 0 or width * height > 40_000_000:
            raise ValueError('智能滤镜蒙版尺寸或位深无法处理')
        # Photoshop uses 32-bit RLE row lengths inside FEid, including in a PSD.
        pixels = decompress(mask.data, Compression(mask.compression), width, height, 8, version=2)
        if len(pixels) != width * height or pixels.count(255) != len(pixels):
            raise ValueError('暂不支持局部智能滤镜蒙版，请在副本中停用该滤镜蒙版')


def parse(layer, descriptor, size):
    """Return a Gaussian specification or a validated perspective panel list."""
    fx = descriptor.get(b'filterFX')
    if fx is None:
        if any(tag in layer.tagged_blocks for tag in FILTER_BLOCKS):
            raise ValueError('缺少产品层智能滤镜参数')
        return None, None
    if not bool(fx.get(b'enab', True)):
        return None, None
    if b'filterFXList' not in fx:
        raise ValueError('产品层智能滤镜列表无法读取')
    enabled = [entry for entry in fx[b'filterFXList'] if bool(entry.get(b'enab', True))]
    if not enabled:
        return None, None
    if len(enabled) != 1:
        raise ValueError('暂不支持多个启用的智能滤镜叠加')
    effect = enabled[0]
    kind = int(effect.get(b'filterID', -1))
    if kind not in (GAUSSIAN_BLUR, PERSPECTIVE_WARP):
        raise ValueError(f'暂不支持此智能滤镜（ID {kind}）')
    options = effect.get(b'blendOptions', {})
    mode = options.get(b'Md  ', b'Nrml')
    if getattr(mode, 'enum', mode) not in (b'Nrml', b'norm'):
        raise ValueError('产品层智能滤镜仅支持普通混合模式')
    opacity = float(options.get(b'Opct', 100))
    if not 0 <= opacity <= 100:
        raise ValueError('智能滤镜不透明度无效')
    _check_filter_mask(layer, descriptor, fx, size)
    parameters = effect.get(b'Fltr', {})
    if kind == GAUSSIAN_BLUR:
        radius_value = parameters.get(b'Rds ')
        if radius_value is None or getattr(radius_value, 'unit', b'#Pxl') != b'#Pxl':
            raise ValueError('缺少高斯模糊像素半径')
        radius = float(radius_value)
        if not math.isfinite(radius) or not 0 <= radius <= 1000:
            raise ValueError('高斯模糊半径无效或超过 1000 像素')
        return {'radius': radius, 'opacity': opacity / 100}, None
    if opacity != 100:
        raise ValueError('透视变形智能滤镜目前需要 100% 不透明度')
    from perspective_filter import parse_panels
    return None, parse_panels(parameters)


def gaussian_blur(image, settings):
    radius, opacity = settings['radius'], settings['opacity']
    if radius == 0 or opacity == 0:
        return image
    # Blur color times alpha so transparent artwork does not acquire a dark rim.
    original = image.convert('RGBa')
    blurred = original.filter(ImageFilter.GaussianBlur(radius))
    if opacity < 1:
        blurred = Image.blend(original, blurred, opacity)
    return blurred.convert('RGBA')

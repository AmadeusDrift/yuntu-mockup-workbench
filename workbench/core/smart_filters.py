"""Read enabled Photoshop smart filters and apply document-space Gaussian blur or Curves."""
import math
import numbers

import numpy as np
from PIL import Image, ImageFilter
from psd_tools.constants import Compression, Tag

from tone_adjustments import _natural_cubic_spline


GAUSSIAN_BLUR = 1198747202  # GsnB
PERSPECTIVE_WARP = 640
CURVES = 1131574899  # Crvs
FILTER_BLOCKS = (Tag.FILTER_EFFECTS1, Tag.FILTER_EFFECTS2, Tag.FILTER_EFFECTS3)
_CURVE_CHANNELS = {
    b'Cmps': 0,
    b'Rd  ': 1,
    b'Grn ': 2,
    b'Bl  ': 3,
}
_DOMAIN = np.arange(256, dtype=np.float64)


def _curve_number(value, label):
    if isinstance(value, bool):
        raise ValueError(f'{label}无效')
    if not isinstance(value, numbers.Real):
        try:
            value = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{label}无效') from exc
    else:
        value = float(value)
    if not math.isfinite(value) or not 0 <= value <= 255:
        raise ValueError(f'{label}超出 [0, 255] 范围')
    return value


def _as_list(value, label, allow_bytes=False):
    if value is None or isinstance(value, str) or (not allow_bytes and isinstance(value, (bytes, bytearray))) or hasattr(value, 'get'):
        raise ValueError(f'{label}无效')
    try:
        return list(value)
    except TypeError as exc:
        raise ValueError(f'{label}无效') from exc


def _parse_curves_lut(parameters, opacity):
    if not hasattr(parameters, 'get'):
        raise ValueError('曲线智能滤镜参数无法读取')
    raw_adjs = parameters.get(b'Adjs')
    adjs = _as_list(raw_adjs, '曲线智能滤镜通道列表') if raw_adjs is not None else []
    if not adjs:
        preset = parameters.get(b'presetKind')
        if getattr(preset, 'enum', preset) == b'presetKindDefault':
            return [list(range(256)) for _ in range(3)]
        raise ValueError('曲线智能滤镜缺少曲线参数')
    tables = {}
    for adj in adjs:
        if not hasattr(adj, 'get'):
            raise ValueError('曲线智能滤镜通道记录无效')
        ref = _as_list(adj.get(b'Chnl'), '曲线智能滤镜通道信息')
        if len(ref) != 1:
            raise ValueError('曲线智能滤镜通道信息无效')
        channel_enum = getattr(ref[0], 'enum', ref[0])
        if channel_enum not in _CURVE_CHANNELS:
            raise ValueError('曲线智能滤镜仅支持 RGB 及单色通道')
        channel = _CURVE_CHANNELS[channel_enum]
        if channel in tables:
            raise ValueError('曲线智能滤镜通道记录重复')
        has_points = b'Crv ' in adj
        has_map = b'Mp  ' in adj
        if has_points and has_map:
            raise ValueError('曲线智能滤镜格式无法识别')
        if has_points:
            points = _as_list(adj[b'Crv '], '曲线智能滤镜控制点')
            if not 2 <= len(points) <= 19:
                raise ValueError('曲线智能滤镜必须包含 2 至 19 个控制点')
            xs, ys = [], []
            for point in points:
                if not hasattr(point, 'get') or b'Hrzn' not in point or b'Vrtc' not in point:
                    raise ValueError('曲线智能滤镜控制点格式无效')
                xs.append(_curve_number(point[b'Hrzn'], '曲线控制点输入'))
                ys.append(_curve_number(point[b'Vrtc'], '曲线控制点输出'))
            xs = np.array(xs, dtype=np.float64)
            ys = np.array(ys, dtype=np.float64)
            if np.any(np.diff(xs) <= 0):
                raise ValueError('曲线智能滤镜控制点必须严格递增')
            values = _natural_cubic_spline(xs, ys, np.clip(_DOMAIN, xs[0], xs[-1])).clip(0, 255)
        elif has_map:
            mapping = _as_list(adj[b'Mp  '], '曲线智能滤镜映射', allow_bytes=True)
            if len(mapping) != 256:
                raise ValueError('曲线智能滤镜映射必须包含 256 个值')
            values = np.array([_curve_number(v, '曲线映射值') for v in mapping], dtype=np.float64)
        else:
            raise ValueError('曲线智能滤镜缺少曲线控制点')
        tables[channel] = values
    master = tables.get(0)
    weight = opacity / 100.0
    luts = []
    for channel in (1, 2, 3):
        values = tables.get(channel, _DOMAIN)
        if master is not None:
            indices = np.floor(np.clip(values, 0, 255) + 1e-7).astype(np.uint8)
            values = master[indices]
        if weight < 1.0:
            values = _DOMAIN * (1.0 - weight) + values * weight
        luts.append(np.rint(np.clip(values, 0, 255)).astype(np.uint8).tolist())
    return luts


def _checked_blend_opacity(effect):
    options = effect.get(b'blendOptions', {})
    mode = options.get(b'Md  ', b'Nrml')
    if getattr(mode, 'enum', mode) not in (b'Nrml', b'norm'):
        raise ValueError('产品层智能滤镜仅支持普通混合模式')
    opacity = float(options.get(b'Opct', 100))
    if not math.isfinite(opacity) or not 0 <= opacity <= 100:
        raise ValueError('智能滤镜不透明度无效')
    return opacity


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
    """Return a Gaussian specification, a validated perspective panel list, or Curves RGB LUTs."""
    fx = descriptor.get(b'filterFX')
    if fx is None:
        if any(tag in layer.tagged_blocks for tag in FILTER_BLOCKS):
            raise ValueError('缺少产品层智能滤镜参数')
        return None, None, None
    if not bool(fx.get(b'enab', True)):
        return None, None, None
    if b'filterFXList' not in fx:
        raise ValueError('产品层智能滤镜列表无法读取')
    enabled = [entry for entry in fx[b'filterFXList'] if bool(entry.get(b'enab', True))]
    if not enabled:
        return None, None, None
    kinds = [int(entry.get(b'filterID', -1)) for entry in enabled]
    if len(enabled) != 1:
        if all(kind == CURVES for kind in kinds):
            _check_filter_mask(layer, descriptor, fx, size)
            composed = [list(range(256)) for _ in range(3)]
            for entry in enabled:
                opacity = _checked_blend_opacity(entry)
                step = _parse_curves_lut(entry.get(b'Fltr', {}), opacity)
                composed = [[step[c][v] for v in composed[c]] for c in range(3)]
            return None, None, composed
        raise ValueError('暂不支持多个启用的智能滤镜叠加')
    effect = enabled[0]
    kind = kinds[0]
    if kind not in (GAUSSIAN_BLUR, PERSPECTIVE_WARP, CURVES):
        raise ValueError(f'暂不支持此智能滤镜（ID {kind}）')
    opacity = _checked_blend_opacity(effect)
    _check_filter_mask(layer, descriptor, fx, size)
    parameters = effect.get(b'Fltr', {})
    if kind == GAUSSIAN_BLUR:
        radius_value = parameters.get(b'Rds ')
        if radius_value is None or getattr(radius_value, 'unit', b'#Pxl') != b'#Pxl':
            raise ValueError('缺少高斯模糊像素半径')
        radius = float(radius_value)
        if not math.isfinite(radius) or not 0 <= radius <= 1000:
            raise ValueError('高斯模糊半径无效或超过 1000 像素')
        return {'radius': radius, 'opacity': opacity / 100}, None, None
    if kind == CURVES:
        return None, None, _parse_curves_lut(parameters, opacity)
    if opacity != 100:
        raise ValueError('透视变形智能滤镜目前需要 100% 不透明度')
    from perspective_filter import parse_panels
    return None, parse_panels(parameters), None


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

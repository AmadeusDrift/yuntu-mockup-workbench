"""Shared canvas sizing and file encoding for mockups and standalone prints."""
import io
from PIL import Image, ImageOps


def resize_canvas(image, target, fit='contain', format='png', resample=None):
    resample = Image.Resampling.BICUBIC if resample is None else resample
    if fit == 'cover':
        return ImageOps.fit(image, target, resample, centering=(0.5, 0.5)).convert('RGBA')
    if fit == 'stretch':
        return image.resize(target, resample).convert('RGBA')
    if fit != 'contain':
        raise ValueError('尺寸适配方式无效')
    # Match ImageOps.contain rounding, but keep thin artwork at least one pixel.
    if image.width / image.height > target[0] / target[1]:
        fitted_size = (target[0], max(1, round(image.height / image.width * target[0])))
    else:
        fitted_size = (max(1, round(image.width / image.height * target[1])), target[1])
    fitted = image.resize(fitted_size, resample)
    output = Image.new('RGBA', target, (255, 255, 255, 255) if format == 'jpg' else (0, 0, 0, 0))
    output.paste(fitted, ((target[0] - fitted.width) // 2, (target[1] - fitted.height) // 2))
    fitted.close()
    return output


def export_pixels(image, format):
    if format in ('png', 'webp'):
        return image.convert('RGBA')
    if format != 'jpg':
        raise ValueError('导出格式无效')
    rgba = image.convert('RGBA')
    white = Image.new('RGB', image.size, 'white')
    white.paste(rgba, mask=rgba.getchannel('A'))
    rgba.close()
    return white


def _encode_once(encoded, fmt, quality, ppi):
    buf = io.BytesIO()
    options = dict(dpi=(ppi, ppi))
    if fmt == 'jpg':
        encoded.save(buf, format='JPEG', quality=quality, subsampling=0 if quality >= 90 else 2, **options)
    elif fmt == 'webp':
        encoded.save(buf, format='WEBP', quality=quality, method=4)
    elif fmt == 'png':
        encoded.save(buf, format='PNG', **options)
    else:
        raise ValueError('导出格式无效')
    return buf.getvalue()


def encode_image_bytes(image, fmt, *, quality=95, ppi=300, max_file_size_kb=0):
    """Encode image to bytes with optional binary-search quality cap for JPG/WebP.

    Returns (data, effective_quality, size_limit_exceeded).
    """
    quality = max(1, min(100, int(quality)))
    limit_bytes = max(0, int(max_file_size_kb or 0)) * 1024
    if fmt == 'jpg' and image.mode == 'RGB' and 'transparency' not in image.info:
        encoded = image
        owns = False
    else:
        encoded = export_pixels(image, fmt)
        owns = True
    try:
        data = _encode_once(encoded, fmt, quality, ppi)
        if not limit_bytes or len(data) <= limit_bytes:
            return data, quality, False
        if fmt not in ('jpg', 'webp'):
            return data, quality, True
        # Binary search highest quality in [1, quality - 1] that fits within limit_bytes.
        lo, hi = 1, max(1, quality - 1)
        best_data = None
        best_q = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = _encode_once(encoded, fmt, mid, ppi)
            if len(candidate) <= limit_bytes:
                best_data = candidate
                best_q = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if best_data is not None:
            return best_data, best_q, False
        floor_data = _encode_once(encoded, fmt, 1, ppi)
        return floor_data, 1, len(floor_data) > limit_bytes
    finally:
        if owns:
            encoded.close()


def save_image(image, path, settings):
    """PNG stays lossless; JPEG/WebP quality controls lossy encoding and optional size cap."""
    fmt = settings['format']
    quality = int(settings.get('quality', 95))
    ppi = int(settings.get('ppi', 300))
    max_kb = int(settings.get('max_file_size_kb', 0) or 0)
    if max_kb > 0 and fmt in ('jpg', 'webp'):
        data, _, _ = encode_image_bytes(image, fmt, quality=quality, ppi=ppi, max_file_size_kb=max_kb)
        if hasattr(path, 'write'):
            path.write(data)
        else:
            with open(path, 'wb') as stream:
                stream.write(data)
        return
    if fmt == 'jpg' and image.mode == 'RGB' and 'transparency' not in image.info:
        image.save(path, format='JPEG', quality=quality, subsampling=0, dpi=(ppi,) * 2)
        return
    with export_pixels(image, fmt) as encoded:
        options = dict(dpi=(ppi,) * 2)
        if fmt == 'jpg':
            encoded.save(path, format='JPEG', quality=quality, subsampling=0, **options)
        elif fmt == 'webp':
            encoded.save(path, format='WEBP', quality=quality, method=4)
        else:
            encoded.save(path, format='PNG', **options)

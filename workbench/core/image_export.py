"""Shared canvas sizing and file encoding for mockups and standalone prints."""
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
    if format == 'png':
        return image.convert('RGBA')
    if format != 'jpg':
        raise ValueError('导出格式无效')
    rgba = image.convert('RGBA')
    white = Image.new('RGB', image.size, 'white')
    white.paste(rgba, mask=rgba.getchannel('A'))
    rgba.close()
    return white


def save_image(image, path, settings):
    """PNG stays lossless; JPEG quality only controls JPEG encoding."""
    if settings['format'] == 'jpg' and image.mode == 'RGB' and 'transparency' not in image.info:
        image.save(path, format='JPEG', quality=settings['quality'], subsampling=0, dpi=(settings['ppi'],)*2)
        return
    with export_pixels(image, settings['format']) as encoded:
        options = dict(dpi=(settings['ppi'],) * 2)
        if settings['format'] == 'jpg':
            encoded.save(path, format='JPEG', quality=settings['quality'], subsampling=0, **options)
        else:
            encoded.save(path, format='PNG', **options)

"""Bounded-memory, straight-alpha compositing in encoded RGB.

Masks, fill opacity and layer opacity must already be folded into source alpha.
RGB multiplication is performed in the supplied encoded colour space, matching
the engine's existing sRGB-pixel compositing convention.
"""
import numpy as np
from PIL import Image, ImageChops

SUPPORTED_MODES = frozenset(('normal', 'multiply', 'screen', 'soft_light', 'darken',
    'lighten', 'overlay', 'hard_light', 'difference', 'exclusion',
    'linear_dodge', 'linear_burn', 'color_dodge', 'color_burn',
    'linear_light', 'vivid_light', 'pin_light', 'hard_mix', 'subtract', 'divide',
    'darker_color', 'lighter_color', 'hue', 'saturation', 'color', 'luminosity'))


def _lum(rgb):
    return (np.float32(0.30) * rgb[:, :, 0:1]
            + np.float32(0.59) * rgb[:, :, 1:2]
            + np.float32(0.11) * rgb[:, :, 2:3])


def _sat(rgb):
    return np.max(rgb, axis=2, keepdims=True) - np.min(rgb, axis=2, keepdims=True)


def _clip_color(rgb):
    lum = _lum(rgb)
    low = np.min(rgb, axis=2, keepdims=True)
    high = np.max(rgb, axis=2, keepdims=True)
    under = low < np.float32(0.0)
    if np.any(under):
        denom = lum - low
        scale = np.divide(lum, denom, out=np.zeros_like(lum), where=denom > np.float32(0.0))
        rgb = np.where(under, lum + (rgb - lum) * scale, rgb)
    over = high > np.float32(1.0)
    if np.any(over):
        denom = high - lum
        scale = np.divide(np.float32(1.0) - lum, denom, out=np.zeros_like(lum), where=denom > np.float32(0.0))
        rgb = np.where(over, lum + (rgb - lum) * scale, rgb)
    return np.clip(rgb, np.float32(0.0), np.float32(1.0))


def _set_lum(rgb, lum):
    return _clip_color(rgb + (lum - _lum(rgb)))


def _set_sat(rgb, sat):
    low = np.min(rgb, axis=2, keepdims=True)
    span = np.max(rgb, axis=2, keepdims=True) - low
    factor = np.divide(sat, span, out=np.zeros_like(span), where=span > np.float32(0.0))
    return (rgb - low) * factor


def composite_rgba(backdrop, source, mode='normal', chunk_rows=128):
    """Return source over backdrop with the requested encoded-RGB blend.

    Both inputs are left unchanged. Normal uses Pillow's compositor. An opaque
    multiply backdrop uses Pillow's C operations; other alpha combinations use
    the general blend-and-source-over equation in bounded NumPy row chunks.
    """
    if mode not in SUPPORTED_MODES:
        raise ValueError('Unsupported blend mode: ' + str(mode))
    if backdrop.size != source.size:
        raise ValueError('Backdrop and source dimensions differ')
    if chunk_rows < 1:
        raise ValueError('chunk_rows must be positive')
    if backdrop.mode != 'RGBA': backdrop = backdrop.convert('RGBA')
    if source.mode != 'RGBA': source = source.convert('RGBA')
    if mode == 'normal':
        return Image.alpha_composite(backdrop, source)
    source_alpha = source.getchannel('A')
    bounds = source_alpha.getbbox()
    if bounds is None:
        return backdrop.copy()
    backdrop_channel = backdrop.getchannel('A')
    backdrop_alpha = backdrop_channel.getextrema()
    if backdrop_alpha == (0, 0):
        # Blending against an absent backdrop keeps the source, rather than
        # multiplying it by the hidden RGB stored under zero backdrop alpha.
        return Image.alpha_composite(backdrop, source)
    whole = bounds == (0, 0, source.width, source.height)
    back_region = backdrop if whole else backdrop.crop(bounds)
    source_region = source if whole else source.crop(bounds)
    if mode == 'multiply' and backdrop_alpha == (255, 255):
        paint = ImageChops.multiply(back_region.convert('RGB'), source_region.convert('RGB')).convert('RGBA')
        paint.putalpha(source_alpha if whole else source_alpha.crop(bounds))
        blended = Image.alpha_composite(back_region, paint)
        if whole: return blended
        output = backdrop.copy(); output.paste(blended, bounds)
        return output

    b = np.asarray(back_region, dtype=np.uint8)
    s = np.asarray(source_region, dtype=np.uint8)
    height, width = b.shape[:2]
    result = np.empty((height, width, 4), dtype=np.uint8)
    for top in range(0, height, chunk_rows):
        bottom = min(height, top + chunk_rows)
        bc = b[top:bottom].astype(np.float32) / 255.0
        sc = s[top:bottom].astype(np.float32) / 255.0
        cb, ab = bc[:, :, :3], bc[:, :, 3:4]
        cs, a = sc[:, :, :3], sc[:, :, 3:4]
        alpha = a + ab * (1.0 - a)
        if mode == 'multiply':
            # Keep the exact evaluation order and rounding of v1-v4 caches.
            premultiplied = cb * ab * (1.0 - a) + cs * a * ((1.0 - ab) + cb * ab)
        else:
            if mode == 'darken':
                blended = np.minimum(cb, cs)
            elif mode == 'screen':
                blended = cb + cs - cb * cs
            elif mode == 'soft_light':
                d = np.where(cb <= 0.25, ((16.0 * cb - 12.0) * cb + 4.0) * cb, np.sqrt(cb))
                blended = np.where(cs <= 0.5, cb - (1.0 - 2.0 * cs) * cb * (1.0 - cb),
                                   cb + (2.0 * cs - 1.0) * (d - cb))
            elif mode == 'lighten': blended = np.maximum(cb, cs)
            elif mode in ('overlay', 'hard_light'):
                condition = cb if mode == 'overlay' else cs
                blended = np.where(condition <= .5, 2*cb*cs, 1-2*(1-cb)*(1-cs))
            elif mode == 'difference': blended = np.abs(cb-cs)
            elif mode == 'exclusion': blended = cb+cs-2*cb*cs
            elif mode == 'linear_dodge': blended = np.minimum(1, cb+cs)
            elif mode == 'linear_burn': blended = np.maximum(0, cb+cs-1)
            elif mode == 'color_dodge':
                blended = np.where(cb == 0, 0, np.minimum(1, np.divide(cb, 1-cs,
                    out=np.ones_like(cb), where=cs < 1)))
            elif mode == 'color_burn':
                blended = np.where(cb == 1, 1, 1-np.minimum(1, np.divide(1-cb, cs,
                    out=np.ones_like(cb), where=cs > 0)))
            elif mode == 'linear_light':
                blended = np.clip(cb + np.float32(2.0) * cs - np.float32(1.0), np.float32(0.0), np.float32(1.0))
            elif mode == 'vivid_light':
                burn = np.float32(1.0) - np.minimum(np.float32(1.0), np.divide(
                    np.float32(1.0) - cb, np.float32(2.0) * cs, out=np.ones_like(cb), where=cs > 0))
                dodge = np.minimum(np.float32(1.0), np.divide(
                    cb, np.float32(2.0) * (np.float32(1.0) - cs), out=np.ones_like(cb), where=cs < 1))
                blended = np.where(cs == 0, np.float32(0.0), np.where(cs == 1, np.float32(1.0),
                    np.where(cs <= np.float32(0.5), burn, dodge)))
            elif mode == 'pin_light':
                blended = np.where(cs <= np.float32(0.5), np.minimum(cb, np.float32(2.0) * cs),
                    np.maximum(cb, np.float32(2.0) * cs - np.float32(1.0)))
            elif mode == 'hard_mix':
                b_u8 = b[top:bottom, :, :3]
                total = b_u8.astype(np.uint16) + s[top:bottom, :, :3].astype(np.uint16)
                blended = np.where((total > 255) | ((total == 255) & (b_u8 > 127)),
                    np.float32(1.0), np.float32(0.0))
            elif mode == 'subtract':
                blended = np.maximum(np.float32(0.0), cb - cs)
            elif mode == 'divide':
                blended = np.where(cb == 0, np.float32(0.0), np.minimum(np.float32(1.0), np.divide(
                    cb, cs, out=np.ones_like(cb), where=cs > 0)))
            elif mode == 'darker_color':
                blended = np.where(_lum(cs) < _lum(cb), cs, cb)
            elif mode == 'lighter_color':
                blended = np.where(_lum(cs) > _lum(cb), cs, cb)
            elif mode == 'hue':
                blended = _set_lum(_set_sat(cs, _sat(cb)), _lum(cb))
            elif mode == 'saturation':
                blended = _set_lum(_set_sat(cb, _sat(cs)), _lum(cb))
            elif mode == 'color':
                blended = _set_lum(cs, _lum(cb))
            elif mode == 'luminosity':
                blended = _set_lum(cb, _lum(cs))
            premultiplied = cb * ab * (1.0 - a) + cs * a * (1.0 - ab) + blended * a * ab
        rgb = np.divide(premultiplied, alpha, out=np.zeros_like(premultiplied), where=alpha > 0)
        result[top:bottom, :, :3] = np.rint(np.clip(rgb, 0.0, 1.0) * 255.0).astype(np.uint8)
        result[top:bottom, :, 3] = np.rint(np.clip(alpha[:, :, 0], 0.0, 1.0) * 255.0).astype(np.uint8)
    blended = Image.fromarray(result, 'RGBA')
    if whole: return blended
    output = backdrop.copy()
    if backdrop_alpha[0] == 0:
        # The former full-frame float kernel zeroed hidden RGB at zero alpha.
        # Preserve those exact bytes, including pixels outside the active area.
        output.paste((0, 0, 0, 0), mask=backdrop_channel.point([255] + [0] * 255))
    output.paste(blended, bounds)
    return output


def blend_pass_through(backdrop, after, mask=None, opacity=255, chunk_rows=128):
    """Interpolate non-isolated pass-through group output back onto backdrop in premultiplied RGBA."""
    if backdrop.size != after.size:
        raise ValueError('Backdrop and group dimensions differ')
    if chunk_rows < 1:
        raise ValueError('chunk_rows must be positive')
    if backdrop.mode != 'RGBA':
        backdrop = backdrop.convert('RGBA')
    if after.mode != 'RGBA':
        after = after.convert('RGBA')
    if opacity <= 0:
        return backdrop.copy()
    if mask is None and opacity >= 255:
        return after.copy()
    if mask is not None:
        mask = mask.convert('L')
        if mask.size != backdrop.size:
            raise ValueError('Mask and canvas dimensions differ')
        bounds = mask.getbbox()
        if bounds is None:
            return backdrop.copy()
    else:
        bounds = (0, 0, backdrop.width, backdrop.height)
    whole = bounds == (0, 0, backdrop.width, backdrop.height)
    back_region = backdrop if whole else backdrop.crop(bounds)
    after_region = after if whole else after.crop(bounds)
    mask_region = None if mask is None else (mask if whole else mask.crop(bounds))
    b = np.asarray(back_region, dtype=np.uint8)
    a = np.asarray(after_region, dtype=np.uint8)
    m = None if mask_region is None else np.asarray(mask_region, dtype=np.uint8)
    height, width = b.shape[:2]
    result = np.empty((height, width, 4), dtype=np.uint8)
    op_scale = np.float32(opacity / 255.0)
    for top in range(0, height, chunk_rows):
        bottom = min(height, top + chunk_rows)
        bc = b[top:bottom].astype(np.float32) / np.float32(255.0)
        ac = a[top:bottom].astype(np.float32) / np.float32(255.0)
        if m is None:
            w = op_scale
        else:
            w = (m[top:bottom, :, None].astype(np.float32) / np.float32(255.0)) * op_scale
        ab, aa = bc[:, :, 3:4], ac[:, :, 3:4]
        alpha = (np.float32(1.0) - w) * ab + w * aa
        premult = (np.float32(1.0) - w) * (bc[:, :, :3] * ab) + w * (ac[:, :, :3] * aa)
        rgb = np.divide(premult, alpha, out=np.zeros_like(premult), where=alpha > 0)
        result[top:bottom, :, :3] = np.rint(np.clip(rgb, 0.0, 1.0) * 255.0).astype(np.uint8)
        result[top:bottom, :, 3] = np.rint(np.clip(alpha[:, :, 0], 0.0, 1.0) * 255.0).astype(np.uint8)
    blended = Image.fromarray(result, 'RGBA')
    if whole:
        return blended
    output = backdrop.copy()
    output.paste(blended, bounds)
    return output

"""Independent bottom '挂钩/hook' PSD layer recognition, calibration, and pure-translation fitting."""
import re
import unicodedata

import numpy as np
from PIL import Image, ImageChops, ImageDraw

_HOOK_EN_RE = re.compile(r'(?:^|[^a-z])hooks?(?:[^a-z]|$)')


def is_hook_layer_name(name):
    """Conservative match for independent bottom hook layers ('挂钩' or word 'hook')."""
    text = unicodedata.normalize('NFKC', str(name or '')).strip().casefold()
    if not text:
        return False
    if '挂钩' in text:
        return True
    return _HOOK_EN_RE.search(text) is not None


def _extract_product_placement(product):
    from psd_tools.constants import Tag
    data = next((product.tagged_blocks.get_data(tag).data for tag in
                 (Tag.SMART_OBJECT_LAYER_DATA1, Tag.SMART_OBJECT_LAYER_DATA2)
                 if tag in product.tagged_blocks), {})
    quad = data.get(b'nonAffineTransform', data.get(b'Trnf'))
    if b'quiltWarp' in data or quad is None or len(quad) != 8 or b'Sz  ' not in data:
        return None
    placement = {
        'quad': [[float(quad[i]), float(quad[i + 1])] for i in range(0, 8, 2)],
        'native_size': [round(float(data[b'Sz  '][key])) for key in (b'Wdth', b'Hght')],
    }
    if data.get(b'warp'):
        from quilt_warp import parse_custom
        try:
            if parse_custom(data, placement['quad'], placement['native_size'], placement['native_size']) is not None:
                return None
        except (AttributeError, KeyError, ValueError, TypeError):
            return None
    fx = data.get(b'filterFX', {})
    if bool(fx.get(b'enab', True)) and any(
            bool(item.get(b'enab', True)) and int(item.get(b'filterID', -1)) == 640
            for item in fx.get(b'filterFXList', ())):
        return None
    return placement


def hook_bindings(layers, compiler):
    """Pair independent visible sibling hook layers with one selected PRODUCT smart object."""
    from psd_tools.constants import BlendMode
    layers = list(layers)
    selected = getattr(compiler, 'target_layer_ids', None)

    def is_target(layer):
        return id(layer) in selected if selected is not None else layer.name == compiler.product_name

    candidates = [
        layer for i, layer in enumerate(layers)
        if layer.visible and not is_target(layer) and layer.kind in ('pixel', 'smartobject')
        and is_hook_layer_name(layer.name) and not layer.clipping
        and (i + 1 == len(layers) or not layers[i + 1].clipping)
        and layer.blend_mode == BlendMode.NORMAL and layer.fill_opacity == 255
        and not layer.has_vector_mask() and not layer.has_effects()
    ]
    if not candidates:
        return {}
    products = [layer for layer in layers if layer.visible and is_target(layer) and layer.kind == 'smartobject']
    if len(products) != 1 or products[0].clipping:
        return {}
    product = products[0]
    placement = _extract_product_placement(product)
    if placement is None:
        return {}
    return {id(layer): (product, placement) for layer in candidates}


def calibrate_bottom_hook(hook_bitmap, hook_origin, product_bitmap=None, product_origin=(0, 0), *, product_quad=None):
    """Calibrate hook horizontal fraction, top anchor, and overlap against original product bottom."""
    hook_alpha = np.asarray(hook_bitmap.convert('RGBA').getchannel('A')) >= 32
    if not hook_alpha.any():
        return None
    h_rows = np.flatnonzero(hook_alpha.any(axis=1))
    h_cols = np.flatnonzero(hook_alpha.any(axis=0))
    if h_rows.size < 2 or h_cols.size < 2:
        return None
    hook_top_local = int(h_rows[0])
    hook_bottom_local = int(h_rows[-1])
    hook_height = max(1, hook_bottom_local - hook_top_local + 1)
    top_band_end = min(hook_alpha.shape[0], hook_top_local + max(2, round(hook_height * 0.18)))
    top_band = hook_alpha[hook_top_local:top_band_end]
    top_xs = np.nonzero(top_band)[1]
    hook_cx_local = float(np.median(top_xs)) if top_xs.size else float(np.median(h_cols))

    hx_scene = float(hook_origin[0]) + hook_cx_local
    htop_scene = float(hook_origin[1]) + hook_top_local

    # Determine original product visible bounds & bottom edge at hook x
    p_left = p_right = p_top = p_bottom = None
    product_bottom_at_x = None
    if product_bitmap is not None:
        p_alpha = np.asarray(product_bitmap.convert('RGBA').getchannel('A')) >= 32
        if p_alpha.any():
            p_rows = np.flatnonzero(p_alpha.any(axis=1))
            p_cols = np.flatnonzero(p_alpha.any(axis=0))
            ox, oy = float(product_origin[0]), float(product_origin[1])
            p_left = ox + int(p_cols[0])
            p_right = ox + int(p_cols[-1]) + 1
            p_top = oy + int(p_rows[0])
            p_bottom = oy + int(p_rows[-1]) + 1
            local_x = int(round(hx_scene - ox))
            half_win = max(2, round((int(p_cols[-1]) - int(p_cols[0])) * 0.04))
            x0 = max(0, local_x - half_win)
            x1 = min(p_alpha.shape[1], local_x + half_win + 1)
            if x1 > x0 and p_alpha[:, x0:x1].any():
                ys = np.flatnonzero(p_alpha[:, x0:x1].any(axis=1))
                product_bottom_at_x = oy + int(ys[-1]) + 1
            else:
                product_bottom_at_x = p_bottom
    if p_left is None and product_quad is not None:
        arr = np.asarray(product_quad, dtype=float)
        p_left, p_top = float(arr[:, 0].min()), float(arr[:, 1].min())
        p_right, p_bottom = float(arr[:, 0].max()), float(arr[:, 1].max())
        product_bottom_at_x = p_bottom
    if p_left is None or p_right <= p_left:
        return None

    x_fraction = float(np.clip((hx_scene - p_left) / max(1.0, p_right - p_left), 0.02, 0.98))
    raw_overlap = float(product_bottom_at_x - htop_scene)
    overlap = float(np.clip(raw_overlap, -20.0, hook_height * 0.65))
    return {
        'x_fraction': round(x_fraction, 6),
        'overlap': round(overlap, 4),
        'hook_cx_local': round(hook_cx_local, 4),
        'hook_top_local': round(float(hook_top_local), 4),
        'hook_height': round(float(hook_height), 4),
    }


def _classify_hook_mask(mask, layer):
    """Distinguish a local hook-attached pixel mask (moves with hook) from a broad scene foreground mask."""
    arr = np.asarray(mask)
    bg_val = int(np.median([arr[0, 0], arr[0, -1], arr[-1, 0], arr[-1, -1]]))
    if bg_val < 128:
        # Dark-background reveal mask is inherently local to the hook pixels.
        return 'local', bg_val
    bbox = None
    layer_mask = getattr(layer, 'mask', None)
    if layer_mask is not None and getattr(layer_mask, 'bbox', None):
        bbox = layer_mask.bbox
    if bbox is None:
        diff = arr != bg_val
        if not diff.any():
            return 'local', bg_val
        ys = np.flatnonzero(diff.any(axis=1))
        xs = np.flatnonzero(diff.any(axis=0))
        bbox = (int(xs[0]), int(ys[0]), int(xs[-1]) + 1, int(ys[-1]) + 1)
    mw = max(0, bbox[2] - bbox[0])
    mh = max(0, bbox[3] - bbox[1])
    lw = max(1, int(getattr(layer, 'width', 0) or 1))
    lh = max(1, int(getattr(layer, 'height', 0) or 1))
    if mw <= max(lw * 2.0, 64) and mh <= max(lh * 2.0, 64):
        return 'local', bg_val
    return 'scene', bg_val


def _shift_mask(mask, dx, dy, *, fill=0):
    """Translate an 'L' channel mask by (dx, dy) pixels, filling uncovered border with `fill`."""
    dx, dy = int(dx), int(dy)
    if dx == 0 and dy == 0:
        return mask
    w, h = mask.size
    shifted = Image.new('L', (w, h), int(fill))
    sx0 = max(0, -dx)
    sy0 = max(0, -dy)
    dx0 = max(0, dx)
    dy0 = max(0, dy)
    cw = min(w - sx0, w - dx0)
    ch = min(h - sy0, h - dy0)
    if cw > 0 and ch > 0:
        crop = mask.crop((sx0, sy0, sx0 + cw, sy0 + ch))
        try:
            shifted.paste(crop, (dx0, dy0))
        finally:
            crop.close()
    return shifted


def compile_bottom_hook(compiler, layer, size, label, binding, blend_if=None, *, with_original=False):
    if binding is None or blend_if:
        return None
    bitmap = layer.topil()
    if bitmap is None:
        return None
    bitmap = bitmap.convert('RGBA')
    product, placement = binding
    original_mask = compiler.mask(layer, size, label, include_vector=False)
    mask_mode = None
    mask_bg = 0
    cal_bitmap = bitmap
    if original_mask is not None:
        mask_mode, mask_bg = _classify_hook_mask(original_mask, layer)
        if mask_mode == 'local':
            # Calibrate against the masked visible pixels of the hook.
            local_canvas = Image.new('RGBA', size)
            _composite_offset(local_canvas, bitmap, (layer.left, layer.top))
            local_canvas.putalpha(ImageChops.multiply(local_canvas.getchannel('A'), original_mask))
            x0, y0 = int(layer.left), int(layer.top)
            bw, bh = bitmap.size
            cx0, cy0 = max(0, x0), max(0, y0)
            cx1, cy1 = min(size[0], x0 + bw), min(size[1], y0 + bh)
            if cx1 > cx0 and cy1 > cy0:
                cal_bitmap = Image.new('RGBA', (bw, bh))
                sub = local_canvas.crop((cx0, cy0, cx1, cy1))
                cal_bitmap.paste(sub, (cx0 - x0, cy0 - y0))
                sub.close()
            local_canvas.close()
    prod_img = None
    prod_origin = (0, 0)
    try:
        prod_img = product.topil()
        prod_origin = (getattr(product, 'left', 0), getattr(product, 'top', 0))
    except Exception:
        prod_img = None
    calibration = calibrate_bottom_hook(
        cal_bitmap, (layer.left, layer.top),
        product_bitmap=prod_img, product_origin=prod_origin,
        product_quad=placement.get('quad'),
    )
    if cal_bitmap is not bitmap:
        cal_bitmap.close()
    if prod_img is not None:
        prod_img.close()
    if calibration is None:
        bitmap.close()
        return None

    op = {
        'kind': 'bottom_hook',
        'asset': compiler.asset(bitmap),
        'bitmap_size': list(bitmap.size),
        'origin': [layer.left, layer.top],
        'opacity': layer.opacity,
        'blend': 'normal',
        'calibration': calibration,
        'product': dict(placement),
    }
    fixed = None
    if original_mask is not None or with_original:
        fixed = Image.new('RGBA', size)
        _composite_offset(fixed, bitmap, (layer.left, layer.top))
    if original_mask is not None:
        fixed.putalpha(ImageChops.multiply(fixed.getchannel('A'), original_mask))
        op['hook_mask'] = compiler.asset(original_mask)
        op['hook_mask_mode'] = mask_mode
        op['hook_mask_bg'] = mask_bg
        if not with_original:
            op['fixed_asset'] = compiler.asset(fixed)
    product_mask = compiler.mask(product, size, product.name)
    if product_mask is not None:
        op['product_mask'] = compiler.asset(product_mask)
    return (op, fixed) if with_original else op


def scale_bottom_hook(op, factor):
    if op.get('kind') != 'bottom_hook':
        return
    width, height = op.get('bitmap_size', (0, 0))
    sx = max(1, round(width * factor)) / width if width else factor
    sy = max(1, round(height * factor)) / height if height else factor
    if width and height:
        op['bitmap_size'] = [max(1, round(width * factor)), max(1, round(height * factor))]
    op['origin'] = [value * factor for value in op['origin']]
    op['product']['quad'] = [[x * factor, y * factor] for x, y in op['product']['quad']]
    cal = op.get('calibration')
    if isinstance(cal, dict):
        cal['overlap'] = cal['overlap'] * sy
        cal['hook_cx_local'] = cal['hook_cx_local'] * sx
        cal['hook_top_local'] = cal['hook_top_local'] * sy
        cal['hook_height'] = cal['hook_height'] * sy


def locate_bottom_contact(mask, x_fraction):
    """Find the lowest solid pixel edge along x_fraction (with nearest solid column fallback).

    Returns (contact_x, contact_bottom_y, contact_top_y) in mask pixel coordinates.
    """
    rows = np.flatnonzero(mask.any(axis=1))
    cols = np.flatnonzero(mask.any(axis=0))
    if rows.size < 2 or cols.size < 2:
        raise ValueError('印花可见轮廓太小，无法贴合底部挂钩')
    left, right = int(cols[0]), int(cols[-1])
    top, bottom = int(rows[0]), int(rows[-1])
    span_x = max(1, right - left)
    span_y = max(1, bottom - top)

    # Filter out single-pixel stray specks vertically
    padded = np.pad(mask.astype(np.uint8), ((1, 1), (0, 0)))
    stable = mask & ((padded[:-2] + padded[1:-1] + padded[2:]) >= 2)
    usable = stable.sum(axis=0) >= max(2, int(span_y * 0.015))
    if not usable.any():
        stable, usable = mask, mask.any(axis=0)

    xs = np.flatnonzero(usable)
    preferred = left + span_x * float(np.clip(x_fraction, 0.0, 1.0))
    near = xs[np.abs(xs - preferred) <= max(2.0, span_x * 0.12)]
    if not near.size:
        near = xs
    bottom_surface = mask.shape[0] - 1 - np.argmax(stable[::-1], axis=0)
    top_surface = np.argmax(stable, axis=0)

    # Prefer columns closest to x_fraction while slightly favoring the lower solid edge
    dist_cost = np.abs(near - preferred) / span_x
    depth_bonus = (bottom - bottom_surface[near]) / span_y * 0.10
    chosen_x = int(near[int(np.argmin(dist_cost + depth_bonus))])
    chosen_bottom = int(bottom_surface[chosen_x])
    chosen_top = int(top_surface[chosen_x])
    return chosen_x + 0.5, chosen_bottom + 1.0, float(chosen_top)


def _composite_offset(canvas, patch, dest):
    """Alpha-composite patch onto canvas supporting negative or out-of-bounds dest coordinates."""
    dx, dy = int(round(dest[0])), int(round(dest[1]))
    cw, ch = canvas.size
    pw, ph = patch.size
    sx0 = max(0, -dx)
    sy0 = max(0, -dy)
    dx0 = max(0, dx)
    dy0 = max(0, dy)
    copy_w = min(pw - sx0, cw - dx0)
    copy_h = min(ph - sy0, ch - dy0)
    if copy_w <= 0 or copy_h <= 0:
        return
    if sx0 == 0 and sy0 == 0 and copy_w == pw and copy_h == ph:
        canvas.alpha_composite(patch, dest=(dx0, dy0))
    else:
        sub = patch.crop((sx0, sy0, sx0 + copy_w, sy0 + copy_h))
        try:
            canvas.alpha_composite(sub, dest=(dx0, dy0))
        finally:
            sub.close()


def compute_hook_position(target_x, target_bottom_y, target_top_y, calibration):
    """Pure translation (never scales/distorts hook) with top-breakthrough clamping."""
    cx_local = float(calibration['hook_cx_local'])
    top_local = float(calibration['hook_top_local'])
    overlap = float(calibration['overlap'])
    new_x = round(float(target_x) - cx_local)
    raw_hook_top = float(target_bottom_y) - overlap
    # Clamp so the hook's top edge never breaks through above the artwork's top edge.
    min_safe_top = float(target_top_y) + 2.0
    clamped_top = max(raw_hook_top, min_safe_top)
    new_y = round(clamped_top - top_local)
    return new_x, new_y


def render_bottom_hook(renderer, op, size, artwork, context, settings, prepared):
    """Render independent bottom hook layer via pure translation onto new artwork silhouette bottom."""
    import accessory
    import engine

    bitmap = renderer.assets[op['asset']]
    canvas = Image.new('RGBA', size)
    if not context.get('match_hook'):
        if op.get('fixed_asset'):
            return renderer.assets[op['fixed_asset']].copy()
        _composite_offset(canvas, bitmap, op['origin'])
        return canvas

    product = op['product']
    native = tuple(product['native_size'])
    _, fitted, pre, mode, crop = accessory._layout(artwork, native, settings, prepared)
    projection = np.asarray([*engine.coefficients(product['quad'], native), 1.0]).reshape(3, 3)
    world = np.linalg.inv(projection) @ accessory._placement(native, settings) @ fitted @ pre

    # Project artwork silhouette onto scene grid (<=512px) to locate exact visible bottom contour
    source = context['source']
    pad = context['pad']
    source_to_plane = world @ accessory._translate(pad, pad)
    alpha = source.getchannel('A') if source.mode == 'RGBA' else source.convert('RGBA').getchannel('A')
    if crop:
        l, t = max(0, crop[0] - pad), max(0, crop[1] - pad)
        r, b = min(source.width, crop[2] - pad), min(source.height, crop[3] - pad)
        if r <= l or b <= t:
            raise ValueError('裁切后没有可用于贴合底部挂钩的印花轮廓')
        alpha = alpha.crop((l, t, r, b))
        source_to_plane = source_to_plane @ accessory._translate(l, t)
    bounds = alpha.getbbox()
    if not bounds:
        raise ValueError('印花没有可见主体，无法贴合底部挂钩')

    corners = accessory._mapped(source_to_plane, accessory._corners(bounds))
    low = np.maximum(corners.min(axis=0), (0, 0))
    high = np.minimum(corners.max(axis=0), size)
    overflow = (mode == 'contain' and renderer.allow_placement_overflow and not op.get('product_mask')
                and engine.placement_values(settings) != (100, 0, 0))
    clip_quad = None if overflow else product['quad']
    if clip_quad is not None:
        quad_arr = np.asarray(clip_quad)
        low = np.maximum(low, quad_arr.min(axis=0))
        high = np.minimum(high, quad_arr.max(axis=0))
    extent = high - low
    if np.any(extent <= 0):
        raise ValueError('印花已移出可见印区，无法贴合底部挂钩')

    grid = tuple(max(2, round(v)) for v in extent * (512.0 / max(extent)))
    scale = np.asarray(grid) / extent
    to_grid = np.diag([*scale, 1.0]) @ accessory._translate(-low[0], -low[1])
    inverse = np.linalg.inv(to_grid @ source_to_plane)
    sample = alpha.transform(
        grid, Image.Transform.PERSPECTIVE, accessory._perspective(inverse), Image.Resampling.BILINEAR
    )
    if clip_quad is not None:
        clip_img = Image.new('L', grid)
        ImageDraw.Draw(clip_img).polygon([tuple(pt) for pt in accessory._mapped(to_grid, clip_quad)], fill=255)
        sample = ImageChops.multiply(sample, clip_img)
    scene_mask = renderer.assets.get(op.get('product_mask'))
    if scene_mask is not None:
        mask_img = scene_mask.transform(grid, Image.Transform.EXTENT, (*low, *high), Image.Resampling.BILINEAR)
        sample = ImageChops.multiply(sample, mask_img)

    values = np.asarray(sample)
    peak = int(values.max())
    if peak < 16:
        raise ValueError('印区中没有可见的印花轮廓，无法贴合底部挂钩')

    cal = op['calibration']
    gx, g_bottom, g_top = locate_bottom_contact(values >= min(96, max(16, peak // 2)), cal['x_fraction'])
    target_x = gx / scale[0] + low[0]
    target_bottom_y = g_bottom / scale[1] + low[1]
    target_top_y = g_top / scale[1] + low[1]

    new_x, new_y = compute_hook_position(target_x, target_bottom_y, target_top_y, cal)
    _composite_offset(canvas, bitmap, (new_x, new_y))
    if op.get('hook_mask'):
        hmask = renderer.assets[op['hook_mask']]
        shifted_mask = None
        if op.get('hook_mask_mode', 'local') == 'local':
            dx = int(round(new_x - op['origin'][0]))
            dy = int(round(new_y - op['origin'][1]))
            if dx != 0 or dy != 0:
                shifted_mask = _shift_mask(hmask, dx, dy, fill=int(op.get('hook_mask_bg', 0)))
                hmask = shifted_mask
        try:
            canvas.putalpha(ImageChops.multiply(canvas.getchannel('A'), hmask))
        finally:
            if shifted_mask is not None:
                shifted_mask.close()
    return canvas

"""Workbench settings, source geometry and rendering for optional PSD accessories."""
import math

import numpy as np
from PIL import Image, ImageChops, ImageDraw

from accessory_outline import apply_acrylic, checked_width, inspect_acrylic_artwork
from accessory_templates import (ChainRun, accessory_asset_names, attach_stake, chain_bindings, compile_chain,
                                 scale_accessory, scene_capabilities)
from bottom_hooks import compile_bottom_hook, hook_bindings, render_bottom_hook


OPTION_KEYS = frozenset(('acrylic', 'acrylic_width', 'match_hanging', 'attachment_points', 'stake_point'))
_SOURCE = '_workbench_accessory_source'


def checked_option(key, value):
    if key in ('acrylic', 'match_hanging'):
        if type(value) is not bool:
            raise ValueError('亚克力描边和配件匹配开关须为布尔值')
        return value
    if key == 'acrylic_width':
        return checked_width(value)
    if key not in ('attachment_points', 'stake_point'):
        raise ValueError('未知的配件设置')
    label, count = ('挂点', 2) if key == 'attachment_points' else ('地插连接点', 1)
    if not isinstance(value, (list, tuple)) or len(value) != count:
        raise ValueError(f'{label}需要 {count} 个坐标')
    points = []
    for pair in value:
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2 or
                any(type(n) not in (int, float) or not 0 <= n <= 1 for n in pair)):
            raise ValueError(label + '坐标须为 0 到 1 之间的数字')
        points.append(list(pair))
    if count == 2 and points[1][0]-points[0][0] < .015:
        raise ValueError('左挂点应位于右挂点左侧，并保持适当间距')
    return points


def record_trim(cropped, original, bounds):
    """Keep original normalized UI points valid on the cropped and adjusted image."""
    size, offset, transparent = original.info.get(_SOURCE, (original.size, (0, 0), None))
    if tuple(bounds) != (0, 0, *original.size):
        transparent = True  # Alpha trimming removed at least one transparent margin.
    cropped.info[_SOURCE] = (size, (offset[0]+bounds[0], offset[1]+bounds[1]), transparent)
    return cropped


def _active_options(caps, options):
    match = options.get('match_hanging', False)
    return (options.get('acrylic', False) and caps.get('acrylic', False),
            match and caps.get('chain', False),
            match and caps.get('stake', False),
            match and caps.get('hook', False))


def check_source(caps, options, *, grouped, transparent, max_alpha):
    """Preflight and the renderer share the same eligibility and combination rules."""
    acrylic, chain, stake, hook = _active_options(caps, options)
    if not (acrylic or chain or stake or hook):
        return
    if grouped:
        raise ValueError('亚克力描边和配件匹配支持单张印花，三联画请关闭这两项')
    if acrylic and stake:
        raise ValueError('自动匹配地插与亚克力描边不能同时开启，请关闭其中一项')
    if not transparent:
        raise ValueError('亚克力描边和配件匹配需要透明背景，请选择已抠图的印花')
    if max_alpha < 16:
        raise ValueError('印花没有可见主体，无法生成描边或匹配配件')


def acrylic_work_size(size, max_edge, fit='auto'):
    """Compute a high-quality working size before acrylic distance-field synthesis."""
    if not max_edge or max_edge <= 0:
        return tuple(size)
    w, h = size
    if w <= 0 or h <= 0:
        return tuple(size)
    ref = min(w, h) if fit in ('cover', 'cover_bleed') else max(w, h)
    if ref <= max_edge:
        return (w, h)
    ratio = max_edge / ref
    return (max(1, round(w * ratio)), max(1, round(h * ratio)))


def remap_attachment_points(points, source_size, crop_origin, scale_xy=(1.0, 1.0), pad=0):
    """Map normalized original-image points into scaled/acrylic pixel coordinates."""
    arr = np.asarray(points, dtype=float)
    return ((arr * np.asarray(source_size, dtype=float) - np.asarray(crop_origin, dtype=float))
            * np.asarray(scale_xy, dtype=float) + pad)


def prepare_scene_artwork(scene, artwork, settings, prepared, *, max_edge=None):
    context = {'match_chain': False, 'match_stake': False, 'match_hook': False}
    acrylic = settings.get('acrylic', False)
    matching = settings.get('match_hanging', False)
    if scene.get('fixed') or not (acrylic or matching):
        return artwork, context
    caps = scene_capabilities(scene)
    acrylic, context['match_chain'], context['match_stake'], context['match_hook'] = _active_options(caps, settings)
    if not any((acrylic, context['match_chain'], context['match_stake'], context['match_hook'])):
        return artwork, context
    if isinstance(artwork, dict):
        check_source(caps, settings, grouped=True, transparent=False, max_alpha=0)
    orig_artwork = artwork
    source_size, crop_origin, transparent = artwork.info.get(_SOURCE, (artwork.size, (0, 0), None))
    alpha = artwork.convert('RGBA').getchannel('A') if artwork.mode != 'RGBA' else artwork.getchannel('A')
    low, high = alpha.getextrema()
    if transparent is None:
        transparent = low < 255
    check_source(caps, settings, grouped=False, transparent=transparent, max_alpha=high)
    working_source = artwork
    if acrylic:
        width = checked_width(settings.get('acrylic_width', 2))
        work_size = acrylic_work_size(artwork.size, max_edge, settings.get('fit', 'auto'))
        key = ('acrylic', id(artwork), width, work_size)
        if key not in prepared:
            scaled = (artwork.resize(work_size, Image.Resampling.LANCZOS)
                      if work_size != artwork.size else artwork)
            decorated = apply_acrylic(scaled, width, source_transparent=transparent)
            prepared[key] = (decorated, scaled)
        artwork, working_source = prepared[key]
    context['source'] = working_source
    pad = (artwork.width - working_source.width) // 2
    context['pad'] = pad
    scale_xy = (working_source.width / orig_artwork.width, working_source.height / orig_artwork.height)
    for key in ('attachment_points', 'stake_point'):
        if key in settings:
            context[key] = remap_attachment_points(
                checked_option(key, settings[key]), source_size, crop_origin, scale_xy, pad
            )
    return artwork, context


def _translate(x, y):
    return np.array([[1., 0., x], [0., 1., y], [0., 0., 1.]])


def _mapped(matrix, points):
    array = np.asarray(points, dtype=float)
    values = np.c_[array, np.ones(len(array))] @ matrix.T
    if np.any(np.abs(values[:, 2]) < 1e-9):
        raise ValueError('印区透视变换使连接点超出可用范围')
    return values[:, :2]/values[:, 2, None]


def _corners(box):
    left, top, right, bottom = box
    return [(left, top), (right, top), (right, bottom), (left, bottom)]


def _layout(artwork, size, settings, cache):
    """Share the engine fit affine; also track its source crop and exact 90° transpose."""
    import engine
    mode, policy = settings['fit'], settings.get('fit_policy', 2)
    orientation, rotation = settings.get('orientation', 'original'), settings.get('rotation', 0)
    key = ('accessory_layout', id(artwork), tuple(size), mode, policy, orientation, rotation)
    if key in cache:
        return cache[key]
    image, layout = engine.prepare_placement_artwork(artwork, size, mode, policy, orientation, rotation)
    source = artwork
    pre = np.eye(3)
    crop = None
    if mode == 'cover_bleed':
        source, crop = engine.prepare_cover_artwork(artwork, return_box=True)
        pre = _translate(-crop[0], -crop[1])
    angle = engine.orientation_info(source, size, orientation, rotation)['rotation'] if orientation != 'original' or rotation else 0
    w, h = source.size
    quarter = {90: ((0, -1, h), (1, 0, 0), (0, 0, 1)),
               180: ((-1, 0, w), (0, -1, h), (0, 0, 1)),
               270: ((0, 1, 0), (-1, 0, w), (0, 0, 1))}.get(angle)
    turn = np.asarray(quarter) if quarter else np.eye(3)
    pre = turn @ pre
    if mode == 'auto':
        bounds = source.getchannel('A').getbbox()
        if bounds:
            left, top = _mapped(turn, _corners(bounds)).min(axis=0)
            pre = _translate(-left, -top) @ pre
    a, b, c, d, x, y = layout['affine']
    fitted = np.array([[a, c, x], [b, d, y], [0., 0., 1.]])
    cache[key] = image, fitted, pre, layout['mode'], crop
    return cache[key]


def _placement(size, settings):
    import engine
    percent, dx, dy = engine.placement_values(settings)
    scale = percent/100
    w, h = size
    return np.array([[scale, 0, w*((1-scale)/2+dx/100)],
                     [0, scale, h*((1-scale)/2+dy/100)], [0., 0., 1.]])


def _perspective(matrix):
    if abs(matrix[2, 2]) < 1e-10:
        raise ValueError('印区透视变换无法定位配件')
    return tuple((matrix / matrix[2, 2]).ravel()[:8])


def _contour(mask, stake):
    rows = np.flatnonzero(mask.any(axis=1))
    columns = np.flatnonzero(mask.any(axis=0))
    if len(rows) < 2 or len(columns) < 2:
        raise ValueError('印花可见轮廓太小，请调整位置或手动指定连接点')
    top, bottom = int(rows[0]), int(rows[-1])
    left, right = int(columns[0]), int(columns[-1])
    span_x, span_y = right-left, bottom-top
    padded = np.pad(mask.astype(np.uint8), ((2, 2), (0, 0)))
    counts = sum(padded[i:i+mask.shape[0]] for i in range(5))
    stable = mask & (counts >= 3)
    usable = stable.sum(axis=0) >= max(2, span_y*.018)
    if not usable.any():
        stable, usable = mask, mask.any(axis=0)
    surface = (mask.shape[0]-1-np.argmax(stable[::-1], axis=0)) if stake else np.argmax(stable, axis=0)
    xs = np.flatnonzero(usable)
    points = []
    for fraction in ((.5,) if stake else (.25, .75)):
        preferred = left+span_x*fraction
        near = xs[np.abs(xs-preferred) <= span_x*(.18 if stake else .14)]
        if not near.size:
            near = xs
        slope = (bottom-surface[near]) if stake else (surface[near]-top)
        score = np.abs(near-preferred)/span_x + .12*slope/span_y
        x = int(near[np.argmin(score)])
        inward = max(1, round(span_y*.009))
        y = int(surface[x])
        inward_y = max(top, y-inward) if stake else min(bottom, y+inward)
        if mask[inward_y, x]:
            y = inward_y
        points.append((x+.5, y+.5))
    if not stake and abs(points[1][0]-points[0][0]) < 1:
        raise ValueError('无法区分左右挂点，请手动指定两个连接点')
    return points


def _automatic(context, world, plane_size, clip_quad=None, scene_mask=None, *, crop=None, stake=False):
    """Find top/bottom support on the actual rotated, projected and visible contour."""
    source = context['source']
    pad = context['pad']
    source_to_plane = world @ _translate(pad, pad)
    alpha = source.getchannel('A') if source.mode == 'RGBA' else source.convert('RGBA').getchannel('A')
    if crop:
        # cover_bleed can remove opaque white padding as well as transparent pixels.
        # That border cannot supply an automatic hanging point after dragging.
        left, top = max(0, crop[0]-pad), max(0, crop[1]-pad)
        right, bottom = min(source.width, crop[2]-pad), min(source.height, crop[3]-pad)
        if right <= left or bottom <= top:
            raise ValueError('裁切后没有可用于匹配的印花轮廓')
        alpha = alpha.crop((left, top, right, bottom))
        source_to_plane = source_to_plane @ _translate(left, top)
    bounds = alpha.getbbox()
    if not bounds:
        raise ValueError('印花没有可见主体')
    corners = _mapped(source_to_plane, _corners(bounds))
    low = np.maximum(corners.min(axis=0), (0, 0))
    high = np.minimum(corners.max(axis=0), plane_size)
    if clip_quad is not None:
        quad = np.asarray(clip_quad)
        low = np.maximum(low, quad.min(axis=0))
        high = np.minimum(high, quad.max(axis=0))
    extent = high-low
    if np.any(extent <= 0):
        raise ValueError('印花已移出可见印区，请调整位置后再匹配配件')
    # A constant silhouette resolution makes the same decisions in a scaled
    # preview and full export; source/manual coordinates stay double precision.
    grid = tuple(max(2, round(v)) for v in extent*(512/max(extent)))
    scale = np.asarray(grid)/extent
    to_grid = np.diag([*scale, 1.]) @ _translate(-low[0], -low[1])
    inverse = np.linalg.inv(to_grid @ source_to_plane)
    sample = alpha.transform(grid, Image.Transform.PERSPECTIVE, _perspective(inverse), Image.Resampling.BILINEAR)
    if clip_quad is not None:
        clip = Image.new('L', grid)
        ImageDraw.Draw(clip).polygon([tuple(x) for x in _mapped(to_grid, clip_quad)], fill=255)
        sample = ImageChops.multiply(sample, clip)
    if scene_mask is not None:
        mask = scene_mask.transform(grid, Image.Transform.EXTENT, (*low, *high), Image.Resampling.BILINEAR)
        sample = ImageChops.multiply(sample, mask)
    values = np.asarray(sample)
    peak = int(values.max())
    if peak < 16:
        raise ValueError('印区中没有可见的印花轮廓，请检查蒙版和印花位置')
    points = _contour(values >= min(96, max(16, peak//2)), stake)
    return np.asarray(points)/scale + low


def _sample_affine(image, out_size, forward):
    inverse = np.linalg.inv(forward)
    # Cubic interpolation alone cannot low-pass a large input before shrinking.
    reduction = np.minimum(1., 1/np.linalg.norm(inverse[:2, :2], axis=1))
    if np.any(reduction < 1):
        small = tuple(max(1, math.ceil(length*r)) for length, r in zip(image.size, reduction))
        ratios = np.asarray(small)/image.size
        image = image.resize(small, Image.Resampling.LANCZOS)
        inverse = np.diag([*ratios, 1.]) @ inverse
    return image.transform(out_size, Image.Transform.AFFINE, tuple(inverse[:2].ravel()), Image.Resampling.BICUBIC)


def _attach_arm(canvas, piece, origin, apex, endpoint, target):
    direction, desired = endpoint-apex, target-apex
    norm = float(direction @ direction)
    if norm < .1 or np.linalg.norm(desired) < .5:
        raise ValueError('挂点与链条顶端太近，无法匹配')
    a = float(direction @ desired/norm)
    b = float((direction[0]*desired[1]-direction[1]*desired[0])/norm)
    turn = np.array([[a, -b, 0.], [b, a, 0.], [0., 0., 1.]])
    forward = _translate(*apex) @ turn @ _translate(*(origin-apex))
    corners = _mapped(forward, _corners((0, 0, *piece.size)))
    low = np.maximum(0, np.floor(corners.min(axis=0))-1).astype(int)
    high = np.minimum(canvas.size, np.ceil(corners.max(axis=0))+1).astype(int)
    if np.all(high > low):
        patch = _sample_affine(piece, tuple(high-low), _translate(*-low) @ forward)
        canvas.alpha_composite(patch, dest=tuple(low))


def render_chain(renderer, op, size, artwork, context, settings, prepared):
    import engine
    bitmap = renderer.assets[op['asset']]
    canvas = Image.new('RGBA', size)
    if not context['match_chain']:
        if op.get('fixed_asset'):
            return renderer.assets[op['fixed_asset']].copy()
        canvas.alpha_composite(bitmap, dest=tuple(round(v) for v in op['origin']))
        return canvas
    product = op['product']
    native = tuple(product['native_size'])
    _, fitted, pre, mode, crop = _layout(artwork, native, settings, prepared)
    projection = np.asarray([*engine.coefficients(product['quad'], native), 1.]).reshape(3, 3)
    world = np.linalg.inv(projection) @ _placement(native, settings) @ fitted @ pre
    if 'attachment_points' in context:
        targets = _mapped(world, context['attachment_points'])
    else:
        overflow = (mode == 'contain' and renderer.allow_placement_overflow and not op.get('product_mask')
                    and engine.placement_values(settings) != (100, 0, 0))
        targets = _automatic(context, world, size, None if overflow else product['quad'],
                             renderer.assets.get(op.get('product_mask')), crop=crop)
    targets = sorted(targets, key=lambda point: point[0])
    origin = np.asarray(op['origin'], dtype=float)
    geometry = op['geometry']
    apex = origin + geometry['apex']
    split = min(bitmap.width, max(0, round(geometry['split'])))
    for (left, right), endpoint, target in zip(((0, split), (split, bitmap.width)), geometry['ends'], targets):
        if right > left:
            piece = bitmap.crop((left, 0, right, bitmap.height))
            _attach_arm(canvas, piece, origin+(left, 0), apex, origin+endpoint, target)
    if op.get('chain_mask'):
        canvas.putalpha(ImageChops.multiply(canvas.getchannel('A'), renderer.assets[op['chain_mask']]))
    return canvas


def render_stake(renderer, op, size, artwork, context, settings, prepared):
    spec = op['stake']
    native = tuple(op['native_size'])
    reference = tuple(spec['native_size'])
    ratio = np.asarray(native)/reference
    left, top, right, bottom = spec['art_box']
    image, fitted, pre, mode, crop = _layout(artwork, (right-left, bottom-top), settings, prepared)
    forward = np.diag([*ratio, 1.]) @ _placement(reference, settings) @ _translate(left, top) @ fitted
    stage = _sample_affine(image, native, forward)
    clip = None
    if mode in ('cover', 'cover_bleed', 'stretch'):
        clip = np.asarray(_corners(spec['art_box']))*ratio
        rect = tuple(round(value) for value in (*clip[0], *clip[2]))
        clipped = Image.new('RGBA', native)
        clipped.paste(stage.crop(rect), rect[:2])
        stage = clipped
    if 'stake_point' in context:
        target = _mapped(forward @ pre, context['stake_point'])[0]
    else:
        target = _automatic(context, forward @ pre, native, clip, crop=crop, stake=True)[0]
    rod = renderer.assets[spec['asset']]
    original_width, original_height = spec['bitmap_size']
    rod_width = max(1, round(original_width*ratio[0]))
    height = max(2, round(original_height*ratio[1]))
    if rod.size != (rod_width, height):
        rod = rod.resize((rod_width, height), Image.Resampling.LANCZOS)
    tip = min(height-1, max(1, round(spec['tip_height']*ratio[1])))
    tip_bottom = round((spec['origin'][1]+original_height)*ratio[1])
    tip_top = tip_bottom-tip
    x = round(target[0]-rod_width/2)
    shaft_top = round(target[1] - max(ratio[1], original_width*.05*ratio[1]))
    if shaft_top >= tip_bottom:
        raise ValueError('地插连接点低于杆尖，请上移印花或调整连接点')
    ground = Image.new('RGBA', native)
    visible_top, visible_bottom = max(0, shaft_top), min(native[1], tip_top)
    if visible_bottom > visible_top:
        source_height = height-tip
        scale_y = source_height / (tip_top-shaft_top)
        shaft = rod.crop((0, 0, rod_width, source_height))
        shaft = shaft.transform((rod_width, visible_bottom-visible_top), Image.Transform.AFFINE,
                                (1, 0, 0, 0, scale_y, (visible_top-shaft_top)*scale_y),
                                Image.Resampling.BICUBIC)
        ground.alpha_composite(shaft, dest=(x, visible_top))
    ground.alpha_composite(rod.crop((0, height-tip, rod_width, height)), dest=(x, tip_top))
    ground.alpha_composite(stage)
    return ground.transform(size, Image.Transform.PERSPECTIVE, op['coeff'], Image.Resampling.BICUBIC)

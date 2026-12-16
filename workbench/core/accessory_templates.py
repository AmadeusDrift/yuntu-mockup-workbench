"""Conservative recognition of independent PSD accessories during compilation."""
import io
import re
import struct
import unicodedata

import numpy as np
from PIL import Image, ImageChops

from accessory_outline import filled_silhouette


def _named_connection(name):
    name = unicodedata.normalize('NFKC', name).strip().casefold()
    words = ('链条', '链子', '挂链', '挂绳', '绳子', 'chain', 'rope', 'cord')
    if name in (*words, '绳'):
        return True
    return (any(word in name for word in (*words, '绳')) and
            re.search(r'(?:^|[^a-z])v(?:[^a-z]|chain|rope|cord|$)', name) is not None)


def chain_bindings(layers, compiler):
    """Pair a named independent connection with one selected sibling print plane."""
    from psd_tools.constants import BlendMode, Tag
    layers = list(layers)
    selected = getattr(compiler, 'target_layer_ids', None)
    def target(layer):
        return id(layer) in selected if selected is not None else layer.name == compiler.product_name
    candidates = [layer for i, layer in enumerate(layers)
                  if layer.visible and not target(layer) and layer.kind in ('pixel', 'smartobject')
                  and _named_connection(layer.name) and not layer.clipping
                  and (i+1 == len(layers) or not layers[i+1].clipping)
                  and layer.blend_mode == BlendMode.NORMAL and layer.fill_opacity == 255
                  and not layer.has_vector_mask() and not layer.has_effects()]
    if not candidates:
        return {}
    products = [layer for layer in layers if layer.visible and target(layer) and layer.kind == 'smartobject']
    if len(products) != 1:
        return {}
    product = products[0]
    if product.clipping:
        return {}
    data = next((product.tagged_blocks.get_data(tag).data for tag in
                 (Tag.SMART_OBJECT_LAYER_DATA1, Tag.SMART_OBJECT_LAYER_DATA2) if tag in product.tagged_blocks), {})
    quad = data.get(b'nonAffineTransform', data.get(b'Trnf'))
    if b'quiltWarp' in data or quad is None or len(quad) != 8 or b'Sz  ' not in data:
        return {}
    placement = {'quad': [[float(quad[i]), float(quad[i+1])] for i in range(0, 8, 2)],
                 'native_size': [round(float(data[b'Sz  '][key])) for key in (b'Wdth', b'Hght')]}
    if data.get(b'warp'):
        from quilt_warp import parse_custom
        try:
            if parse_custom(data, placement['quad'], placement['native_size'], placement['native_size']) is not None:
                return {}
        except (AttributeError, KeyError, ValueError, TypeError):
            return {}  # The slot compiler reports unsupported mesh parameters.
    fx = data.get(b'filterFX', {})
    if bool(fx.get(b'enab', True)) and any(
            bool(item.get(b'enab', True)) and int(item.get(b'filterID', -1)) == 640
            for item in fx.get(b'filterFXList', ())):
        return {}
    return {id(layer): (product, placement) for layer in candidates}


def _end_ring(mask):
    """Centroid of the largest enclosed hole in an endpoint band, using row runs."""
    holes = filled_silhouette(mask) & ~mask
    rows = [bytearray(row) for row in holes.astype(np.uint8)]
    best = 1
    center = None
    height, width = mask.shape
    for y, row in enumerate(rows):
        seed = row.find(b'\1')
        while seed != -1:
            pending = [(y, seed)]
            area = sum_x = sum_y = 0
            while pending:
                cy, x = pending.pop()
                current = rows[cy]
                if not current[x]:
                    continue
                left = current.rfind(b'\0', 0, x+1) + 1
                right = current.find(b'\0', x)
                if right == -1:
                    right = width
                count = right-left
                current[left:right] = bytes(count)
                area += count
                sum_x += (left+right-1)*count/2
                sum_y += cy*count
                for adjacent in (cy-1, cy+1):
                    if 0 <= adjacent < height:
                        neighbor = rows[adjacent]
                        start = left
                        while start < right:
                            start = neighbor.find(b'\1', start, right)
                            if start == -1:
                                break
                            pending.append((adjacent, start))
                            start = neighbor.find(b'\0', start, right)
                            if start == -1:
                                break
            if area > best:
                best, center = area, (sum_x/area, sum_y/area)
            seed = row.find(b'\1', seed+1)
    return center


def analyze_chain(bitmap):
    alpha = bitmap.convert('RGBA').getchannel('A').point([0]*64 + [255]*192)
    bounds = alpha.getbbox()
    if not bounds:
        return None
    cropped = alpha.crop(bounds)
    original_size = cropped.size
    cropped.thumbnail((840, 840), Image.Resampling.BOX)
    mask = np.asarray(cropped) >= 64
    height, width = mask.shape
    if min(width, height) < 8 or mask.mean() > .4:
        return None
    upper = np.flatnonzero(mask[:max(1, round(height*.015))].any(axis=0))
    if not upper.size:
        return None
    apex_x = float(np.median(upper))
    if not width*.18 < apex_x < width*.82 or upper[-1] - upper[0] > width*.35:
        return None
    split = int(round(apex_x))
    bottom_band = int(height*.71)
    ends = []
    for left, right in ((0, split), (split, width)):
        band = mask[bottom_band:, left:right]
        if not band.any():
            return None
        ring = _end_ring(band)
        if ring is None:
            bottom = int(np.flatnonzero(band.any(axis=1))[-1])
            near = band[max(0, bottom - max(2, round(height*.008))):bottom+1]
            x = float(np.median(np.nonzero(near)[1]))
            ring = x, bottom
        ex, ey = left+ring[0], bottom_band+ring[1]
        # Both arms must actually pass between their common apex and the ends.
        for fraction in (.28, .56, .8):
            cy, cx = ey*fraction, apex_x + (ex-apex_x)*fraction
            y0, y1 = max(0, int(cy-height*.065)), min(height, int(cy+height*.065)+1)
            x0, x1 = max(left, int(cx-width*.15)), min(right, int(cx+width*.15)+1)
            if not mask[y0:y1, x0:x1].any():
                return None
        ends.append((ex, ey))
    if ends[1][0] - ends[0][0] < width*.4:
        return None
    rx, ry = original_size[0]/width, original_size[1]/height
    def local(x, y):
        return [bounds[0]+(x+.5)*rx, bounds[1]+(y+.5)*ry]
    apex = local(apex_x, 0)
    return {'apex': apex, 'ends': [local(x, y) for x, y in ends], 'split': round(apex[0])}


def compile_chain(compiler, layer, size, label, binding, blend_if=None, *, with_original=False):
    if binding is None or blend_if:
        return None
    bitmap = layer.topil()
    if bitmap is None:
        return None
    bitmap = bitmap.convert('RGBA')
    geometry = analyze_chain(bitmap)
    if geometry is None:
        return None
    product, placement = binding
    op = dict(kind='hanging_chain', asset=compiler.asset(bitmap), bitmap_size=list(bitmap.size),
              origin=[layer.left, layer.top], opacity=layer.opacity, blend='normal',
              geometry=geometry, product=dict(placement))
    original_mask = compiler.mask(layer, size, label, include_vector=False)
    fixed = None
    if original_mask is not None or with_original:
        fixed = Image.new('RGBA', size)
        fixed.alpha_composite(bitmap, dest=(layer.left, layer.top))
    if original_mask is not None:
        fixed.putalpha(ImageChops.multiply(fixed.getchannel('A'), original_mask))
        if not with_original:
            op['fixed_asset'] = compiler.asset(fixed)
        left, top, right, bottom = layer.mask.bbox
        # A small saved mask at the old endpoints cannot occlude the new ends.
        # Broad foreground/environment masks remain fixed in scene coordinates.
        ends_top = min(point[1] for point in geometry['ends']) + layer.top
        local = (right-left <= layer.width*1.3 and bottom-top <= layer.height*.56 and
                 top >= layer.top+layer.height*.43 and bottom >= ends_top-3)
        if not local:
            op['chain_mask'] = compiler.asset(original_mask)
    product_mask = compiler.mask(product, size, product.name)
    if product_mask is not None:
        op['product_mask'] = compiler.asset(product_mask)
    return (op, fixed) if with_original else op


class ChainRun:
    """Preserve the original 8-bit static bake when matching is switched off."""

    def __init__(self, compiler, size):
        self.compiler = compiler
        self.size = size
        self.fixed = None
        self.ops = []

    def _save_segment(self, image):
        if image.getbbox():
            self.ops.append({'kind':'static', 'asset':self.compiler.asset(image)})

    def add_chain(self, segment, op, original):
        from engine import apply_opacity
        if self.fixed is None:
            self.fixed = segment
        self._save_segment(segment)
        self.ops.append(op)
        self.fixed = Image.alpha_composite(self.fixed, apply_opacity(original, op.get('opacity', 255)))
        return Image.new('RGBA', self.size)

    def add_static(self, layer, shadow, opacity):
        from engine import add_shadow, apply_opacity
        self.fixed = add_shadow(self.fixed, layer, shadow)
        self.fixed = Image.alpha_composite(self.fixed, apply_opacity(layer, opacity))

    def finish(self, segment):
        self._save_segment(segment)
        op = {'kind':'group', 'ops':self.ops, 'unmatched_asset':self.compiler.asset(self.fixed)}
        self.ops = []
        self.fixed = None
        return op


def _simple_layer(layer):
    from psd_tools.constants import BlendMode
    return (not layer.is_group() and not layer.clipping and layer.blend_mode == BlendMode.NORMAL and
            layer.fill_opacity == 255 and not layer.has_mask() and not layer.has_vector_mask() and
            not layer.has_effects())


def inspect_embedded(layer, native_size):
    """Only inspect embedded Photoshop bytes. External links remain ordinary slots."""
    from psd_tools import PSDImage
    from psd_tools.constants import ColorMode
    smart = layer.smart_object
    if smart.kind != 'data':
        return None
    # Photoshop occasionally leaves the declared four-byte file type blank.
    payload = smart.data
    if payload[:6] not in (b'8BPS\x00\x01', b'8BPS\x00\x02'):
        return None
    document = PSDImage.open(io.BytesIO(payload))
    if document.size != tuple(native_size) or document.depth != 8 or document.color_mode != ColorMode.RGB:
        return None
    visible = [item for item in document if item.visible]
    if len(visible) != 2 or not all(_simple_layer(item) for item in visible):
        return None
    rod, art = visible
    width, height = native_size
    if (rod.kind != 'pixel' or art.kind not in ('pixel', 'smartobject', 'shape') or
            art.opacity != 255 or not 0 < rod.opacity <= 255 or
            not 4 < rod.width <= width*.35 or rod.height < rod.width*1.3 or
            rod.top < height*.55 or rod.bottom < height*.8 or rod.bottom > height or
            not width*.2 < rod.left + rod.width/2 < width*.8 or
            art.width < rod.width*2 or not art.top < rod.top <= art.bottom or
            not art.left < rod.left+rod.width/2 < art.right or
            art.left < 0 or art.top < 0 or art.right > width or art.bottom > height):
        return None
    raw = rod.topil()
    if raw is None:
        return None
    bitmap = raw.convert('RGBA')
    pixels = np.asarray(bitmap)
    solid = pixels[:, :, 3] >= 64
    colors = pixels[:, :, :3][solid]
    if len(colors) < 20 or (np.ptp(colors, axis=1) < 45).mean() < .95 or colors.mean() < 140:
        return None
    widths = np.count_nonzero(solid, axis=1)
    shaft = int(widths[:max(1, bitmap.height//3)].max())
    if not shaft or widths[-max(2, bitmap.height//12):].max() >= shaft*.7:
        return None
    full_rows = np.flatnonzero(widths >= shaft*.9)
    tip_height = min(bitmap.height-2, max(2, bitmap.height-int(full_rows[-1])-1))
    if rod.opacity != 255:
        bitmap.putalpha(bitmap.getchannel('A').point(lambda value: round(value*rod.opacity/255)))
    return dict(bitmap=bitmap, bitmap_size=list(bitmap.size), tip_height=tip_height,
                origin=[rod.left, rod.top], art_box=list(art.bbox), native_size=list(native_size))


def attach_stake(compiler, slot, layer):
    if slot.get('warp'):
        return
    try:
        if getattr(compiler, '_stake_document', None) is not layer._psd:
            compiler._stake_document = layer._psd
            compiler._stake_cache = {}
        cache = compiler._stake_cache
        smart = layer.smart_object
        key = (smart.unique_id or id(layer), tuple(slot['native_size']))
        spec = cache[key] if key in cache else inspect_embedded(layer, slot['native_size'])
    except (AttributeError, ValueError, OSError, EOFError, KeyError, TypeError, NotImplementedError, struct.error, AssertionError):
        # An unreadable or unsupported embedded document is still replaceable
        # using the original compiler's surface geometry.
        return
    if key not in cache:
        if spec is not None:
            spec['asset'] = compiler.asset(spec.pop('bitmap'))
        cache[key] = spec
    if spec is not None:
        slot['stake'] = dict(spec)


def accessory_asset_names(op):
    for key in ('fixed_asset', 'chain_mask', 'hook_mask', 'product_mask', 'unmatched_asset'):
        if op.get(key):
            yield op[key]
    if op.get('stake'):
        yield op['stake']['asset']


def scene_capabilities(scene):
    result = dict(chain=False, stake=False, acrylic=False)
    def visit(ops):
        for op in ops:
            if op['kind'] == 'slot':
                result['acrylic'] = True
                result['stake'] |= bool(op.get('stake'))
            elif op['kind'] == 'hanging_chain':
                result['chain'] = True
            elif op['kind'] == 'bottom_hook':
                result['hook'] = True
            if op.get('ops'):
                visit(op['ops'])
            if op.get('base_op'):
                visit([op['base_op']])
    if not scene.get('fixed'):
        visit(scene['ops'])
    return result


def scale_accessory(op, factor):
    if op['kind'] == 'bottom_hook':
        from bottom_hooks import scale_bottom_hook
        scale_bottom_hook(op, factor)
        return
    if op['kind'] != 'hanging_chain':
        return
    width, height = op.get('bitmap_size', (0, 0))
    sx = max(1, round(width*factor))/width if width else factor
    sy = max(1, round(height*factor))/height if height else factor
    geometry = op['geometry']
    def small(point):
        return [point[0]*sx, point[1]*sy]
    geometry['ends'] = [small(point) for point in geometry['ends']]
    geometry['apex'] = small(geometry['apex'])
    geometry['split'] = round(geometry['split']*sx)
    if width and height:
        op['bitmap_size'] = [max(1, round(width*factor)), max(1, round(height*factor))]
    op['origin'] = [value*factor for value in op['origin']]
    op['product']['quad'] = [[x*factor, y*factor] for x, y in op['product']['quad']]

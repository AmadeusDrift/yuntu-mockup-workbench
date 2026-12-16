"""Compile supported PSDs into reusable raster/geometry templates and render batches."""
import csv
import hashlib
import io
import json
import math
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / 'vendor'))
import numpy as np
from PIL import Image, ImageChops, ImageCms, ImageFilter, ImageOps

VERSION = 5
PLACEMENT_VERSION = 2
BATCH_WORKERS = 2
EXTENSIONS = {'.jpg', '.jpeg', '.png', '.tif', '.tiff', '.webp', '.bmp'}
MODES = {'auto', 'contain', 'cover', 'cover_bleed', 'stretch'}
ORIENTATIONS = {'auto', 'original', 'cw90', 'ccw90', 'rotate180'}
ENGINE_MODES = {'auto', 'python'}
PERFORMANCE_MODES = {'balanced', 'turbo'}


def safe_name(value):
    raw = str(value)
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', raw).strip().rstrip('.')
    if len(cleaned) > 100:
        suffix = '_' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:6]
        cleaned = cleaned[:100 - len(suffix)].rstrip(' .') + suffix
    if not cleaned or re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', cleaned, re.I):
        cleaned = '_' + (cleaned or 'image')
        if len(cleaned) > 100:
            suffix = '_' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:6]
            cleaned = cleaned[:100 - len(suffix)].rstrip(' .') + suffix
    return cleaned


def write_json(path, data):
    path = Path(path)
    temporary = path.with_name(path.name + '.part')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def unique_dir(parent, prefix):
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    for _ in range(20):
        path = parent / (safe_name(prefix) + '_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:5])
        try:
            path.mkdir()
            return path
        except FileExistsError:
            pass
    raise ValueError('无法建立输出文件夹')


def coefficients(quad, size):
    w, h = size
    src = [(0, 0), (w, 0), (w, h), (0, h)]
    a, b = [], []
    for (x, y), (u, v) in zip(quad, src):
        a += [[x,y,1,0,0,0,-u*x,-u*y], [0,0,0,x,y,1,-v*x,-v*y]]
        b += [u,v]
    try:
        result = np.linalg.solve(np.array(a, dtype=float), np.array(b, dtype=float))
    except np.linalg.LinAlgError as exc:
        raise ValueError('产品层四角位置无效') from exc
    if not np.all(np.isfinite(result)):
        raise ValueError('产品层变换包含无效数值')
    return result.tolist()


def apply_opacity(image, opacity):
    if opacity != 255:
        image = image.copy()
        image.putalpha(image.getchannel('A').point(lambda n: round(n * opacity / 255)))
    return image


def check_mask_params(density, feather, label, vector=False):
    kind = '矢量蒙版' if vector else '蒙版'
    if density is not None:
        if isinstance(density, bool) or not isinstance(density, (int, float)) or not math.isfinite(density) or not 0 <= density <= 255:
            raise ValueError(f'{label}：{kind}浓度参数无效')
        density = float(density)
    if feather is not None:
        if isinstance(feather, bool) or not isinstance(feather, (int, float)) or not math.isfinite(feather) or not 0 <= feather <= 1000:
            raise ValueError(f'{label}：{kind}羽化参数无效或超过 1000 像素')
        feather = float(feather)
    return density, feather


def apply_mask_density(mask, density):
    if mask is None or density is None or density == 255:
        return mask
    scale = density / 255.0
    return mask.point([round(255.0 * (1.0 - scale) + value * scale) for value in range(256)])


def rasterize_pixel_mask(raw, left, top, background, size, feather):
    raw_l = raw.convert('L')
    if not feather:
        result = Image.new('L', size, background)
        result.paste(raw_l, (left, top))
        return result
    margin = math.ceil(feather * 3)
    right, bottom = left + raw_l.width, top + raw_l.height
    pad_l = margin if left < margin else 0
    pad_t = margin if top < margin else 0
    pad_r = margin if right > size[0] - margin else 0
    pad_b = margin if bottom > size[1] - margin else 0
    if pad_l or pad_t or pad_r or pad_b:
        padded = Image.new('L', (size[0] + pad_l + pad_r, size[1] + pad_t + pad_b), background)
        padded.paste(raw_l, (left + pad_l, top + pad_t))
        padded = padded.filter(ImageFilter.GaussianBlur(feather))
        return padded.crop((pad_l, pad_t, pad_l + size[0], pad_t + size[1]))
    result = Image.new('L', size, background)
    result.paste(raw_l, (left, top))
    return result.filter(ImageFilter.GaussianBlur(feather))


def shadow_image(layer, shadow):
    if not shadow:
        return None
    alpha = layer.getchannel('A')
    spread = max(0, shadow.get('spread', 0))
    if spread:
        radius = min(128, math.ceil(spread))
        alpha = alpha.filter(ImageFilter.MaxFilter(radius * 2 + 1))
    blur = max(0, shadow['blur'] - spread)
    if blur:
        alpha = alpha.filter(ImageFilter.GaussianBlur(blur / 2))
    alpha = alpha.transform(alpha.size, Image.Transform.AFFINE,
                            (1,0,-shadow['dx'],0,1,-shadow['dy']), Image.Resampling.BICUBIC)
    alpha = alpha.point(lambda n: round(n * shadow['opacity'] / 100))
    ink = Image.new('RGBA', layer.size, tuple(shadow['color']) + (0,))
    ink.putalpha(alpha)
    return ink


def add_shadow(canvas, layer, shadow):
    ink = shadow_image(layer, shadow)
    return Image.alpha_composite(canvas, ink) if ink is not None else canvas


class Compiler:
    def __init__(self, folder, product_name):
        self.folder = Path(folder)
        self.product_name = product_name
        self.index = 0
        self.warnings = []
        self.progress = lambda text:None
        self.thumbnail_target_ids = set()

    def asset(self, image):
        self.index += 1
        name = f'asset_{self.index:04d}.png'
        image.save(self.folder / name)
        return name

    _FILL_OPACITY_SPECIAL_MODES = frozenset((
        'color_burn', 'linear_burn', 'color_dodge', 'linear_dodge',
        'vivid_light', 'linear_light', 'hard_mix', 'difference',
    ))

    @staticmethod
    def has_enabled_effects(layer):
        if not layer.has_effects():
            return False
        effects = getattr(layer, 'effects', None)
        if effects is None:
            return True
        if getattr(effects, 'enabled', True) is False:
            return False
        return any(getattr(effect, 'enabled', True) for effect in effects)

    @staticmethod
    def effective_opacity(layer):
        opacity = int(getattr(layer, 'opacity', 255))
        fill_opacity = int(getattr(layer, 'fill_opacity', 255))
        if fill_opacity == 255:
            return opacity
        return round(opacity * fill_opacity / 255)

    def check_layer(self, layer, label):
        from psd_tools.constants import BlendMode, Tag
        if layer.kind=='artboard':
            raise ValueError(label+'：暂不支持画板文档，请在副本中整理为普通场景组')
        from blend_modes import SUPPORTED_MODES
        if layer.blend_mode != BlendMode.PASS_THROUGH and layer.blend_mode.name.lower() not in SUPPORTED_MODES:
            raise ValueError(label + '：暂不支持混合模式 ' + str(layer.blend_mode))
        if layer.fill_opacity != 255:
            can_fold_fill = (
                not layer.is_group()
                and layer.kind in ('pixel', 'smartobject', 'type', 'shape')
                and not self.has_enabled_effects(layer)
                and self.blend_name(layer) not in self._FILL_OPACITY_SPECIAL_MODES
            )
            if not can_fold_fill:
                raise ValueError(label + '：暂不支持非 100% 的填充不透明度')
        from blend_if import parse_blend_if
        try:blend_if=parse_blend_if(layer)
        except ValueError as exc:raise ValueError(label+'：'+str(exc)) from exc
        from psd_adjustments import SUPPORTED_KINDS
        if blend_if and (layer.has_effects() or layer.kind in SUPPORTED_KINDS or layer.kind=='brightnesscontrast' or
                         (layer.is_group() and layer.blend_mode==BlendMode.PASS_THROUGH)):
            raise ValueError(label+'：混合颜色带暂不能与图层样式、调整层或穿透组组合使用')
        if Tag.KNOCKOUT_SETTING in layer.tagged_blocks:
            knockout = layer.tagged_blocks.get_data(Tag.KNOCKOUT_SETTING)
            if int(getattr(knockout, 'value', knockout)):
                raise ValueError(label + '：暂不支持挖空效果')
        if blend_if:self.warnings.append('下层灰度混合颜色带采用渐变透明度近似，请先核对高光和暗部。')
        return blend_if

    @staticmethod
    def blend_name(layer):
        from psd_tools.constants import BlendMode
        return 'normal' if layer.blend_mode == BlendMode.PASS_THROUGH else layer.blend_mode.name.lower()

    @staticmethod
    def check_clip_base(layer, label, blend_if):
        from psd_tools.constants import BlendMode, Tag
        eff_opacity = Compiler.effective_opacity(layer)
        if eff_opacity != 255:
            raise ValueError(label+f'：剪贴基层不透明度为 {eff_opacity}/255，目前需为 100%')
        if blend_if:
            raise ValueError(label+'：剪贴基层使用了混合颜色带，目前暂不支持此组合')
        if not layer.tagged_blocks.get_data(Tag.BLEND_CLIPPING_ELEMENTS,1):
            raise ValueError(label+'：暂不支持关闭“将剪贴图层混合成组”的剪贴基层')

    def mask(self, layer, size, label, include_vector=True):
        result = None
        if layer.has_mask() and not layer.mask.disabled:
            m = layer.mask
            if m.flags.invert_mask or m.flags.pos_relative_to_layer:
                raise ValueError(label+'：暂不支持旧式反相或相对坐标蒙版，请在副本中重新建立像素蒙版')
            parameters = m.parameters
            u_density, u_feather = check_mask_params(
                getattr(parameters, 'user_mask_density', None),
                getattr(parameters, 'user_mask_feather', None),
                label, vector=False,
            )
            has_real = getattr(m, 'has_real', lambda: False)()
            if not include_vector and has_real and parameters and any(
                getattr(parameters, attr, None) not in (None, default)
                for attr, default in (
                    ('user_mask_density', 255),
                    ('user_mask_feather', 0),
                    ('vector_mask_density', 255),
                    ('vector_mask_feather', 0),
                )
            ):
                raise ValueError(label + '：暂不支持同时包含像素蒙版与矢量蒙版时的额外浓度/羽化参数')
            # Dynamic vector masks are drawn separately. Use the pixel mask rather
            # than Photoshop's optional combined pixel+vector "real" cache.
            raw = m.topil(real=not include_vector)
            if raw is None:
                # A vector-only mask may have mask parameters but no pixel channel.
                expected_id=-2 if include_vector or not has_real else -3
                channels=[info for info in layer._record.channel_info if int(info.id)==expected_id]
                if channels:
                    rect=(m.data.left,m.data.top,m.data.right,m.data.bottom) if include_vector else (m.left,m.top,m.right,m.bottom)
                    background=m.data.background_color if include_vector else m.background_color
                    # Photoshop can save an all-white adjustment mask as an
                    # empty rectangle plus the two-byte compression header.
                    if rect[0]<=rect[2] and rect[1]<=rect[3] and (rect[0]==rect[2] or rect[1]==rect[3]) and all(info.length==2 for info in channels):
                        result=apply_mask_density(Image.new('L',size,background),u_density)
                    else:raise ValueError(label + '：蒙版像素不可读取')
            else:
                if include_vector:
                    left,top,background=m.data.left,m.data.top,m.data.background_color
                else:
                    left,top,background=m.left,m.top,m.background_color
                result=rasterize_pixel_mask(raw,left,top,background,size,u_feather)
                result=apply_mask_density(result,u_density)
        if include_vector and layer.has_vector_mask() and not layer.vector_mask.disabled:
            vector=layer.vector_mask
            if any(path.operation not in (-1,0,1,2,3) for path in vector.paths) or (vector.paths and vector.paths[0].operation==-1):
                raise ValueError(label+'：矢量蒙版路径运算无法识别，请转为像素蒙版')
            if any(not path.is_closed() for path in vector.paths):
                raise ValueError(label+'：产品或组的矢量蒙版包含开放路径，请先在副本中整理为闭合路径')
            if vector.initial_fill_rule and vector.paths:
                raise ValueError(label+'：暂不支持此种矢量蒙版初始填充规则，请转为像素蒙版')
            params=getattr(layer._record.mask_data,'parameters',None)
            v_density, v_feather = check_mask_params(
                getattr(params, 'vector_mask_density', None),
                getattr(params, 'vector_mask_feather', None),
                label, vector=True,
            )
            from psd_tools.composite.vector import draw_vector_mask
            if v_feather:
                pad=math.ceil(v_feather*3)
                coverage=draw_vector_mask(layer,viewport=(-pad,-pad,size[0]+pad,size[1]+pad))[:,:,0]
                if vector.inverted:coverage=1-coverage
                raster=Image.fromarray(np.rint(np.clip(coverage,0,1)*255).astype('uint8'))
                raster=raster.filter(ImageFilter.GaussianBlur(v_feather)).crop((pad,pad,pad+size[0],pad+size[1]))
            else:
                coverage=draw_vector_mask(layer,viewport=(0,0,*size))[:,:,0]
                if vector.inverted:coverage=1-coverage
                raster=Image.fromarray(np.rint(np.clip(coverage,0,1)*255).astype('uint8'))
            raster=apply_mask_density(raster,v_density)
            result=ImageChops.multiply(result,raster) if result is not None else raster
        return result

    def color_overlays(self, image, layer, label, *, replaced=False):
        from psd_tools.constants import BlendMode, Resource
        if not layer.has_effects():return image
        for effect in layer.effects:
            if not effect.enabled or effect.name!='ColorOverlay':continue
            if effect.blend_mode!=BlendMode.NORMAL:
                raise ValueError(label+'：当前颜色叠加仅支持普通混合模式')
            color=effect.color
            if color and all(k in color for k in (b'Rd  ',b'Grn ',b'Bl  ')):
                rgb=[min(255,max(0,round(float(color[k])))) for k in (b'Rd  ',b'Grn ',b'Bl  ')]
            elif color and all(k in color for k in (b'redFloat',b'greenFloat',b'blueFloat')):
                rgb=[min(255,max(0,round(float(color[k])*255))) for k in (b'redFloat',b'greenFloat',b'blueFloat')]
            else:raise ValueError(label+'：颜色叠加颜色格式无法识别')
            profile=layer._psd.image_resources.get_data(Resource.ICC_PROFILE)
            if profile:
                try:
                    pixel=ImageCms.profileToProfile(Image.new('RGB',(1,1),tuple(rgb)),
                        ImageCms.ImageCmsProfile(io.BytesIO(profile)),ImageCms.createProfile('sRGB'),outputMode='RGB')
                    rgb=pixel.getpixel((0,0))
                except Exception as exc:raise ValueError(label+'：无法转换颜色叠加的颜色配置文件') from exc
            strength=float(effect.opacity)/100
            if not 0<=strength<=1:raise ValueError(label+'：颜色叠加不透明度无效')
            alpha=image.getchannel('A')
            paint=Image.new('RGB',image.size,tuple(rgb))
            image=Image.blend(image.convert('RGB'),paint,strength).convert('RGBA')
            image.putalpha(alpha)
            self.warnings.append('产品层普通颜色叠加将沿用替换图的透明轮廓，请核对颜色。' if replaced else
                                 '固定层普通颜色叠加已在导入时合成；请先预览核对效果。')
        return image

    def shadow(self, layer, label, ignore_color_overlay=False):
        from psd_tools.constants import BlendMode
        if not layer.has_effects():
            return None
        enabled = [e for e in layer.effects if e.enabled and not (ignore_color_overlay and e.name=='ColorOverlay')]
        if not enabled:return None
        if len(enabled) != 1 or enabled[0].name != 'DropShadow':
            raise ValueError(label + '：只支持简单投影，其他图层样式请在 PSD 副本中预先处理')
        e = enabled[0]
        d = e.descriptor
        color = e.color
        if color and all(k in color for k in (b'Rd  ',b'Grn ',b'Bl  ')):
            rgb = [min(255,max(0,round(float(color[k])))) for k in (b'Rd  ',b'Grn ',b'Bl  ')]
        elif color and all(k in color for k in (b'redFloat',b'greenFloat',b'blueFloat')):
            rgb = [min(255,max(0,round(float(color[k])*255))) for k in (b'redFloat',b'greenFloat',b'blueFloat')]
        else:
            raise ValueError(label + '：投影颜色格式暂不支持')
        if e.blend_mode != BlendMode.NORMAL and not (e.blend_mode == BlendMode.MULTIPLY and rgb == [0,0,0]):
            raise ValueError(label + '：只支持普通投影，或黑色的正片叠底投影')
        contour = d.get(b'TrnS')
        if contour:
            curve = contour.get(b'Crv ')
            coords = [(float(p[b'Hrzn']),float(p[b'Vrtc'])) for p in curve] if curve else []
            if coords != [(0,0),(255,255)]:
                raise ValueError(label + '：暂不支持非线性投影等高线')
        if float(e.noise):
            raise ValueError(label + '：暂不支持带杂色的投影')
        spread=float(e.size)*float(e.choke)/100
        if not 0<=float(e.choke)<=100 or spread>128:
            raise ValueError(label+'：投影扩展超过当前支持范围')
        angle, distance = math.radians(e.angle), float(e.distance)
        self.warnings.append('简单投影采用近似合成，请预览核对边缘与 Photoshop 的差异。')
        return {'dx':-math.cos(angle)*distance, 'dy':math.sin(angle)*distance,
                'blur':float(e.size), 'spread':spread, 'opacity':float(e.opacity), 'color':rgb}

    def slot(self, layer, size, label, validate_only=False):
        from psd_tools.constants import Tag
        if layer.kind != 'smartobject':
            raise ValueError(label + '：产品图层必须是智能对象')
        data = next((layer.tagged_blocks.get_data(k).data for k in
                     (Tag.SMART_OBJECT_LAYER_DATA1,Tag.SMART_OBJECT_LAYER_DATA2) if k in layer.tagged_blocks), None)
        if data is None or b'Sz  ' not in data:
            raise ValueError(label + '：缺少智能对象原始尺寸')
        sw, sh = (float(data[b'Sz  '][k]) for k in (b'Wdth',b'Hght'))
        if not math.isfinite(sw*sh) or min(sw,sh) < .5 or max(sw,sh)>8192 or sw*sh>32_000_000:
            raise ValueError(label + '：智能对象画布过大或尺寸无效（当前上限 8192 边长、3200 万像素）')
        quad_values = data.get(b'nonAffineTransform',data.get(b'Trnf'))
        if quad_values is None or len(quad_values)!=8:
            raise ValueError(label + '：无法读取产品四角变换')
        quad = [[float(quad_values[i]),float(quad_values[i+1])] for i in range(0,8,2)]
        native=(round(sw),round(sh))
        from smart_filters import FILTER_BLOCKS, parse as parse_filters
        from quilt_warp import parse_custom, parse_quilt
        legacy = getattr(self, 'legacy', False)
        if legacy and any(tag in layer.tagged_blocks for tag in FILTER_BLOCKS):
            raise ValueError(label+'：旧批次暂不支持产品层智能滤镜')
        try:
            coefficients(quad, native)
            gaussian, panels, curves = (None, None, None) if legacy else parse_filters(layer, data, size)
            mesh = parse_custom(data, quad, native, size, legacy=legacy)
            if b'quiltWarp' in data:
                mesh = parse_quilt(data, size)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
            raise ValueError(label+'：产品滤镜或变形参数无法处理：'+str(exc)) from exc
        if panels and mesh is not None:
            raise ValueError(label+'：暂不支持透视变形滤镜与网格变形组合')
        mask=self.mask(layer,size,label)
        slot={'kind':'slot','native_size':native,'quad':quad,'opacity':self.effective_opacity(layer),'blend':self.blend_name(layer),
              'mask':self.asset(mask) if mask and not validate_only else None,'shadow':self.shadow(layer,label,ignore_color_overlay=not legacy)}
        if not legacy and layer.has_effects() and any(effect.enabled and effect.name == 'ColorOverlay' for effect in layer.effects):
            # Normal overlays depend on each source RGB channel independently.
            ramp = Image.frombytes('L', (256, 1), bytes(range(256))).convert('RGBA')
            colored = self.color_overlays(ramp, layer, label, replaced=True)
            slot['color_overlay_lut'] = [list(colored.getchannel(c).tobytes()) for c in 'RGB']
        if gaussian:
            slot['gaussian_filter'] = gaussian
            self.warnings.append('产品层高斯模糊采用近似合成，请核对边缘。')
        if curves:
            slot['curves_lut'] = curves
            self.warnings.append('产品层曲线智能滤镜按 RGB 8 位近似合成，请核对颜色与明暗。')
        role=getattr(self,'artwork_roles',{}).get(id(layer))
        if role:slot['artwork_role']=role
        if mesh is not None or panels:
            self.index+=1;filename=f'warp_{self.index:04d}.npz'
            if not validate_only:
                self.progress(label+'：正在建立变形映射…')
                try:
                    if panels:
                        from perspective_filter import build_map
                        build_map(panels, quad, size, native, self.folder/filename)
                    else:
                        from quilt_warp import build_uv_map
                        build_uv_map(mesh, self.folder/filename,
                            progress=lambda done,total:self.progress(label+f'：网格 {done}/{total}'))
                except (ValueError, np.linalg.LinAlgError) as exc:
                    raise ValueError(label+'：无法建立变形映射：'+str(exc)) from exc
            slot['warp']=filename
            if panels:
                self.warnings.append('透视变形滤镜采用多面映射，请核对图案位置和面板接缝。')
            else:
                self.warnings.append('网格变形使用缓存近似映射；请先核对图案位置、弯曲边缘和细节。')
        if not validate_only and not getattr(self,'legacy',False):
            from accessory import attach_stake
            attach_stake(self,slot,layer)
        return slot

    @staticmethod
    def empty_raster(layer):
        """Identify empty Photoshop layers without hiding unreadable artwork."""
        if layer.kind not in ('pixel', 'type') or (layer.kind == 'type' and layer.text != ''):
            return False
        return ((layer.width == 0 or layer.height == 0)
                and not layer.has_effects()
                and all(info.length == 2 for info in layer._record.channel_info)
                and layer.topil() is None)

    def compile_layers(self, layers, size, label, force_visible=None):
        from psd_tools.constants import BlendMode
        from psd_adjustments import SUPPORTED_KINDS, compile_adjustment
        ops=[]
        static=Image.new('RGBA',size)
        clip_stack=None
        clip_hidden=False
        from accessory_templates import ChainRun
        run=ChainRun(self,size)
        def flush():
            nonlocal static
            if run.fixed is not None:
                ops.append(run.finish(static))
                static=Image.new('RGBA',size)
                return
            if static.getbbox():
                ops.append({'kind':'static','asset':self.asset(static)})
                static=Image.new('RGBA',size)
        layers=list(layers)
        from scene_quality import dimension_groups, label_content
        dynamic=getattr(self,'target_layer_ids',None)
        axes=dimension_groups(layers) if dynamic and not getattr(self,'legacy',False) else {}
        from accessory import chain_bindings, compile_chain
        bindings=chain_bindings(layers,self) if dynamic and not getattr(self,'legacy',False) else {}
        for index,layer in enumerate(layers):
            # A print placeholder can have a valid replacement transform but
            # no saved pixels or effects to contribute to the original image.
            empty_print = (id(layer) in self.thumbnail_target_ids
                           and (layer.width, layer.height) == (0, 0)
                           and not layer.has_pixels() and not layer.has_effects())
            axis=axes.get(id(layer))
            if empty_print or (layer is not force_visible and not layer.visible and not axis):
                if not layer.clipping:
                    clip_stack=None;clip_hidden=True
                continue
            here=label+'/'+layer.name
            if layer.clipping:
                if clip_hidden:continue
                if clip_stack is None or layer.is_group():
                    raise ValueError(here+'：当前只支持剪贴到普通位图/形状或产品智能对象基层，且基层不透明度需为100%')
            else:
                clip_stack=None;clip_hidden=False
            if self.empty_raster(layer):
                if not layer.clipping:
                    clip_hidden=True
                continue
            blend_if=self.check_layer(layer,here)
            chain=compile_chain(self,layer,size,here,bindings[id(layer)],blend_if,with_original=True) if id(layer) in bindings else None
            if chain is not None:
                static=run.add_chain(static,*chain)
            elif axis:
                if (layer.clipping or layer.has_effects() or blend_if
                        or layer.blend_mode not in (BlendMode.NORMAL,BlendMode.PASS_THROUGH)):
                    raise ValueError(here+'：尺寸组须为普通或穿透组，请移除组级样式和剪贴')
                children=self.compile_layers(list(layer),size,here)
                if not children or not label_content(children):
                    raise ValueError(here+'：尺寸组应包含可见的标注文字或线条，请核对组内混合模式和印花层')
                mask=self.mask(layer,size,here)
                flush()
                ops.append({'kind':'group','ops':children,'dimension_axis':axis,'opacity':layer.opacity,
                            'mask':self.asset(mask) if mask is not None else None})
            elif layer.kind in SUPPORTED_KINDS:
                if layer.blend_mode!=BlendMode.NORMAL or layer.has_effects():
                    raise ValueError(here+'：调整层目前只支持普通模式且无图层样式')
                try:spec=compile_adjustment(layer)
                except ValueError as exc:raise ValueError(here+'：'+str(exc)) from exc
                mask=self.mask(layer,size,here)
                op={'kind':'adjustment','adjustment':layer.kind,'spec':spec,'opacity':layer.opacity,
                    'mask':self.asset(mask) if mask is not None else None}
                flush()
                if layer.clipping:clip_stack['ops'].append(op)
                else:ops.append(op)
                if layer.kind in ('gradientmap','curves','huesaturation','exposure'):
                    self.warnings.append('渐变、曲线、色相/饱和度及曝光按 RGB 8 位近似合成，请先核对颜色与高光。')
            elif layer.kind=='brightnesscontrast':
                if layer.blend_mode!=BlendMode.NORMAL or layer.has_effects():
                    raise ValueError(here+'：亮度/对比度调整层目前只支持普通模式且无图层样式')
                from tone_adjustments import brightness_contrast_lut
                try:lut=brightness_contrast_lut(layer)
                except ValueError as exc:raise ValueError(here+'：'+str(exc)) from exc
                mask=self.mask(layer,size,here)
                op={'kind':'adjustment','adjustment':'brightnesscontrast','lut':lut,'opacity':layer.opacity,
                    'mask':self.asset(mask) if mask is not None else None}
                flush()
                if layer.clipping:clip_stack['ops'].append(op)
                else:ops.append(op)
                self.warnings.append('亮度/对比度使用查找表近似合成，请先核对颜色。')
            elif layer.is_group():
                if layer.has_effects():
                    raise ValueError(here+'：暂不支持组级图层样式')
                if layer.blend_mode == BlendMode.PASS_THROUGH:
                    children=self.compile_layers(list(layer),size,here)
                    mask=self.mask(layer,size,here)
                    flush()
                    if layer.opacity==255 and mask is None:
                        ops.extend(children)
                    else:
                        ops.append({'kind':'group','ops':children,'opacity':layer.opacity,
                                    'mask':self.asset(mask) if mask is not None else None,
                                    'blend':'pass_through'})
                else:
                    children=self.compile_layers(list(layer),size,here)
                    mask=self.mask(layer,size,here)
                    flush();ops.append({'kind':'group','ops':children,'opacity':layer.opacity,'mask':self.asset(mask) if mask else None,
                                        'blend':self.blend_name(layer),'blend_if':blend_if})
            elif (id(layer) in self.target_layer_ids if hasattr(self,'target_layer_ids') else layer.name == self.product_name):
                flush()
                slot=self.slot(layer,size,here)
                slot['blend_if']=blend_if
                if layer.clipping:
                    clip_stack['ops'].append(slot)
                elif index+1<len(layers) and layers[index+1].clipping:
                    self.check_clip_base(layer,here,blend_if)
                    shadow=slot.pop('shadow',None)
                    # Blend the completed clipping group against the backdrop,
                    # rather than blending its base against transparent black.
                    blend=slot.pop('blend','normal')
                    clip_stack={'kind':'clipstack','base_op':slot,'ops':[],'shadow':shadow,'blend':blend}
                    ops.append(clip_stack)
                else:ops.append(slot)
            else:
                if layer.kind not in ('pixel','smartobject','type','shape'):
                    raise ValueError(here+'：暂不支持此类调整/填充图层（'+layer.kind+'），请在副本中预先栅格化')
                bitmap=layer.topil()
                if bitmap is None:
                    raise ValueError(here+'：PSD 中没有可读取的图层像素，请在 Photoshop 中重新保存，或将固定层栅格化')
                full=Image.new('RGBA',size)
                full.alpha_composite(bitmap.convert('RGBA'),dest=(layer.left,layer.top))
                # Saved static layer pixels already contain the vector outline.
                # Keep that cache, including its antialiased edge, rather than
                # multiplying the same outline into its alpha a second time.
                mask=self.mask(layer,size,here,include_vector=False)
                if mask is not None and layer.kind=='shape' and layer.has_mask() and not layer.mask.has_real():
                    if ImageChops.difference(full.getchannel('A'),mask).getbbox() is None:
                        mask=None
                if mask:full.putalpha(ImageChops.multiply(full.getchannel('A'),mask))
                overlay_supported = not layer.clipping or id(layer) in self.thumbnail_target_ids
                if overlay_supported:
                    full=self.color_overlays(full,layer,here)
                shadow=self.shadow(layer,here,ignore_color_overlay=overlay_supported)
                eff_opacity = self.effective_opacity(layer)
                if shadow and not layer.clipping:shadow=dict(shadow,opacity=shadow['opacity']*eff_opacity/255)
                if layer.clipping:
                    # The renderer draws the shadow inside the clipping group.
                    # Store the unattenuated alpha for the shadow's source shape.
                    clip_stack['ops'].append({'kind':'static','asset':self.asset(full),'opacity':eff_opacity,
                                             'shadow':shadow,'blend':self.blend_name(layer),'blend_if':blend_if})
                elif index+1<len(layers) and layers[index+1].clipping:
                    self.check_clip_base(layer,here,blend_if)
                    flush()
                    clip_stack={'kind':'clipstack','base':self.asset(full),'ops':[],'shadow':shadow,'blend':self.blend_name(layer)}
                    ops.append(clip_stack)
                elif layer.blend_mode not in (BlendMode.NORMAL, BlendMode.PASS_THROUGH) or blend_if:
                    flush()
                    if shadow:
                        ink=add_shadow(Image.new('RGBA',size),full,shadow)
                        if ink.getbbox():ops.append({'kind':'static','asset':self.asset(ink)})
                    ops.append({'kind':'static','asset':self.asset(apply_opacity(full,eff_opacity)),
                                'blend':self.blend_name(layer),'blend_if':blend_if})
                else:
                    if run.fixed is not None:
                        run.add_static(full,shadow,eff_opacity)
                    static=add_shadow(static,full,shadow)
                    full=apply_opacity(full,eff_opacity)
                    static=Image.alpha_composite(static,full)
        flush()
        return ops


def slot_count(ops):
    return sum(1 if op['kind']=='slot' else
               slot_count(op['ops']) + (slot_count([op['base_op']]) if op.get('base_op') else 0)
               if op['kind'] in ('group','clipstack') else 0 for op in ops)


def has_product(layer,name):
    if layer.is_group():return any(has_product(child,name) for child in layer)
    return layer.name==name


def compile_psds(paths, cache_root, product_name='PRODUCT', progress=lambda text:None):
    from psd_tools import PSDImage
    from psd_tools.constants import ColorMode
    if not paths or not product_name.strip():raise ValueError('请选择 PSD 并填写需要替换的图层名')
    dest=unique_dir(cache_root,Path(paths[0]).stem+'_模板')
    compiler=Compiler(dest,product_name.strip())
    compiler.progress=progress
    scenes=[]
    try:
        for path in paths:
            progress('读取 '+Path(path).name)
            psd=PSDImage.open(path)
            if psd.color_mode != ColorMode.RGB or psd.depth!=8:
                raise ValueError(Path(path).name+'：请先在 Photoshop 副本中转换为 RGB、8 位再导入')
            w,h=psd.size
            if max(w,h)>8192 or w*h>32_000_000:raise ValueError('PSD 画布超过当前上限：8192 边长、3200 万像素')
            roots=list(psd)
            def all_layers(container):
                for item in container:
                    if item.is_group():yield from all_layers(item)
                    else:yield item
            from psd_tools.constants import Tag
            def source_id(item):
                if item.kind!='smartobject':return None
                for tag in (Tag.SMART_OBJECT_LAYER_DATA1,Tag.SMART_OBJECT_LAYER_DATA2):
                    if tag in item.tagged_blocks:
                        value=item.tagged_blocks.get_data(tag).data.get(b'Idnt')
                        return str(getattr(value,'value',value)).rstrip('\x00') if value is not None else None
            entries=list(all_layers(psd))
            target_ids={source_id(item) for item in entries if item.name==product_name.strip()}
            target_ids.discard(None)
            untouched=[item.name for item in entries if item.name!=product_name.strip() and source_id(item) in target_ids]
            if untouched:
                compiler.warnings.append('同源智能对象 '+', '.join(dict.fromkeys(untouched))+' 未命名为 '+product_name+'，将保留原内容；如需替换请改成相同图层名。')
            scene_groups=[layer for layer in roots if layer.is_group() and has_product(layer,product_name.strip())]
            targets=list(reversed(scene_groups)) if scene_groups else [None]
            for target in targets:
                name=Path(path).stem+('_'+target.name if target else '')
                active=[layer for layer in roots if layer not in scene_groups or layer is target]
                ops=compiler.compile_layers(active,psd.size,name,force_visible=target)
                count=slot_count(ops)
                if not count:raise ValueError(name+'：没有可见的 '+product_name+' 智能对象')
                scenes.append({'name':safe_name(name),'width':w,'height':h,'ops':ops,'slots':count})
            progress(Path(path).name+' 处理完成')
        data={'version':VERSION,'product_name':product_name,'sources':[str(Path(p).resolve()) for p in paths],
              'scenes':scenes,'warnings':list(dict.fromkeys(compiler.warnings)),
              'note':'固定图层使用 PSD 保存的栅格像素；下层灰度混合颜色带、亮度/对比度、投影及网格为近似。请先预览确认。'}
        write_json(dest/'template.json',data)
        return dest/'template.json'
    except Exception as exc:
        (dest/'导入失败.txt').write_text(str(exc),encoding='utf-8')
        raise


def _ensure_visible_artwork(artwork):
    """Reject 100% transparent blank artworks in memory (zero disk I/O) before compositing."""
    alpha = artwork.getchannel('A') if artwork.mode == 'RGBA' else artwork.convert('RGBA').getchannel('A')
    if alpha.getbbox() is None:
        raise ValueError('图片完全透明，印花不会出现在成品中')


def _file_may_have_transparency(path):
    """Fast header check for whether an artwork file can contain an alpha channel."""
    suffix = Path(path).suffix.lower()
    if suffix in ('.jpg', '.jpeg', '.bmp'):
        return False
    if suffix == '.png':
        try:
            with open(path, 'rb', buffering=0) as fp:
                head = fp.read(4096)
        except OSError:
            return True
        if len(head) >= 26 and head[:8] == b'\x89PNG\r\n\x1a\n' and head[12:16] == b'IHDR':
            color_type = head[25]
            if color_type in (4, 6):
                return True
            if color_type in (0, 2, 3):
                pos = 8
                n = len(head)
                while pos + 12 <= n:
                    chunk_len = int.from_bytes(head[pos:pos + 4], 'big')
                    chunk_type = head[pos + 4:pos + 8]
                    if chunk_type == b'tRNS':
                        return True
                    if chunk_type == b'IDAT':
                        return False
                    next_pos = pos + 12 + chunk_len
                    if next_pos <= pos or next_pos > n:
                        return True
                    pos = next_pos
                return True
    return True


def normalize_edge_alpha(image, *, preserve_alpha=False):
    """Strip 1px near-opaque anti-alias border on non-alpha-preserving modes without reloading from disk."""
    if preserve_alpha or min(image.size) <= 2:
        return image
    alpha = image.getchannel('A') if image.mode == 'RGBA' else image.convert('RGBA').getchannel('A')
    if 224 <= alpha.getextrema()[0] < 255 and alpha.crop((1, 1, image.width - 1, image.height - 1)).getextrema() == (255, 255):
        copied = image.copy() if image.mode == 'RGBA' else image.convert('RGBA')
        copied.putalpha(Image.new('L', copied.size, 255))
        return copied
    return image


def load_image(path,preserve_alpha=False):
    with Image.open(path) as src:
        im=ImageOps.exif_transpose(src)
        alpha=im.convert('RGBA').getchannel('A')
        if not preserve_alpha and min(im.size)>2 and 224<=alpha.getextrema()[0]<255 and alpha.crop((1,1,im.width-1,im.height-1)).getextrema()==(255,255):
            alpha=Image.new('L',im.size,255)
        rgb=im.convert('RGB')
        if im.info.get('icc_profile'):
            try:
                rgb=ImageCms.profileToProfile(im.convert('CMYK') if im.mode=='CMYK' else rgb,
                    ImageCms.ImageCmsProfile(io.BytesIO(im.info['icc_profile'])),ImageCms.createProfile('sRGB'),outputMode='RGB')
            except Exception as exc:raise ValueError('无法读取输入图的颜色配置文件') from exc
        elif im.mode=='CMYK':raise ValueError('CMYK 产品图缺少颜色配置文件，请转换为 sRGB')
        rgb=rgb.convert('RGBA');rgb.putalpha(alpha)
        return rgb


def adjust_artwork_brightness(artwork, amount):
    """Lift or lower the midtones while preserving alpha and near-white padding."""
    white_edge = 249
    curve = []
    for value in range(256):
        position = min(value, white_edge) / white_edge
        curve.append(round(value + amount * 4 * position * (1 - position)))
    return artwork.point(curve * 3 + list(range(256)))


def auto_fit_info(im,size,policy=2):
    """Explain geometric placement for one artwork and one native print area."""
    alpha=im.getchannel('A') if im.mode=='RGBA' else im.convert('RGBA').getchannel('A')
    bounds=alpha.getbbox()
    if bounds is None:raise ValueError('印花图片完全透明，没有可放置的内容')
    has_alpha=alpha.getextrema()[0]<255
    source_size=(bounds[2]-bounds[0],bounds[3]-bounds[1]) if has_alpha else im.size
    ratio=(source_size[0]/source_size[1])/(size[0]/size[1])
    retained=min(ratio,1/ratio)
    if policy==1:
        mode='contain' if has_alpha or retained<0.92 else 'cover'
        reason=('透明图：去除外围透明留白，等比完整放入印区' if has_alpha else
                '比例接近：居中铺满，裁切不超过 8%' if mode=='cover' else
                '比例差异较大：等比完整保留画面')
    else:
        histogram=alpha.crop(bounds).histogram() if has_alpha else None
        rectangular=not has_alpha or sum(histogram[250:])/((bounds[2]-bounds[0])*(bounds[3]-bounds[1]))>=.98
        mode='cover' if rectangular else 'contain'
        reason=('满版图：等比铺满印区，比例不同时居中裁切' if rectangular else
                '透明图案：去除外围透明留白，等比完整放入印区')
    return dict(mode=mode,reason=reason,has_alpha=has_alpha,retained_fraction=retained,
                bounds=list(bounds) if has_alpha else None)


def prepare_cover_artwork(im, *, return_box=False):
    """V7 semantics: trim transparent margins and near-neutral white outer padding."""
    im=im.convert('RGBA') if im.mode!='RGBA' else im
    bounds=im.getchannel('A').getbbox()
    if bounds is None:raise ValueError('印花图片完全透明，没有可放置的内容')
    if bounds!=(0,0,*im.size):im=im.crop(bounds)
    corner=im.getpixel((0,0))
    if corner[3]<250 or min(corner[:3])<250 or max(corner[:3])-min(corner[:3])>2:
        return (im,bounds) if return_box else im
    left,top,right,bottom=im.width,im.height,0,0
    # Limit scratch buffers even for large source images; never turn white pixels transparent.
    for y in range(0,im.height,256):
        tile=np.asarray(im.crop((0,y,im.width,min(y+256,im.height))))
        rgb=tile[:,:,:3];low=rgb.min(axis=2);high=rgb.max(axis=2)
        content=(low<250)|((high-low)>2)|(tile[:,:,3]<250)
        rows=np.flatnonzero(content.any(axis=1));cols=np.flatnonzero(content.any(axis=0))
        if rows.size:
            top=min(top,y+int(rows[0]));bottom=max(bottom,y+int(rows[-1])+1)
            left=min(left,int(cols[0]));right=max(right,int(cols[-1])+1)
    if right>left and bottom>top and (left,top,right,bottom)!=(0,0,*im.size):
        im=im.crop((left,top,right,bottom))
        bounds=(bounds[0]+left,bounds[1]+top,bounds[0]+right,bounds[1]+bottom)
    return (im,bounds) if return_box else im


def cover_with_bleed(im,size):
    scale=max(size[0]/im.width,size[1]/im.height)*1.01
    width=max(size[0],math.ceil(im.width*scale));height=max(size[1],math.ceil(im.height*scale))
    left=(width-size[0])//2;top=(height-size[1])//2
    # Sample the centered crop directly; extreme panoramas must not allocate
    # a giant intermediate merely to discard almost all of it afterward.
    box=(left*im.width/width,top*im.height/height,
         (left+size[0])*im.width/width,(top+size[1])*im.height/height)
    return im.resize(size,Image.Resampling.BICUBIC,box=box)


def artwork_content_size(im):
    alpha=im.getchannel('A') if im.mode=='RGBA' else im.convert('RGBA').getchannel('A')
    bounds=alpha.getbbox()
    if bounds is None:raise ValueError('印花图片完全透明，没有可放置的内容')
    return bounds[2]-bounds[0],bounds[3]-bounds[1]


def rotation_for_size(source_size,target_size,orientation):
    if orientation not in ORIENTATIONS:raise ValueError('印花方向设置无效')
    if orientation!='auto':return {'original':0,'cw90':90,'ccw90':270,'rotate180':180}[orientation]
    source_ratio=source_size[0]/source_size[1];target_ratio=target_size[0]/target_size[1]
    # Near-square images/print areas have no reliable horizontal/vertical choice.
    opposite=(source_ratio>1.1 and target_ratio<1/1.1) or (source_ratio<1/1.1 and target_ratio>1.1)
    return 90 if opposite else 0


def combined_rotation(base,rotation):
    if isinstance(rotation,bool) or not isinstance(rotation,(int,float)) or not math.isfinite(rotation) or not -180<=rotation<=180:
        raise ValueError('印花角度请填写 -180～180 度的数字')
    angle=(base+rotation)%360
    return int(angle) if angle==int(angle) else angle


def orientation_info(im,size,orientation,rotation=0):
    source_size=artwork_content_size(im) if orientation=='auto' else im.size
    angle=combined_rotation(rotation_for_size(source_size,size,orientation),rotation)
    reason=(f'顺时针旋转{angle:g}°后适配' if 0<angle<=180 else f'逆时针旋转{360-angle:g}°后适配' if angle>180 else
            '横竖方向匹配，保持原方向' if orientation=='auto' and rotation==0 else '保持原方向')
    return dict(rotation=angle,reason=reason)


def rotate_artwork(im,angle):
    return im if angle==0 else im.transpose({90:Image.Transpose.ROTATE_270,270:Image.Transpose.ROTATE_90,180:Image.Transpose.ROTATE_180}[angle])


def fit_rotated_artwork(im,size,mode,angle,preserve_alpha=False,policy=2):
    """Rotate inside the native print plane; its outer geometry never changes."""
    if mode=='auto':
        info=auto_fit_info(im,size,policy=policy)
        if info['has_alpha']:im=im.crop(info['bounds'])
        mode=info['mode'];preserve_alpha=True
    radians=math.radians(angle);c=math.cos(radians);s=math.sin(radians)
    w,h=im.size;tw,th=size
    if mode in ('cover','cover_bleed'):
        scale=max((abs(c)*tw+abs(s)*th)/w,(abs(s)*tw+abs(c)*th)/h)
        if mode=='cover_bleed':scale*=1.01
        sx=sy=scale
    elif mode=='contain':
        sx=sy=min(tw/(abs(c)*w+abs(s)*h),th/(abs(s)*w+abs(c)*h))
    elif mode=='stretch':
        sx=tw/(abs(c)*w+abs(s)*h);sy=th/(abs(s)*w+abs(c)*h)
    else:raise ValueError('适配方式无效')
    a,b=c/sx,s/sy;d,e=-s/sx,c/sy
    matrix=(a,b,w/2-a*tw/2-b*th/2,d,e,h/2-d*tw/2-e*th/2)
    image=im if im.mode=='RGBA' else im.convert('RGBA')
    # AFFINE/BICUBIC samples a small fixed neighbourhood, so a large original
    # must be low-pass filtered before shrinking or fine details produce moire.
    # This intermediate only shrinks; keep the exact center via row scaling.
    # Row lengths of the inverse transform give the source-pixel footprint on
    # each source axis, including rotated, unequal stretch factors.
    reduction_x=min(1,1/math.hypot(a,b));reduction_y=min(1,1/math.hypot(d,e))
    if reduction_x<1 or reduction_y<1:
        reduced=(max(1,math.ceil(w*reduction_x)),max(1,math.ceil(h*reduction_y)))
        image=image.resize(reduced,Image.Resampling.LANCZOS)
        rx,ry=reduced[0]/w,reduced[1]/h
        matrix=tuple(value*(rx if index<3 else ry) for index,value in enumerate(matrix))
    fill=(255,255,255,255) if mode=='contain' and not preserve_alpha else (0,0,0,0)
    return image.transform(size,Image.Transform.AFFINE,matrix,Image.Resampling.BICUBIC,fillcolor=fill)


def fit_image(im,size,mode,preserve_alpha=False,policy=2,orientation='original',rotation=0):
    if mode=='cover_bleed':im=prepare_cover_artwork(im)
    angle=orientation_info(im,size,orientation,rotation=rotation)['rotation'] if orientation!='original' or rotation else 0
    if angle not in (0,90,180,270):return fit_rotated_artwork(im,size,mode,angle,preserve_alpha=preserve_alpha,policy=policy)
    if angle:im=rotate_artwork(im,angle)
    if mode=='cover_bleed':return cover_with_bleed(im,size)
    if mode=='auto':
        info=auto_fit_info(im,size,policy=policy)
        if info['has_alpha']:im=im.crop(info['bounds'])
        mode=info['mode']
        preserve_alpha=True
    if mode=='stretch':return im.resize(size,Image.Resampling.LANCZOS)
    if mode=='cover':return ImageOps.fit(im,size,Image.Resampling.LANCZOS,centering=(0.5,0.5))
    if mode!='contain':raise ValueError('适配方式无效')
    placed=ImageOps.contain(im,size,Image.Resampling.LANCZOS)
    canvas=Image.new('RGBA',size,(0,0,0,0) if preserve_alpha else 'white')
    canvas.paste(placed,((size[0]-placed.width)//2,(size[1]-placed.height)//2))
    return canvas


_DEFAULT_FIT_IMAGE = fit_image
_DEFAULT_PREPARE_COVER_ARTWORK = prepare_cover_artwork


def placement_values(settings=None):
    settings=settings or {}
    values=[]
    for key,default,low,high in (('scale',100,10,300),('offset_x',0,-100,100),('offset_y',0,-100,100)):
        value=settings.get(key,default)
        if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or not low<=value<=high:
            raise ValueError(f'{key} 请填写 {low}～{high} 的数字')
        values.append(value)
    return tuple(values)


def prepare_placement_artwork(artwork,size,mode,fit_policy=2,orientation='original',rotation=0):
    """Return uncropped artwork and Canvas-style source-to-native affine geometry."""
    im=artwork.convert('RGBA') if artwork.mode!='RGBA' else artwork
    if mode=='cover_bleed':im=prepare_cover_artwork(im)
    angle=orientation_info(im,size,orientation,rotation)['rotation'] if orientation!='original' or rotation else 0
    if angle in (0,90,180,270):
        im=rotate_artwork(im,angle);angle=0
    preserve_alpha=mode=='auto'
    if mode=='auto':
        info=auto_fit_info(im,size,policy=fit_policy)
        if info['has_alpha']:im=im.crop(info['bounds'])
        mode=info['mode']
    w,h=im.size;tw,th=size
    c=math.cos(math.radians(angle));s=math.sin(math.radians(angle))
    if angle:
        if mode in ('cover','cover_bleed'):
            sx=sy=max((abs(c)*tw+abs(s)*th)/w,(abs(s)*tw+abs(c)*th)/h)*(1.01 if mode=='cover_bleed' else 1)
        elif mode=='contain':sx=sy=min(tw/(abs(c)*w+abs(s)*h),th/(abs(s)*w+abs(c)*h))
        elif mode=='stretch':sx=tw/(abs(c)*w+abs(s)*h);sy=th/(abs(s)*w+abs(c)*h)
        else:raise ValueError('适配方式无效')
        a,b,cc,d=sx*c,sy*s,-sx*s,sy*c
        x=tw/2-a*w/2-cc*h/2;y=th/2-b*w/2-d*h/2
    else:
        if mode=='cover_bleed':
            scale=max(tw/w,th/h)*1.01
            rw=max(tw,math.ceil(w*scale));rh=max(th,math.ceil(h*scale))
            x=-((rw-tw)//2);y=-((rh-th)//2)
        elif mode=='cover':
            scale=max(tw/w,th/h);rw=w*scale;rh=h*scale
            x=(tw-rw)/2;y=(th-rh)/2
        elif mode=='contain':
            # Match Pillow's integer contain geometry, without allocating it.
            rw,rh=w,h
            if w/h!=tw/th:
                if w/h>tw/th:rw=tw;rh=round(h/w*tw)
                else:rh=th;rw=round(w/h*th)
            else:rw,rh=tw,th
            rw=max(1,rw);rh=max(1,rh)
            x=(tw-rw)//2;y=(th-rh)//2
        elif mode=='stretch':rw,rh=tw,th;x=y=0
        else:raise ValueError('适配方式无效')
        a,b,cc,d=rw/w,0,0,rh/h
    corners=[(a*u+cc*v+x,b*u+d*v+y) for u,v in ((0,0),(w,0),(w,h),(0,h))]
    left=min(p[0] for p in corners);top=min(p[1] for p in corners)
    return im,dict(affine=[a,b,cc,d,x,y],x=left,y=top,
        width=max(p[0] for p in corners)-left,height=max(p[1] for p in corners)-top,
        rotation=angle,mode=mode,preserve_alpha=preserve_alpha)


def placed_artwork_sample(artwork,size,mode,placement,fit_policy,orientation,rotation,reference_size):
    scale,dx,dy=placement;scale/=100
    image,layout=prepare_placement_artwork(artwork,reference_size,mode,fit_policy,orientation,rotation)
    a,b,c,d,x,y=layout['affine'];tw,th=reference_size
    a*=scale;b*=scale;c*=scale;d*=scale
    x=tw/2+(x-tw/2)*scale+tw*dx/100
    y=th/2+(y-th/2)*scale+th*dy/100
    left=tw/2+(layout['x']-tw/2)*scale+tw*dx/100
    top=th/2+(layout['y']-th/2)*scale+th*dy/100
    overflow=(left < -1e-6 or top < -1e-6 or left+layout['width']*scale > tw+1e-6
              or top+layout['height']*scale > th+1e-6)
    det=a*d-b*c
    matrix=(d/det,-c/det,(c*y-d*x)/det,-b/det,a/det,(b*x-a*y)/det)
    if tuple(reference_size)!=tuple(size):
        # Sample the same full-size layout onto a smaller grid without allocating that plane.
        rx,ry=tw/size[0],th/size[1]
        matrix=(matrix[0]*rx,matrix[1]*ry,matrix[2],matrix[3]*rx,matrix[4]*ry,matrix[5])
    # Bound allocations to the input image and final native plane, even for
    # extreme panoramas or 300% placement. Low-pass before affine downsampling.
    ia,ib,_,id_,ie,_=matrix
    rx=min(1,1/math.hypot(ia,ib));ry=min(1,1/math.hypot(id_,ie))
    if rx<1 or ry<1:
        w,h=image.size
        reduced=(max(1,math.ceil(w*rx)),max(1,math.ceil(h*ry)))
        image=image.resize(reduced,Image.Resampling.LANCZOS)
        matrix=tuple(value*(reduced[0]/w if index<3 else reduced[1]/h) for index,value in enumerate(matrix))
    return image,matrix,layout,overflow


def project_placed_artwork(image, size, matrix, projection):
    # Compose the scene-to-slot homography with the slot-to-artwork affine.
    # Sampling the scene directly avoids clipping to an intermediate slot canvas.
    x=projection[:3];y=projection[3:6];denominator=(*projection[6:],1)
    def row(a,b,c):
        return tuple(a*u+b*v+c*w for u,v,w in zip(x,y,denominator))
    coeff=(*row(*matrix[:3]),*row(*matrix[3:]),*projection[6:])
    return image.transform(size,Image.Transform.PERSPECTIVE,coeff,Image.Resampling.BICUBIC)


class Renderer:
    def __init__(self, manifest, *, lazy_python_assets=False):
        self.path=Path(manifest)
        self.data=json.loads(self.path.read_text(encoding='utf-8'))
        if self.data.get('version') not in (1,2,3,4,VERSION) or not self.data.get('scenes'):raise ValueError('模板版本无效或没有场景')
        self._assets={}
        self.mask_bounds={}
        self._warp_maps={}
        self._fixed_images={}
        self._fixed_settings=None
        self._fixed_lock=threading.Lock()
        self._static_layers_map={}
        self._python_assets_lock=threading.Lock()
        self._python_assets_loaded=False
        self.allow_placement_overflow=bool(self.data.get('workbench'))
        self._rust_owner=id(self)
        self._rust_lock=threading.Lock()
        self._rust_handle=None
        self._rust_load_failed=False
        self._rust_closed=False
        if not lazy_python_assets:
            self._ensure_python_assets()

    def _ensure_python_assets(self):
        if getattr(self, '_python_assets_loaded', True) or getattr(self, '_rust_owner', None) != id(self):
            return
        with self._python_assets_lock:
            if self._python_assets_loaded:
                return
            from accessory import accessory_asset_names
            assets = self._assets
            warp_maps = self._warp_maps
            static_layers = self._static_layers_map
            def walk(ops):
                for op in ops:
                    names=[op[key] for key in ('asset','mask','base') if op.get(key)]
                    for name in (*names,*accessory_asset_names(op)):
                        if name not in assets:
                            file=(self.path.parent/name).resolve()
                            if file.parent!=self.path.parent.resolve():raise ValueError('模板素材路径无效')
                            with Image.open(file) as im:assets[name]=im.copy()
                    if op['kind'] in ('group','clipstack'):walk(op['ops'])
                    if op.get('base_op'):walk([op['base_op']])
                    if op['kind']=='slot':op['coeff']=coefficients(op['quad'],op['native_size'])
                    if op.get('warp') and op['warp'] not in warp_maps:
                        from quilt_warp import load_map
                        file=(self.path.parent/op['warp']).resolve()
                        if file.parent!=self.path.parent.resolve():raise ValueError('网格素材路径无效')
                        warp_maps[op['warp']]=load_map(file)
                    if op['kind']=='static':
                        layer=assets[op['asset']]
                        if op.get('mask'):
                            layer=layer.copy();layer.putalpha(ImageChops.multiply(layer.getchannel('A'),assets[op['mask']]))
                        shadow=op.get('shadow')
                        if shadow:shadow=dict(shadow,opacity=shadow['opacity']*op.get('opacity',255)/255)
                        static_layers[id(op)]=(apply_opacity(layer,op.get('opacity',255)),shadow_image(layer,shadow))
            for scene in self.data['scenes']:walk(scene['ops'])
            self._python_assets_loaded = True

    @property
    def assets(self):
        self._ensure_python_assets()
        return self._assets

    @assets.setter
    def assets(self, value):
        self._assets = value

    @property
    def warp_maps(self):
        self._ensure_python_assets()
        return self._warp_maps

    @warp_maps.setter
    def warp_maps(self, value):
        self._warp_maps = value

    @property
    def _static_layers(self):
        self._ensure_python_assets()
        return self._static_layers_map

    @_static_layers.setter
    def _static_layers(self, value):
        self._static_layers_map = value

    def close(self):
        if getattr(self, '_rust_owner', None) != id(self):
            return
        lock = getattr(self, '_rust_lock', None)
        handle = None
        if lock is not None:
            with lock:
                self._rust_closed = True
                handle = getattr(self, '_rust_handle', None)
                self._rust_handle = None
        else:
            self._rust_closed = True
            handle = getattr(self, '_rust_handle', None)
            self._rust_handle = None
        if handle is not None:
            handle.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _get_rust_handle(self):
        if getattr(self, '_rust_owner', None) != id(self):
            return None
        with self._rust_lock:
            if self._rust_closed or self._rust_load_failed:
                return None
            if self._rust_handle is not None:
                return self._rust_handle
            import rust_engine
            if not rust_engine.is_available():
                self._rust_load_failed = True
                return None
            try:
                self._rust_handle = rust_engine.RustTemplateHandle(self.path)
                return self._rust_handle
            except Exception:
                self._rust_load_failed = True
                return None

    def _scene_index(self, scene):
        for index, candidate in enumerate(self.data['scenes']):
            if candidate is scene:
                return index
        return None

    @staticmethod
    def _iter_ops(ops):
        for op in ops:
            yield op
            if op.get('ops'):
                yield from Renderer._iter_ops(op['ops'])
            if op.get('base_op'):
                yield from Renderer._iter_ops((op['base_op'],))

    def _slot_edge_info(self):
        data_id = id(self.data)
        cached = getattr(self, '_cached_slot_edge_info', None)
        if cached is not None and cached[0] == data_id:
            return cached[1], cached[2]
        largest = 0
        is_draft = False
        for scene in self.data.get('scenes', ()):
            if scene.get('fixed'):
                continue
            for op in self._iter_ops(scene.get('ops', ())):
                if op.get('kind') == 'slot':
                    ns = op.get('native_size') or ()
                    if len(ns) == 2:
                        largest = max(largest, int(ns[0]), int(ns[1]))
                    if op.get('preview_native_size'):
                        is_draft = True
        self._cached_slot_edge_info = (data_id, largest, is_draft)
        return largest, is_draft

    def _acrylic_work_edge(self, settings=None):
        slot_edge, is_draft = self._slot_edge_info()
        if slot_edge <= 0:
            return None
        if slot_edge <= 1280:
            base = min(1600, max(720 if is_draft else 1024, math.ceil(slot_edge * 1.25)))
        else:
            base = min(2400, max(1600, slot_edge))
        opts = settings if isinstance(settings, dict) else {}
        scale_pct = placement_values(opts)[0]
        if scale_pct > 100:
            base = min(4096, math.ceil(base * scale_pct / 100.0))
        return base

    def _prepare_rust_acrylic(self, scene, artwork, options, prepared):
        if scene.get('fixed') or not options.get('acrylic'):
            return artwork, (prepared.get('_rust_session') if isinstance(prepared, dict) else None)
        from accessory import prepare_scene_artwork
        acrylic_art, _ = prepare_scene_artwork(
            scene, artwork, options, prepared, max_edge=self._acrylic_work_edge(options)
        )
        session = None
        if (isinstance(prepared, dict)
                and '_rust_acrylic_sessions' in prepared
                and self._get_rust_handle() is not None):
            sessions = prepared['_rust_acrylic_sessions']
            art_id = id(acrylic_art)
            if art_id not in sessions:
                import rust_engine
                try:
                    sessions[art_id] = rust_engine.RustArtworkSession.from_image(acrylic_art)
                except Exception:
                    sessions[art_id] = None
            session = sessions[art_id]
        return acrylic_art, session

    def _can_use_rust(self, scene, artwork, settings=None):
        if getattr(self, '_rust_owner', None) != id(self):
            return False
        if getattr(self, '_rust_closed', False):
            return False
        if fit_image is not _DEFAULT_FIT_IMAGE or prepare_cover_artwork is not _DEFAULT_PREPARE_COVER_ARTWORK:
            return False
        import rust_engine
        return rust_engine.can_render_scene(self.data, scene, artwork, settings)

    def _render_scene_rust(
        self, scene_index, scene, artwork, mode, *,
        fit_policy=2, orientation='original', rotation=0, placement=None,
        target=(0, 0), output_format='rgba', artwork_session=None,
    ):
        handle = self._get_rust_handle()
        if handle is None:
            return None
        scale, offset_x, offset_y = placement_values(placement)
        opts = placement if isinstance(placement, dict) else {}
        import rust_engine
        inner_parallel = opts.get('_inner_parallel', getattr(self, '_batch_inner_parallel', None))
        disable_clip_roi = bool(opts.get('_disable_clip_roi', False))
        disable_prescale = bool(opts.get('_disable_prescale', False))
        extra_flags = {}
        if inner_parallel is not None:
            extra_flags['inner_parallel'] = bool(inner_parallel)
        if disable_clip_roi:
            extra_flags['disable_clip_roi'] = True
        if disable_prescale:
            extra_flags['disable_prescale'] = True
        if (artwork_session is not None
                and type(handle).render_scene is rust_engine._DEFAULT_HANDLE_RENDER_SCENE):
            return handle.render_scene_prepared(
                scene_index,
                scene,
                artwork_session,
                fit=mode,
                fit_policy=fit_policy,
                orientation=orientation,
                rotation=rotation,
                scale=scale,
                offset_x=offset_x,
                offset_y=offset_y,
                target_width=target[0],
                target_height=target[1],
                output_format=output_format,
                normal_print_blend=bool(opts.get('normal_print_blend', False)),
                allow_placement_overflow=bool(self.allow_placement_overflow),
                performance_mode=opts.get('performance_mode', 'balanced'),
                **extra_flags,
            )
        return handle.render_scene(
            scene_index,
            scene,
            artwork,
            fit=mode,
            fit_policy=fit_policy,
            orientation=orientation,
            rotation=rotation,
            scale=scale,
            offset_x=offset_x,
            offset_y=offset_y,
            trim=False,
            brightness=0,
            target_width=target[0],
            target_height=target[1],
            output_format=output_format,
            normal_print_blend=bool(opts.get('normal_print_blend', False)),
            allow_placement_overflow=bool(self.allow_placement_overflow),
            performance_mode=opts.get('performance_mode', 'balanced'),
            **extra_flags,
        )

    def scaled_preview(self, max_edge=720):
        from preview_renderer import scaled_renderer
        return scaled_renderer(self, max_edge)

    def project_slot(self, image, size, op):
        coeff = op['coeff']
        mask = op.get('mask')
        transform = Image.Transform.PERSPECTIVE
        sample = Image.Resampling.BICUBIC
        # Blur samples outside the mask before the mask is applied.
        if not mask or op.get('gaussian_filter'):
            return image.transform(size, transform, coeff, sample)
        if mask not in self.mask_bounds:
            self.mask_bounds[mask] = self.assets[mask].getbbox()
        box = self.mask_bounds[mask]
        if not box or box == (0, 0, *size):
            return image.transform(size, transform, coeff, sample)
        x, y, right, bottom = box
        a,b,c,d,e,f,g,h = coeff
        denominator = 1 + g*x + h*y
        if abs(denominator) < 1e-6:
            return image.transform(size, transform, coeff, sample)
        shifted = (a,b,a*x+b*y+c,d,e,d*x+e*y+f,g,h)
        result = Image.new('RGBA', size)
        with image.transform((right-x,bottom-y), transform, tuple(v/denominator for v in shifted), sample) as region:
            result.paste(region,(x,y))
        return result

    def render_scene(self,scene,artwork,mode,prepared,fit_policy=2,orientation='original',rotation=0,placement=None):
        size=(scene['width'],scene['height'])
        original_artwork=artwork
        placement_key=placement_values(placement)
        placed=placement_key!=(100,0,0)
        opts = placement if isinstance(placement, dict) else {}
        if self._can_use_rust(scene, artwork, opts):
            scene_index = self._scene_index(scene)
            if scene_index is not None:
                rust_options = dict(opts, fit=mode, fit_policy=fit_policy, orientation=orientation, rotation=rotation)
                rust_artwork, rust_session = self._prepare_rust_acrylic(scene, artwork, rust_options, prepared)
                try:
                    rendered = self._render_scene_rust(
                        scene_index, scene, rust_artwork, mode,
                        fit_policy=fit_policy, orientation=orientation,
                        rotation=rotation, placement=opts,
                        target=(0, 0), output_format='rgba',
                        artwork_session=rust_session,
                    )
                    if rendered is not None:
                        return rendered
                except Exception:
                    pass
        self._ensure_python_assets()
        from accessory import prepare_scene_artwork, render_chain, render_stake
        options=dict(placement or {},fit=mode,fit_policy=fit_policy,orientation=orientation,rotation=rotation)
        artwork,attachment=prepare_scene_artwork(scene,artwork,options,prepared,max_edge=self._acrylic_work_edge(opts))
        if artwork is not original_artwork:
            # Native fitted planes are shared across scenes of the same product.
            # Keep each acrylic width separate from the unmodified print.
            prepared=prepared.setdefault(('decorated',id(artwork)),{})
        def compose(ops,initial=None,region=None):
            from blend_modes import composite_rgba
            local_size=(region[2]-region[0],region[3]-region[1]) if region else size
            canvas=initial.copy() if initial is not None else Image.new('RGBA',local_size)
            for op in ops:
                if op.get('dimension_axis'):
                    from scene_quality import artwork_axis
                    if 'dimension_axis' not in prepared:
                        prepared['dimension_axis']=artwork_axis(original_artwork)
                    if op['dimension_axis']!=prepared['dimension_axis']:
                        continue
                if op['kind']=='adjustment':
                    from tone_adjustments import apply_lut_rgba
                    mask=self.assets[op['mask']] if op.get('mask') else None
                    if mask is not None and region:mask=mask.crop(region)
                    if op.get('spec'):
                        from psd_adjustments import apply_adjustment_rgba
                        canvas=apply_adjustment_rgba(canvas,op['spec'],mask=mask,opacity=op.get('opacity',255))
                    else:
                        canvas=apply_lut_rgba(canvas,op['lut'],mask=mask,opacity=op.get('opacity',255))
                    continue
                elif op['kind']=='hanging_chain':
                    layer=render_chain(self,op,size,artwork,attachment,options,prepared)
                elif op['kind']=='static':
                    layer=self._static_layers[id(op)][0]
                    if region:layer=layer.crop(region)
                elif op['kind']=='group':
                    if op.get('blend')=='pass_through':
                        from blend_modes import blend_pass_through
                        if op.get('opacity',255)==0:
                            continue
                        after=compose(op['ops'],initial=canvas,region=region)
                        mask=self.assets[op['mask']] if op.get('mask') else None
                        if mask is not None and region:mask=mask.crop(region)
                        canvas=blend_pass_through(canvas,after,mask=mask,opacity=op.get('opacity',255))
                        continue
                    layer=(self.assets[op['unmatched_asset']].copy() if op.get('unmatched_asset') and not attachment['match_chain']
                           else compose(op['ops']))
                elif op['kind']=='clipstack':
                    base=compose([op['base_op']]) if op.get('base_op') else self.assets[op['base']].convert('RGBA')
                    bounds=base.getchannel('A').getbbox()
                    # Pixel-local clipped effects cannot affect the final image
                    # outside their base coverage. Unknown/nonlocal effects and
                    # legacy rounding paths keep the full-canvas implementation.
                    local=(self.data['version']>=4 and bounds is not None and bounds!=(0,0,*size)
                           and all(child['kind'] in ('static','adjustment') and not child.get('shadow') for child in op['ops']))
                    if local:
                        plane=base.crop(bounds);plane.putalpha(255)
                        patch=compose(op['ops'],initial=plane,region=bounds)
                        patch.putalpha(base.getchannel('A').crop(bounds))
                        layer=Image.new('RGBA',size);layer.paste(patch,bounds)
                    else:
                        plane=base.copy();plane.putalpha(255)
                        if self.data['version']<=3 and not op.get('base_op'):
                            # Preserve the original 8-bit rounding of existing caches.
                            layer=Image.alpha_composite(plane,compose(op['ops']))
                        else:
                            layer=compose(op['ops'],initial=plane)
                        layer.putalpha(base.getchannel('A'))
                elif op['kind']=='slot':
                    role=op.get('artwork_role')
                    slot_artwork=artwork[role] if isinstance(artwork,dict) else artwork
                    slot_prepared=prepared.setdefault(('role',role),{}) if isinstance(artwork,dict) else prepared
                    stage_size=tuple(op['native_size'])
                    layer=(render_stake(self,op,size,slot_artwork,attachment,options,slot_prepared)
                           if op.get('stake') and attachment['match_stake'] else None)
                    if layer is None and (placed or op.get('preview_native_size')):
                        original_size=tuple(op.get('preview_native_size',stage_size))
                        sample_key=('placement',original_size,stage_size,placement_key,mode,fit_policy,orientation,rotation)
                        if sample_key not in slot_prepared:
                            slot_prepared[sample_key]=placed_artwork_sample(slot_artwork,stage_size,mode,placement_key,
                                fit_policy,orientation,rotation,original_size)
                        image,matrix,layout,overflow=slot_prepared[sample_key]
                        if (self.allow_placement_overflow and placed and overflow and layout['mode']=='contain'
                                and not (op.get('mask') or op.get('warp'))):
                            layer=project_placed_artwork(image,size,matrix,op['coeff'])
                        else:
                            fitted_key=('fitted',sample_key)
                            if fitted_key not in slot_prepared:
                                white=layout['mode']=='contain' and not (self.data.get('workbench') or layout['preserve_alpha'])
                                slot_prepared[fitted_key]=image.transform(stage_size,Image.Transform.AFFINE,matrix,
                                    Image.Resampling.BICUBIC,fillcolor='white' if white else (0,0,0,0))
                            stage_size=fitted_key
                    if layer is None and stage_size not in slot_prepared:
                        working=slot_artwork
                        if mode=='cover_bleed':
                            if 'cover_artwork' not in slot_prepared:slot_prepared['cover_artwork']=prepare_cover_artwork(slot_artwork)
                            working=slot_prepared['cover_artwork']
                        angle=0
                        if orientation!='original' or rotation:
                            geometry=('orientation_size',id(working))
                            if geometry not in slot_prepared:slot_prepared[geometry]=artwork_content_size(working) if orientation=='auto' else working.size
                            angle=combined_rotation(rotation_for_size(slot_prepared[geometry],stage_size,orientation),rotation)
                            if angle in (0,90,180,270):
                                rotated=('orientation_image',id(working),angle)
                                if rotated not in slot_prepared:slot_prepared[rotated]=rotate_artwork(working,angle)
                                working=slot_prepared[rotated]
                        if angle not in (0,90,180,270):slot_prepared[stage_size]=fit_rotated_artwork(working,stage_size,mode,angle,preserve_alpha=bool(self.data.get('workbench')),policy=fit_policy)
                        elif mode=='cover_bleed':slot_prepared[stage_size]=cover_with_bleed(working,stage_size)
                        else:slot_prepared[stage_size]=fit_image(working,stage_size,mode,
                            preserve_alpha=bool(self.data.get('workbench')),policy=fit_policy)
                    if layer is None and op.get('warp'):
                        from quilt_warp import render_rgba
                        layer=render_rgba(slot_prepared[stage_size],self.warp_maps[op['warp']])
                        if layer.size!=size:raise ValueError('网格映射尺寸与场景不一致，请重新导入 PSD')
                    elif layer is None:
                        layer=self.project_slot(slot_prepared[stage_size],size,op)
                    if op.get('gaussian_filter'):
                        from smart_filters import gaussian_blur
                        layer = gaussian_blur(layer, op['gaussian_filter'])
                    if op.get('curves_lut'):
                        red, green, blue = op['curves_lut']
                        layer = layer.point(red + green + blue + list(range(256)))
                    if op.get('color_overlay_lut'):
                        red, green, blue = op['color_overlay_lut']
                        layer = layer.point(red + green + blue + list(range(256)))
                else:raise ValueError('未知模板步骤')
                if op['kind']=='static':
                    ink=self._static_layers[id(op)][1]
                    if ink is not None:canvas=Image.alpha_composite(canvas,ink)
                else:
                    if op.get('mask'):
                        layer.putalpha(ImageChops.multiply(layer.getchannel('A'),self.assets[op['mask']]))
                    if op.get('shadow'):
                        shadow=dict(op['shadow'],opacity=op['shadow']['opacity']*op.get('opacity',255)/255)
                        canvas=add_shadow(canvas,layer,shadow)
                    layer=apply_opacity(layer,op.get('opacity',255))
                if op.get('blend_if'):
                    from blend_if import apply_blend_if
                    layer=apply_blend_if(canvas,layer,op['blend_if'])
                blend=op.get('blend','normal')
                if options.get('normal_print_blend'):
                    # Clipped print layers carry their backdrop blend on the stack.
                    if op['kind']=='slot' or (op['kind']=='clipstack' and op.get('base_op',{}).get('kind')=='slot'):
                        blend='normal'
                canvas=composite_rgba(canvas,layer,blend)
            return canvas
        return compose(scene['ops'])

    def render(self,path,settings,scene_indices=None,*,preloaded_image=None):
        from artwork_selection import for_source, for_scene
        settings=for_source(settings,path)
        settings=dict(settings, normal_print_blend=True)
        from artwork_sources import fast_is_dir,group_members,validate_roles
        members=None if preloaded_image is not None else (group_members(path) if fast_is_dir(path,extensions=EXTENSIONS) else None)
        if members:validate_roles(self.data)
        images={};prepared={'_rust_acrylic_sessions': {}}
        brightness = settings.get('brightness', 0)
        keep_geometry = any(row.get('acrylic') or row.get('match_hanging')
                            for row in (settings,*settings.get('_source_scenes',{}).values()))
        rust_session = None
        borrowed_id = id(preloaded_image) if preloaded_image is not None else None

        def load_single_pillow():
            if 'single' in images:
                return images['single']
            if preloaded_image is not None:
                artwork = normalize_edge_alpha(preloaded_image, preserve_alpha=settings['fit'] in ('auto', 'cover_bleed'))
            else:
                artwork = load_image(path, preserve_alpha=settings['fit'] in ('auto', 'cover_bleed'))
            try:
                _ensure_visible_artwork(artwork)
            except BaseException:
                if id(artwork) != borrowed_id:
                    artwork.close()
                raise
            if settings.get('trim') and settings['fit'] != 'auto':
                bounds = artwork.getchannel('A').getbbox()
                if bounds:
                    cropped = artwork.crop(bounds)
                    if keep_geometry:
                        from accessory import record_trim
                        record_trim(cropped, artwork, bounds)
                    if id(artwork) != borrowed_id:
                        artwork.close()
                    artwork = cropped
            if brightness:
                adjusted = adjust_artwork_brightness(artwork, brightness)
                adjusted.info.update(artwork.info)
                if id(artwork) != borrowed_id:
                    artwork.close()
                artwork = adjusted
            images['single'] = artwork
            return artwork

        try:
            target_scenes = [
                sc for idx, sc in enumerate(self.data['scenes'])
                if scene_indices is None or idx in scene_indices
            ]
            default_hooks = (
                'render_scene' not in self.__dict__
                and type(self).render_scene is _DEFAULT_RENDER_SCENE
                and load_image is _DEFAULT_LOAD_IMAGE
                and adjust_artwork_brightness is _DEFAULT_ADJUST_BRIGHTNESS
                and fit_image is _DEFAULT_FIT_IMAGE
                and prepare_cover_artwork is _DEFAULT_PREPARE_COVER_ARTWORK
            )
            rust_eligible_scenes = [
                self._can_use_rust(sc, None, for_scene(settings, sc))
                for sc in target_scenes
            ] if (not members and settings.get('engine_mode', 'auto') != 'python') else []
            all_rust = bool(target_scenes) and bool(rust_eligible_scenes) and all(rust_eligible_scenes)
            any_rust = any(rust_eligible_scenes)
            needs_plain_rust_session = any(
                eligible and not sc.get('fixed') and not for_scene(settings, sc).get('acrylic')
                for sc, eligible in zip(target_scenes, rust_eligible_scenes)
            )

            # Direct Rust file decode skips Pillow; auto/cover_bleed already reject 100% transparent PNGs
            # inside render, while opaque formats (JPG/RGB-PNG) can never be blank transparent. For
            # alpha-capable files on contain/cover/stretch, decode once via Pillow so in-memory alpha check
            # catches blank transparent PNGs before handing the decoded RGBA pixels to Rust.
            rust_direct_safe = (
                settings['fit'] in ('auto', 'cover_bleed')
                or not needs_plain_rust_session
                or not _file_may_have_transparency(path)
            )
            if (preloaded_image is None and all_rust and not keep_geometry and default_hooks
                    and rust_direct_safe and self._get_rust_handle() is not None):
                import rust_engine
                try:
                    rust_session = rust_engine.RustArtworkSession.from_file(
                        path,
                        preserve_alpha=settings['fit'] in ('auto', 'cover_bleed'),
                        trim=bool(settings.get('trim') and settings['fit'] != 'auto'),
                        brightness=int(brightness),
                    )
                except rust_engine.RustEngineError:
                    rust_session = None

            if rust_session is not None:
                prepared['_rust_session'] = rust_session
                prepared['_lazy_pillow_loader'] = load_single_pillow
                yield from self._render_images(None, settings, prepared, scene_indices)
            else:
                for role,item in (members or {'single':path}).items():
                    if role == 'single' and not members:
                        load_single_pillow()
                        continue
                    artwork=load_image(item,preserve_alpha=settings['fit'] in ('auto','cover_bleed'))
                    try:
                        _ensure_visible_artwork(artwork)
                    except BaseException:
                        artwork.close()
                        raise
                    if settings.get('trim') and settings['fit']!='auto':
                        bounds=artwork.getchannel('A').getbbox()
                        if bounds:
                            cropped=artwork.crop(bounds)
                            if keep_geometry:
                                from accessory import record_trim
                                record_trim(cropped,artwork,bounds)
                            artwork.close();artwork=cropped
                    if brightness:
                        adjusted = adjust_artwork_brightness(artwork, brightness)
                        adjusted.info.update(artwork.info)
                        artwork.close()
                        artwork = adjusted
                    images[role]=artwork
                if any_rust and needs_plain_rust_session and not members and self._get_rust_handle() is not None:
                    import rust_engine
                    try:
                        rust_session = rust_engine.RustArtworkSession.from_image(images['single'])
                        prepared['_rust_session'] = rust_session
                    except Exception:
                        rust_session = None
                yield from self._render_images(images if members else images['single'],settings,prepared,scene_indices)
        finally:
            if rust_session is not None:
                rust_session.close()
            for extra_session in prepared.get('_rust_acrylic_sessions', {}).values():
                if extra_session is not None:
                    extra_session.close()
            owned_image_ids = {id(img) for img in images.values()}
            if borrowed_id is not None:
                owned_image_ids.add(borrowed_id)
            for key, value in list(prepared.items()):
                if isinstance(key, tuple) and key and key[0] == 'acrylic' and isinstance(value, tuple):
                    for candidate in value:
                        if candidate is not None and id(candidate) not in owned_image_ids and hasattr(candidate, 'close'):
                            try:
                                candidate.close()
                            except Exception:
                                pass
            for image in images.values():
                if id(image) != borrowed_id:
                    image.close()

    def _render_images(self,artwork,settings,prepared,scene_indices=None):
        from artwork_selection import for_scene
        fixed_settings=(settings['fit'],settings['width'],settings['height'],settings['format'],settings.get('engine_mode','auto'))
        fixed_lock=getattr(self,'_fixed_lock',None)
        if fixed_lock is None:
            fixed_lock=threading.Lock()
            self._fixed_lock=fixed_lock
        with fixed_lock:
            if fixed_settings!=self._fixed_settings:
                self._fixed_images.clear()
                self._fixed_settings=fixed_settings
        rust_session = prepared.get('_rust_session') if isinstance(prepared, dict) else None
        lazy_loader = prepared.get('_lazy_pillow_loader') if isinstance(prepared, dict) else None
        for scene_index,scene in enumerate(self.data['scenes']):
            if scene_indices is not None and scene_index not in scene_indices:continue
            fixed=bool(self.data.get('workbench') and scene.get('fixed'))
            if fixed:
                cached=None
                with fixed_lock:
                    if self._fixed_settings==fixed_settings and scene_index in self._fixed_images:
                        cached=self._fixed_images[scene_index].copy()
                if cached is not None:
                    yield scene['name'],cached
                    continue
            scene_settings=for_scene(settings,scene)
            target=(settings['width'],settings['height'])
            im=None
            if ('render_scene' not in self.__dict__
                    and type(self).render_scene is _DEFAULT_RENDER_SCENE
                    and self._can_use_rust(scene, artwork, scene_settings)):
                if scene.get('fixed'):
                    rust_art = None
                    scene_rust_session = None
                else:
                    rust_art = artwork
                    scene_rust_session = rust_session
                    if scene_settings.get('acrylic'):
                        if artwork is None and lazy_loader is not None:
                            artwork = lazy_loader()
                        rust_options = dict(
                            scene_settings,
                            fit=settings['fit'],
                            fit_policy=settings.get('fit_policy', 1),
                            orientation=settings.get('orientation', 'original'),
                            rotation=settings.get('rotation', 0),
                        )
                        rust_art, scene_rust_session = self._prepare_rust_acrylic(scene, artwork, rust_options, prepared)
                try:
                    im=self._render_scene_rust(
                        scene_index, scene, rust_art, settings['fit'],
                        fit_policy=settings.get('fit_policy',1),
                        orientation=settings.get('orientation','original'),
                        rotation=settings.get('rotation',0),
                        placement=scene_settings,
                        target=target,
                        output_format=settings['format'],
                        artwork_session=scene_rust_session,
                    )
                except Exception:
                    im=None
            if im is None:
                if artwork is None and lazy_loader is not None:
                    artwork = lazy_loader()
                im=self.render_scene(scene,artwork,settings['fit'],prepared,fit_policy=settings.get('fit_policy',1),
                                     orientation=settings.get('orientation','original'),rotation=settings.get('rotation',0),
                                     placement=scene_settings)
                if target!=(0,0):
                    from image_export import resize_canvas
                    output=resize_canvas(im,target,format=settings['format'])
                    im.close()
                    im=output
                if settings['format']=='jpg':
                    alpha=im.getchannel('A')
                    if alpha.getextrema()==(255,255):im=im.convert('RGB')
                    else:
                        white=Image.new('RGB',im.size,'white');white.paste(im,mask=alpha);im=white
            if fixed:
                copied=im.copy()
                with fixed_lock:
                    if self._fixed_settings==fixed_settings:
                        self._fixed_images[scene_index]=copied
                    else:
                        copied.close()
            yield scene['name'],im


_DEFAULT_RENDER_SCENE = Renderer.render_scene
_DEFAULT_LOAD_IMAGE = load_image
_DEFAULT_ADJUST_BRIGHTNESS = adjust_artwork_brightness


def settings_checked(settings):
    from artwork_selection import checked
    s=checked(settings)
    # Include the print policy in persisted plans and preview cache keys.
    s['normal_print_blend']=True
    placement_values(s)
    for key in ('width','height','ppi','quality'):s[key]=int(s[key])
    if (s['width'],s['height'])!=(0,0) and (min(s['width'],s['height'])<16 or max(s['width'],s['height'])>8192 or s['width']*s['height']>32_000_000):
        raise ValueError('输出尺寸：两项都填 0 表示沿用 PSD，或填写 16～8192 的像素尺寸（不超过 3200 万像素）')
    if not 1<=s['ppi']<=2400 or not 1<=s['quality']<=100:raise ValueError('PPI 范围 1～2400；JPG 质量范围 1～100')
    if s['fit'] not in MODES or s['format'] not in ('jpg','png'):raise ValueError('输出设置无效')
    if 'orientation' in s and s['orientation'] not in ORIENTATIONS:raise ValueError('印花方向设置无效')
    if 'rotation' in s:combined_rotation(0,s['rotation'])
    if 'brightness' in s:
        value = s['brightness']
        if type(value) is not int or not -30 <= value <= 30:
            raise ValueError('印花亮度范围为 -30～30 的整数')
    if 'fit_policy' in s and (isinstance(s['fit_policy'],bool) or s['fit_policy'] not in (1,2)):raise ValueError('图片适配版本无效')
    if 'input_layout' in s and s['input_layout'] not in ('folders','flat'):raise ValueError('印花分组方式无效')
    if 'input_exclude' in s and (not isinstance(s['input_exclude'],list) or len(s['input_exclude'])>100 or any(not isinstance(x,str) or len(x)>100 for x in s['input_exclude'])):raise ValueError('排除关键词无效')
    if 'input_recursive' in s and type(s['input_recursive']) is not bool:
        raise ValueError('包含子文件夹设置无效')
    if 'exclude_junk_dirs' in s and type(s['exclude_junk_dirs']) is not bool:
        raise ValueError('自动排除杂项目录设置无效')
    if 'junk_dir_keywords' in s and (not isinstance(s['junk_dir_keywords'], list) or len(s['junk_dir_keywords']) > 100 or any(not isinstance(x, str) or len(x) > 100 for x in s['junk_dir_keywords'])):
        raise ValueError('杂项目录排除关键词无效')
    if 'prefer_png_over_jpg' in s and type(s['prefer_png_over_jpg']) is not bool:
        raise ValueError('同名 PNG 优先设置无效')
    if 'name_overrides' in s:
        for override_key, override_val in s['name_overrides'].items():
            if not override_val or '/' in override_val or '\\' in override_val or override_val in ('.', '..') or safe_name(override_val) != override_val:
                raise ValueError(f'临时输出名称无效：{override_val!r}')
    if 'naming' in s:
        from export_naming import checked_naming
        s['naming']=checked_naming(s['naming'],safe_name)
    if s.get('output_layout', 'folders') not in ('folders', 'flat'):
        raise ValueError('输出目录结构无效')
    if s.get('output_layout') == 'flat' and 'flat_naming' in s:
        from export_naming import checked_flat_naming
        s['flat_naming'] = checked_flat_naming(s['flat_naming'], safe_name)
    if 'engine_mode' in s and (not isinstance(s['engine_mode'], str) or s['engine_mode'] not in ENGINE_MODES):
        raise ValueError('渲染引擎模式无效')
    if 'performance_mode' in s and (not isinstance(s['performance_mode'], str) or s['performance_mode'] not in PERFORMANCE_MODES):
        raise ValueError('性能模式无效')
    return s


class Control:
    def __init__(self):
        import threading
        self.stop=threading.Event()
        self.paused=threading.Event()
    def checkpoint(self):
        while self.paused.is_set() and not self.stop.is_set():time.sleep(0.1)
        return not self.stop.is_set()


def batch(manifest,input_folder,output_folder,settings,limit=0,resume=None,control=None,progress=lambda *args:None,workers=None,flat_output=None,input_files=None,on_product=None,explicit_output=None,failed_only=False,sku_mode=None):
    from parallel_batch import run_batch
    return run_batch(sys.modules[__name__],manifest,input_folder,output_folder,settings,
                     limit=limit,resume=resume,control=control,progress=progress,workers=workers,flat_output=flat_output,input_files=input_files,on_product=on_product,explicit_output=explicit_output,
                     **({'failed_only':True} if failed_only else {}),
                     **({'sku_mode':sku_mode} if sku_mode else {}))

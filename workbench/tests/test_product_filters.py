"""Replacement artwork, filter masks and Photoshop 26.0.0 render references."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageDraw
from psd_tools.compression import compress
from psd_tools.constants import BlendMode, Compression, Tag

import engine
from smart_filters import CURVES, GAUSSIAN_BLUR, PERSPECTIVE_WARP
from test_effects import Blocks, Layer


REFERENCES = Path(__file__).parent / 'fixtures' / 'product_filters'
QUAD = [16, 16, 80, 16, 80, 80, 16, 80]


def artwork(letter):
    color = (255, 60, 5, 255) if letter == 'a' else (15, 105, 255, 255)
    image = Image.new('RGBA', (64, 64))
    draw = ImageDraw.Draw(image)
    draw.rectangle((5, 10, 33, 52), fill=color)
    draw.rectangle((32, 26, 58, 42), fill=(20, 250, 85, 200))
    draw.point((0, 0), fill=color)
    draw.point((63, 63), fill=color)
    return image


def slot_layer(*effects):
    layer = Layer('PRODUCT', kind='smartobject')
    data = {b'Sz  ': {b'Wdth': 64, b'Hght': 64}, b'Trnf': QUAD, b'placed': 'this-instance'}
    if effects:
        data[b'filterFX'] = {b'enab': True, b'filterFXList': list(effects)}
    layer.tagged_blocks[Tag.SMART_OBJECT_LAYER_DATA1].data = data
    layer._psd = SimpleNamespace(image_resources=Blocks())
    return layer, data


def gaussian(radius=4, opacity=100):
    return {b'filterID': GAUSSIAN_BLUR, b'Fltr': {b'Rds ': radius}, b'blendOptions': {b'Opct': opacity}}


def curves_filter(adjustments, opacity=100, mode=b'Nrml', preset=b'presetKindCustom'):
    adjs = []
    for channel, points in adjustments:
        entry = {b'Chnl': [SimpleNamespace(enum=channel)]}
        if isinstance(points, bytes):
            entry[b'Mp  '] = points
        elif points is not None:
            entry[b'Crv '] = [{b'Hrzn': x, b'Vrtc': y} for x, y in points]
        adjs.append(entry)
    fltr = {b'presetKind': SimpleNamespace(enum=preset)}
    if adjustments is not None:
        fltr[b'Adjs'] = adjs
    return {b'filterID': CURVES, b'Fltr': fltr, b'blendOptions': {b'Opct': opacity, b'Md  ': SimpleNamespace(enum=mode)}}


def normal_overlay(layer):
    layer.has_effects = lambda: True
    layer.effects = [SimpleNamespace(enabled=True, name='ColorOverlay', blend_mode=BlendMode.NORMAL,
                                     color={b'Rd  ': 200, b'Grn ': 55, b'Bl  ': 125}, opacity=60)]


def custom_warp(translation=0):
    xs = [col * 64 / 3 + translation for row in range(4) for col in range(4)]
    ys = [row * 64 / 3 + translation for row in range(4) for col in range(4)]
    xs[5] += 21
    xs[9] += 16
    ys[5] -= 10
    ys[6] -= 9
    return {b'warpStyle': b'warpCustom', b'uOrder': 4, b'vOrder': 4,
            b'bounds': {b'Left': translation, b'Top ': translation,
                        b'Rght': translation + 64, b'Btom': translation + 64},
            b'customEnvelopeWarp': {b'meshPoints': {b'Hrzn': xs, b'Vrtc': ys}}}


def perspective():
    def points(values):
        return [{b'Hrzn': x, b'Vrtc': y} for x, y in values]
    return {b'filterID': PERSPECTIVE_WARP, b'Fltr': {
        b'vertices': points([(16, 16), (80, 16), (80, 48), (16, 48), (80, 80), (16, 80)]),
        b'warpedVertices': points([(20, 8), (76, 8), (86, 48), (10, 48), (86, 88), (10, 88)]),
        b'quads': [{b'indices': [0, 1, 2, 3]}, {b'indices': [3, 2, 4, 5]}]}}


def difference(image, reference):
    a = np.asarray(image.convert('RGBa')).astype(int)
    b = np.asarray(reference.convert('RGBa')).astype(int)
    return np.abs(a - b)


class ProductFilterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.compiler = engine.Compiler(self.folder, 'PRODUCT')

    def compile(self, layer, validate_only=False):
        return self.compiler.slot(layer, (96, 96), '场景/PRODUCT', validate_only=validate_only)

    def renderer(self, ops):
        manifest = self.folder / 'template.json'
        engine.write_json(manifest, {'version': engine.VERSION, 'workbench': True, 'scenes': [
            {'name': 'probe', 'width': 96, 'height': 96, 'slots': 1, 'ops': ops}]})
        return engine.Renderer(manifest)

    def test_gaussian_and_overlay_follow_replacement_against_photoshop(self):
        # Photoshop 26 placed each PNG at (16,16), applied a 4 px Gaussian,
        # then enabled a 60% normal RGB(200,55,125) overlay and exported PNGs.
        for style in ('gaussian', 'overlay'):
            layer, _ = slot_layer(gaussian())
            if style == 'overlay':
                normal_overlay(layer)
            renderer = self.renderer([self.compile(layer)])
            for letter in ('a', 'b'):
                with self.subTest(style=style, letter=letter):
                    source = self.folder / f'{letter}.png'
                    artwork(letter).save(source)
                    settings = dict(fit='stretch', width=0, height=0, format='png')
                    full = list(renderer.render(source, settings))[0][1]
                    with Image.open(REFERENCES / f'{style}-{letter}.png') as reference:
                        delta = difference(full, reference)
                    self.assertLess(delta.mean(), .35)
                    self.assertLessEqual(np.quantile(delta, .99), 2)
                    draft = renderer.scaled_preview(48)
                    self.assertEqual(draft.data['scenes'][0]['ops'][0]['gaussian_filter']['radius'], 2)
                    self.assertEqual(renderer.data['scenes'][0]['ops'][0]['gaussian_filter']['radius'], 4)
                    small = list(draft.render(source, settings))[0][1]
                    self.assertLess(difference(small, full.resize(small.size, Image.Resampling.LANCZOS)).mean(), 2.0)

    def test_document_filter_mask_matches_placed_uuid_and_checks_32_bit_rle_rows(self):
        layer, data = slot_layer(gaussian())
        def record(uuid, pixels):
            # FEid stores four-byte RLE row lengths even in a normal PSD.
            encoded = compress(pixels, Compression.RLE, 2, 2, 8, version=2)
            mask = SimpleNamespace(is_written=True, rectangle=(0, 0, 2, 2), compression=1, data=encoded)
            return SimpleNamespace(uuid=uuid, extra=mask, depth=8)
        cache = [record('another-instance', bytes([255, 0, 0, 255])),
                 record('this-instance', bytes([255] * 4))]
        layer._psd._record = SimpleNamespace(layer_and_mask_information=SimpleNamespace(
            tagged_blocks=Blocks({Tag.FILTER_EFFECTS2: cache})))
        self.assertIn('gaussian_filter', self.compile(layer, validate_only=True))
        cache[1] = record('this-instance', bytes([255, 254, 255, 255]))
        with self.assertRaisesRegex(ValueError, 'PRODUCT.*滤镜蒙版'):
            self.compile(layer, validate_only=True)
        data[b'filterFX'][b'filterMaskEnable'] = False
        self.assertIn('gaussian_filter', self.compile(layer))

    def test_disabled_unknown_and_unsupported_active_filters(self):
        disabled = {b'filterID': 999, b'enab': False}
        layer, data = slot_layer(disabled, gaussian(opacity=30))
        self.assertEqual(self.compile(layer)['gaussian_filter'], {'radius': 4, 'opacity': .3})
        data[b'filterFX'][b'enab'] = False
        self.assertNotIn('gaussian_filter', self.compile(layer))
        for entries, error in (([{b'filterID': 999}], '999'), ([gaussian(), perspective()], '叠加'),
                               ([gaussian(float('nan'))], '半径'), ([gaussian(opacity=150)], '不透明度'),
                               ([perspective() | {b'blendOptions': {b'Opct': 80}}], '100%')):
            with self.subTest(error=error):
                layer, _ = slot_layer(*entries)
                with self.assertRaisesRegex(ValueError, 'PRODUCT.*' + error):
                    self.compile(layer, validate_only=True)
        layer, _ = slot_layer(gaussian())
        normal_overlay(layer)
        layer.effects[0].blend_mode = BlendMode.MULTIPLY
        with self.assertRaisesRegex(ValueError, 'PRODUCT.*普通混合模式'):
            self.compile(layer, validate_only=True)

    def test_legacy_rebuild_keeps_manifest_of_previously_ignored_product_filter(self):
        plain, _ = slot_layer()
        layer, data = slot_layer(gaussian())
        self.compiler.legacy = True
        self.assertEqual(self.compile(layer), self.compile(plain))
        self.assertEqual(self.compiler.warnings, [])
        data[b'warp'] = custom_warp()
        with self.assertRaisesRegex(ValueError, 'PRODUCT.*网格弯曲'):
            self.compile(layer)
        del data[b'warp']
        normal_overlay(layer)
        with self.assertRaisesRegex(ValueError, 'PRODUCT.*图层样式'):
            self.compile(layer)
        self.compiler.color_overlays(Image.new('RGBA', (1, 1)), layer, '固定层')
        self.assertEqual(self.compiler.warnings, ['固定层普通颜色叠加已在导入时合成；请先预览核对效果。'])

    def test_4x4_replacement_matches_photoshop_and_ignores_old_coordinate_origin(self):
        # Photoshop re-rendered a real 4x4 custom mesh after Replace Contents.
        layer, data = slot_layer()
        before = None
        for origin in (0, 3000):
            data[b'warp'] = custom_warp(origin)
            check = self.compile(layer, validate_only=True)
            self.assertFalse((self.folder / check['warp']).exists())
            renderer = self.renderer([self.compile(layer)])
            result = renderer.render_scene(renderer.data['scenes'][0], artwork('b'), 'stretch', {})
            with Image.open(REFERENCES / 'mesh-b.png') as reference:
                delta = difference(result, reference)
                self.assertEqual(result.getbbox(), reference.getbbox())
            self.assertLess(delta.mean(), .7)
            self.assertLessEqual(np.quantile(delta, .99), 24)
            if before is not None:
                self.assertEqual(result.tobytes(), before)
            before = result.tobytes()
        data[b'warp'][b'customEnvelopeWarp'][b'meshPoints'][b'Hrzn'].pop()
        with self.assertRaisesRegex(ValueError, 'PRODUCT.*4×4'):
            self.compile(layer, validate_only=True)

    def test_perspective_two_panel_mapping_preserves_seam_source_and_transparency(self):
        layer, data = slot_layer(perspective())
        op = self.compile(layer)
        renderer = self.renderer([op])
        source = Image.new('RGBA', (64, 64), 'red')
        source.paste('blue', (0, 32, 64, 64))
        source.paste((0, 0, 0, 0), (22, 40, 42, 60))
        result = renderer.render_scene(renderer.data['scenes'][0], source, 'stretch', {})
        for x in range(14, 82):
            above, below = result.getpixel((x, 47)), result.getpixel((x, 48))
            self.assertEqual((above[3], below[3]), (255, 255))
            self.assertGreater(above[0], above[2])
            self.assertGreater(below[2], below[0])
        self.assertEqual(result.getpixel((48, 68))[3], 0)
        self.assertEqual(result.getpixel((0, 0))[3], 0)
        self.assertEqual(result.getpixel((20, 70)), (0, 0, 255, 255))
        draft = renderer.scaled_preview(48)
        small = draft.render_scene(draft.data['scenes'][0], source, 'stretch', {})
        self.assertEqual(small.getpixel((10, 35)), (0, 0, 255, 255))
        self.assertEqual(small.getpixel((24, 34))[3], 0)
        data[b'warp'] = custom_warp()
        with self.assertRaisesRegex(ValueError, 'PRODUCT.*组合'):
            self.compile(layer, validate_only=True)
        del data[b'warp']
        data[b'filterFX'][b'filterFXList'][0][b'Fltr'][b'quads'][0][b'indices'] = [0, 1, 1, 3]
        with self.assertRaisesRegex(ValueError, 'PRODUCT.*索引'):
            self.compile(layer, validate_only=True)

    def test_layer_and_clipping_masks_are_applied_after_projection_and_filtering(self):
        layer, _ = slot_layer(gaussian())
        normal_overlay(layer)
        op = self.compile(layer)
        mask = Image.new('L', (96, 96), 0)
        mask.paste(255, (25, 0, 96, 96))
        op['mask'] = self.compiler.asset(mask)
        base = Image.new('RGBA', (96, 96))
        base.paste('white', (0, 0, 50, 96))
        stack = {'kind': 'clipstack', 'base': self.compiler.asset(base), 'ops': [op]}
        renderer = self.renderer([stack])
        result = renderer.render_scene(renderer.data['scenes'][0], artwork('a'), 'stretch', {})
        self.assertEqual(result.getpixel((24, 48)), (255, 255, 255, 255))
        self.assertLess(result.getpixel((26, 48))[1], 130)
        self.assertEqual(result.getpixel((55, 48))[3], 0)

    def test_curves_smart_filter_applies_composite_channels_opacity_stacked_and_preview(self):
        # Composite darken curve (0,0) -> (127,102) -> (255,255) matching real PSD
        layer, _ = slot_layer(curves_filter([(b'Cmps', [(0, 0), (127, 102), (255, 255)])]))
        op = self.compile(layer)
        self.assertIn('curves_lut', op)
        self.assertEqual(op['curves_lut'][0][127], 102)
        self.assertEqual(op['curves_lut'][1][127], 102)
        self.assertEqual(op['curves_lut'][2][127], 102)
        self.assertTrue(any('曲线智能滤镜' in w for w in self.compiler.warnings))

        renderer = self.renderer([op])
        solid = Image.new('RGBA', (64, 64), (127, 127, 127, 180))
        out = renderer.render_scene(renderer.data['scenes'][0], solid, 'stretch', {})
        self.assertEqual(out.getpixel((40, 40)), (102, 102, 102, 180))
        draft = renderer.scaled_preview(48)
        small = draft.render_scene(draft.data['scenes'][0], solid, 'stretch', {})
        self.assertEqual(small.getpixel((20, 20)), (102, 102, 102, 180))

        # Per-channel + master + 50% filter opacity
        layer2, _ = slot_layer(curves_filter([
            (b'Rd  ', [(0, 0), (128, 200), (255, 255)]),
            (b'Cmps', [(0, 0), (200, 100), (255, 255)]),
        ], opacity=50))
        op2 = self.compile(layer2)
        # Red: 128 -> channel 200 -> master 100 -> 50% blend with 128 = 114
        self.assertEqual(op2['curves_lut'][0][128], 114)
        # Green: 200 -> master 100 -> 50% blend with 200 = 150
        self.assertEqual(op2['curves_lut'][1][200], 150)

        # Stacked two Curves smart filters compose in order
        layer3, _ = slot_layer(
            curves_filter([(b'Cmps', [(0, 0), (128, 64), (255, 255)])]),
            curves_filter([(b'Cmps', [(0, 0), (64, 32), (255, 255)])]),
        )
        op3 = self.compile(layer3)
        self.assertEqual(op3['curves_lut'][0][128], 32)

    def test_curves_smart_filter_map_default_and_invalid_inputs(self):
        # 256-byte map and presetKindDefault identity
        inv_map = bytes(255 - i for i in range(256))
        layer, _ = slot_layer(curves_filter([(b'Bl  ', inv_map)]))
        op = self.compile(layer)
        self.assertEqual(op['curves_lut'][2][20], 235)
        self.assertEqual(op['curves_lut'][0][20], 20)

        default_layer, _ = slot_layer({
            b'filterID': CURVES,
            b'Fltr': {b'presetKind': SimpleNamespace(enum=b'presetKindDefault')},
            b'blendOptions': {b'Opct': 100},
        })
        default_op = self.compile(default_layer)
        self.assertEqual(default_op['curves_lut'][0], list(range(256)))

        bad_cases = (
            ([curves_filter([(b'Cyn ', [(0, 0), (255, 255)])])], 'RGB'),
            ([curves_filter([(b'Cmps', [(0, 0), (255, 255)]), (b'Cmps', [(0, 0), (255, 255)])])], '重复'),
            ([curves_filter([(b'Cmps', [(0, 0), (128, 128), (128, 200), (255, 255)])])], '递增'),
            ([curves_filter([(b'Cmps', [(0, 0), (True, 10), (255, 255)])])], '无效'),
            ([curves_filter([(b'Cmps', [(0, 0), (300, 255)])])], '范围'),
            ([curves_filter([(b'Cmps', [(0, 0), (255, 255)])], mode=b'Mltp')], '普通混合模式'),
            ([curves_filter([(b'Cmps', [(0, 0), (255, 255)])]), gaussian()], '叠加'),
        )
        for entries, expected in bad_cases:
            with self.subTest(expected=expected):
                bad_layer, _ = slot_layer(*entries)
                with self.assertRaisesRegex(ValueError, expected):
                    self.compile(bad_layer, validate_only=True)


if __name__ == '__main__':
    unittest.main()

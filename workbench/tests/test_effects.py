"""Compositor equations, dynamic clipping and unchanged legacy cache pixels."""
import importlib.util
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
PORTABLE = ROOT / '通用PSD高速套图_正片叠底_2套并行便携版'
sys.path.insert(0, str(PORTABLE / 'vendor'))
sys.path.insert(0, str(ROOT / 'workbench' / 'core'))
from PIL import Image
import engine
from blend_modes import composite_rgba
from psd_tools.constants import BlendMode, Tag


def reference_pixel(backdrop, source, mode):
    ab, a = backdrop[3] / 255, source[3] / 255
    alpha = a + ab * (1 - a)
    result = []
    for cb, cs in zip(backdrop[:3], source[:3]):
        b, s = cb / 255, cs / 255
        if mode == 'screen':
            blend = b + s - b * s
        else:
            d = ((16 * b - 12) * b + 4) * b if b <= .25 else math.sqrt(b)
            blend = b - (1 - 2 * s) * b * (1 - b) if s <= .5 else b + (2 * s - 1) * (d - b)
        premult = (1 - a) * ab * b + (1 - ab) * a * s + a * ab * blend
        result.append(round(255 * premult / alpha) if alpha else 0)
    return tuple(result + [round(alpha * 255)])


class Blocks(dict):
    def get_data(self, key, default=None):
        return self.get(key, default)


class Layer:
    def __init__(self, name, kind='pixel', mode=BlendMode.NORMAL, clipping=False, opacity=255):
        self.name, self.kind, self.blend_mode = name, kind, mode
        self.clipping, self.opacity, self.fill_opacity = clipping, opacity, 255
        self.visible = True
        self.left = self.top = 0
        self.width = self.height = 4
        self.tagged_blocks = Blocks()
        self._record = SimpleNamespace(blending_ranges=None)
        if kind == 'smartobject':
            self.tagged_blocks[Tag.SMART_OBJECT_LAYER_DATA1] = SimpleNamespace(data={
                b'Sz  ': {b'Wdth': 4, b'Hght': 4}, b'Trnf': [0, 0, 4, 0, 4, 4, 0, 4]})

    def is_group(self): return False
    def has_effects(self): return False
    def has_mask(self): return False
    def has_vector_mask(self): return False
    def topil(self): return Image.new('RGBA', (4, 4), (200, 150, 100, 128))


class EffectsTests(unittest.TestCase):
    def setUp(self):
        (ROOT / '.analysis-temp').mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix='effects-', dir=ROOT / '.analysis-temp')
        self.folder = Path(self.tmp.name)

    def tearDown(self): self.tmp.cleanup()

    def renderer(self, ops, version=4, workbench=False, size=(4, 4)):
        data = {'version': version, 'scenes': [{'name': 'test', 'width': size[0], 'height': size[1], 'ops': ops}]}
        if workbench: data['workbench'] = True
        manifest = self.folder / 'template.json'
        manifest.write_text(json.dumps(data), encoding='utf8')
        return engine.Renderer(manifest)

    def test_screen_and_soft_light_match_independent_alpha_equations(self):
        pairs = [((18, 64, 230, 255), (240, 130, 20, 255)),
                 ((32, 90, 200, 86), (170, 40, 220, 143)),
                 ((200, 10, 150, 0), (10, 210, 100, 155)),
                 ((17, 200, 99, 123), (210, 80, 33, 0))]
        for mode in ('screen', 'soft_light'):
            for b, s in pairs:
                with self.subTest(mode=mode, b=b, s=s):
                    back, src = Image.new('RGBA', (2, 3), b), Image.new('RGBA', (2, 3), s)
                    out = composite_rgba(back, src, mode, chunk_rows=1)
                    self.assertEqual(out.getpixel((0, 2)), reference_pixel(b, s, mode))
                    self.assertEqual(back.getpixel((0, 0)), b)
                    self.assertEqual(src.getpixel((0, 0)), s)

    def test_compiler_preserves_effect_modes_as_separate_operations(self):
        compiler = engine.Compiler(self.folder, 'PRODUCT')
        ops = compiler.compile_layers([Layer('background'), Layer('shine', mode=BlendMode.SCREEN),
                                       Layer('shade', mode=BlendMode.SOFT_LIGHT)], (4, 4), 'test')
        self.assertEqual([op.get('blend', 'normal') for op in ops], ['normal', 'screen', 'soft_light'])

    def test_thumbnail_skips_only_empty_print_target_and_its_clipping_layers(self):
        background = Layer('background')
        target = Layer('PRINT_1', kind='smartobject')
        target.width = target.height = 0
        target.has_pixels = lambda: False
        target.topil = lambda: None
        clip = Layer('shine', clipping=True)
        size = (4, 4)
        compiler = engine.Compiler(self.folder, '__WORKBENCH_PRINT__')
        compiler.thumbnail_target_ids = {id(target)}
        ops = compiler.compile_layers([background, target, clip], size, 'thumbnail')
        renderer = self.renderer(ops)
        image = renderer.render_scene(renderer.data['scenes'][0], None, 'stretch', {})
        self.assertEqual(image.tobytes(), background.topil().tobytes())
        self.assertTrue(target.visible)

        target.width = 4
        with self.assertRaisesRegex(ValueError, 'PRINT_1.*没有可读取的图层像素'):
            compiler.compile_layers([background, target], size, 'thumbnail')
        target.width = 0
        compiler.thumbnail_target_ids.clear()
        with self.assertRaisesRegex(ValueError, 'PRINT_1.*没有可读取的图层像素'):
            compiler.compile_layers([background, target], size, 'export')
        compiler.target_layer_ids = {id(target)}
        self.assertEqual(engine.slot_count(compiler.compile_layers([background, target], size, 'export')), 1)

    def test_clipped_multiply_white_preserves_backdrop_for_static_and_dynamic_base(self):
        for dynamic in (False, True):
            with self.subTest(dynamic=dynamic):
                compiler = engine.Compiler(self.folder, 'PRODUCT')
                back = Layer('ceramic')
                back.topil = lambda: Image.new('RGBA', (4, 4), (100, 150, 200, 255))
                base = Layer('PRODUCT' if dynamic else 'base', kind='smartobject' if dynamic else 'pixel', mode=BlendMode.MULTIPLY)
                base.topil = lambda: Image.new('RGBA', (4, 4), 'white')
                shine = Layer('shine', mode=BlendMode.SCREEN, clipping=True, opacity=13)
                ops = compiler.compile_layers([back, base, shine], (4, 4), 'scene')
                renderer = self.renderer(ops, workbench=True)
                out = renderer.render_scene(renderer.data['scenes'][0], Image.new('RGBA', (4, 4), 'white'), 'stretch', {})
                self.assertEqual(out.getpixel((2, 2)), (100, 150, 200, 255))

    def test_clipped_drop_shadow_uses_layer_shape_then_clips_to_base(self):
        # Photoshop reference: hidden source pixels can cast a shadow into the
        # base, but the shadow of visible pixels cannot extend beyond the base.
        size = (24, 12)
        background = Layer('Background')
        background.topil = lambda: Image.new('RGBA', size, 'white')
        base = Layer('Base')
        base_image = Image.new('RGBA', size)
        base_image.paste((160, 200, 160, 255), (4, 2, 14, 10))
        base.topil = base_image.copy
        print_image = Image.new('RGBA', size)
        print_image.paste((220, 40, 40, 255), (1, 4, 3, 8))
        print_image.paste((220, 40, 40, 255), (10, 4, 13, 8))
        for dynamic in (False, True):
            with self.subTest(dynamic=dynamic):
                compiler = engine.Compiler(self.folder, 'PRODUCT')
                clipped = Layer('PRODUCT', kind='smartobject', clipping=True)
                clipped.topil = print_image.copy
                clipped.has_effects = lambda: True
                clipped.effects = [SimpleNamespace(
                    enabled=True, name='DropShadow', descriptor={}, blend_mode=BlendMode.MULTIPLY,
                    color={b'Rd  ': 0, b'Grn ': 0, b'Bl  ': 0},
                    angle=180, distance=4, size=0, noise=0, choke=0, opacity=50,
                )]
                clipped.tagged_blocks[Tag.SMART_OBJECT_LAYER_DATA1].data = {
                    b'Sz  ': {b'Wdth': 24, b'Hght': 12}, b'Trnf': [0, 0, 24, 0, 24, 12, 0, 12],
                }
                compiler.target_layer_ids = {id(clipped)} if dynamic else set()
                ops = compiler.compile_layers([background, base, clipped], size, 'Scene')
                renderer = self.renderer(ops, workbench=True, size=size)
                rendered = renderer.render_scene(renderer.data['scenes'][0], print_image, 'stretch', {})
                self.assertEqual(engine.slot_count(ops), int(dynamic))
                self.assertEqual(rendered.getpixel((5, 6)), (80, 100, 80, 255))
                self.assertEqual(rendered.getpixel((10, 6)), (220, 40, 40, 255))
                self.assertEqual(rendered.getpixel((15, 6)), (255, 255, 255, 255))

    def test_other_clipped_layer_styles_remain_unsupported(self):
        clipped = Layer('Clipped color', clipping=True)
        clipped.has_effects = lambda: True
        clipped.effects = [SimpleNamespace(enabled=True, name='ColorOverlay')]
        with self.assertRaisesRegex(ValueError, 'Clipped color.*只支持简单投影'):
            engine.Compiler(self.folder, 'PRODUCT').compile_layers([Layer('Base'), clipped], (4, 4), 'Scene')

    def test_selected_layer_keeps_real_name_in_errors(self):
        compiler = engine.Compiler(self.folder, '__WORKBENCH_PRINT__')
        base = Layer('真实印花', kind='smartobject', opacity=120)
        compiler.target_layer_ids = {id(base)}
        with self.assertRaisesRegex(ValueError, '真实印花.*120/255'):
            compiler.compile_layers([base, Layer('shine', clipping=True)], (4, 4), '场景1')

    def test_clipped_screen_then_multiply_color_and_partial_alpha(self):
        compiler = engine.Compiler(self.folder, 'PRODUCT')
        back = Layer('ceramic')
        back.topil = lambda: Image.new('RGBA', (4, 4), (100, 150, 200, 255))
        base = Layer('印花', kind='smartobject', mode=BlendMode.MULTIPLY)
        compiler.target_layer_ids = {id(base)}
        shine = Layer('shine', mode=BlendMode.SCREEN, clipping=True)
        shine.topil = lambda: Image.new('RGBA', (4, 4), (60, 100, 180, 128))
        ops = compiler.compile_layers([back, base, shine], (4, 4), 'scene')
        self.assertEqual(engine.slot_count(ops), 1)
        art = Image.new('RGBA', (4, 4))
        art.putpixel((1, 1), (40, 80, 120, 128))
        renderer = self.renderer(ops, workbench=True)
        out = renderer.render_scene(renderer.data['scenes'][0], art, 'stretch', {})
        screened = reference_pixel((40, 80, 120, 255), (60, 100, 180, 128), 'screen')
        # Opaque-backdrop multiply uses an 8-bit multiply plane, then alpha over.
        expected = tuple(round(b * (1 - 128/255) + (b*s//255) * 128/255) for b,s in zip((100,150,200),screened[:3])) + (255,)
        self.assertEqual(out.getpixel((1, 1)), expected)
        self.assertEqual(out.getpixel((0, 0)), (100, 150, 200, 255))

    def test_dynamic_product_base_masks_fixed_clipped_effects(self):
        compiler = engine.Compiler(self.folder, 'PRODUCT')
        ops = compiler.compile_layers([Layer('PRODUCT', kind='smartobject'),
                                       Layer('shine', mode=BlendMode.SCREEN, clipping=True)], (4, 4), 'test')
        self.assertEqual(ops[0]['kind'], 'clipstack')
        self.assertEqual(ops[0]['base_op']['kind'], 'slot')
        self.assertEqual(engine.slot_count(ops), 1)
        art = Image.new('RGBA', (4, 4))
        art.putpixel((1, 1), (40, 80, 120, 128))
        renderer = self.renderer(ops, workbench=True)
        out = renderer.render_scene(renderer.data['scenes'][0], art, 'stretch', {})
        self.assertEqual(out.getchannel('A').tobytes(), art.getchannel('A').tobytes())
        self.assertGreater(out.getpixel((1, 1))[0], 40)
        self.assertEqual(out.getpixel((0, 0))[3], 0)

    def test_workbench_contain_leaves_padding_transparent_and_legacy_stays_white(self):
        slot = {'kind': 'slot', 'native_size': [4, 4], 'quad': [[0, 0], [4, 0], [4, 4], [0, 4]]}
        art = Image.new('RGBA', (4, 2), (25, 75, 100, 255))
        for marker, expected in ((False, (255, 255, 255, 255)), (True, (0, 0, 0, 0))):
            renderer = self.renderer([slot], workbench=marker)
            out = renderer.render_scene(renderer.data['scenes'][0], art, 'contain', {})
            self.assertEqual(out.getpixel((0, 0)), expected)
            self.assertEqual(out.getpixel((0, 1)), (25, 75, 100, 255))

    def test_optional_trim_removes_artwork_alpha_padding_before_placement(self):
        slot = {'kind': 'slot', 'native_size': [4, 4], 'quad': [[0, 0], [4, 0], [4, 4], [0, 4]]}
        art = Image.new('RGBA', (8, 8))
        art.paste((50, 100, 150, 255), (2, 2, 6, 6))
        image_path = self.folder / 'art.png'
        art.save(image_path)
        renderer = self.renderer([slot], workbench=True)
        settings = {'fit': 'contain', 'width': 0, 'height': 0, 'format': 'png', 'trim': True}
        out = list(renderer.render(image_path, settings))[0][1]
        self.assertEqual(out.getchannel('A').getextrema(), (255, 255))

    def test_static_clipstack_and_legacy_contain_pixels_match_original_v1_to_v4(self):
        spec = importlib.util.spec_from_file_location('original_engine_effects_test', PORTABLE / 'engine.py')
        original = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(original)
        base = Image.new('RGBA', (4, 4), (40, 60, 100, 128))
        paint = Image.new('RGBA', (4, 4), (200, 120, 40, 90))
        base.save(self.folder / 'base.png'); paint.save(self.folder / 'paint.png')
        ops = [{'kind': 'clipstack', 'base': 'base.png', 'ops': [{'kind': 'static', 'asset': 'paint.png', 'blend': 'multiply'}]}]
        art = Image.new('RGBA', (2, 4), (10, 20, 30, 200))
        for version in (1, 2, 3, 4):
            renderer = self.renderer(ops, version=version)
            legacy = original.Renderer(renderer.path)
            self.assertEqual(renderer.render_scene(renderer.data['scenes'][0], art, 'contain', {}).tobytes(),
                             legacy.render_scene(legacy.data['scenes'][0], art, 'contain', {}).tobytes())
        self.assertEqual(engine.fit_image(art, (4, 4), 'contain').tobytes(), original.fit_image(art, (4, 4), 'contain').tobytes())

    def test_unsupported_fill_opacity_remains_an_explicit_error(self):
        layer = Layer('shade', mode=BlendMode.SOFT_LIGHT)
        layer.fill_opacity = 128
        with self.assertRaisesRegex(ValueError, '填充不透明度'):
            engine.Compiler(self.folder, 'PRODUCT').compile_layers([layer], (4, 4), 'test')

    def test_fixed_scene_cache_reuses_final_pixels_returns_copies_and_resets_for_size(self):
        fixed_image = Image.new('RGBA', (4, 4), (25, 75, 150, 128))
        fixed_image.save(self.folder / 'fixed.png')
        renderer = self.renderer([{'kind': 'static', 'asset': 'fixed.png'}], workbench=True)
        renderer.data['scenes'][0]['fixed'] = True
        artwork_paths = [self.folder / 'red.png', self.folder / 'green.png']
        for path, color in zip(artwork_paths, ('red', 'green')):
            Image.new('RGB', (4, 4), color).save(path)
        calls = []
        original_render_scene = renderer.render_scene
        def count_scene(*args, **kwargs):
            calls.append(1)
            return original_render_scene(*args, **kwargs)
        renderer.render_scene = count_scene
        settings = {'fit': 'contain', 'width': 0, 'height': 0, 'format': 'png'}
        first = list(renderer.render(artwork_paths[0], settings))[0][1]
        expected = first.tobytes()
        first.putpixel((0, 0), (255, 255, 255, 255))
        second = list(renderer.render(artwork_paths[1], settings))[0][1]
        self.assertEqual(second.tobytes(), expected)
        self.assertEqual(len(calls), 1)
        settings.update(width=16, height=16)
        resized = list(renderer.render(artwork_paths[1], settings))[0][1]
        self.assertEqual(resized.size, (16, 16))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(renderer._fixed_images), 1)


if __name__ == '__main__': unittest.main()

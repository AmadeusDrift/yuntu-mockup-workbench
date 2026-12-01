import copy
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
from PIL import Image, ImageDraw
from psd_tools import PSDImage
from psd_tools.api.layers import PixelLayer
from psd_tools.constants import BlendMode, Tag

import accessory
import accessory_templates
import engine
from accessory_outline import _distance_tiles, apply_acrylic


def wire():
    bitmap = Image.new('RGBA', (120, 100))
    draw = ImageDraw.Draw(bitmap)
    draw.line([(6, 94), (60, 3), (114, 94)], fill='#825333', width=3)
    for x in (6, 114):
        draw.ellipse((x-3, 91, x+3, 97), fill='#2850ff')
    return bitmap


def print_scene():
    quad = [[30, 72], [149, 63], [159, 155], [18, 165]]
    slot = {'kind':'slot', 'native_size':[100, 80], 'quad':quad}
    chain = {'kind':'hanging_chain', 'asset':'rope', 'origin':[27, 0],
             'bitmap_size':[120, 100], 'geometry':{'apex':[60, 3], 'ends':[[6, 94], [114, 94]], 'split':60},
             'product':{'native_size':[100, 80], 'quad':copy.deepcopy(quad)}}
    return {'ops':[chain, slot], 'width':180, 'height':180, 'name':'吊牌'}


def rod_bitmap():
    rod = Image.new('RGBA', (12, 57))
    ImageDraw.Draw(rod).polygon([(0, 0), (11, 0), (11, 46), (6, 56), (0, 46)], fill='#c3c5c8')
    return rod


def embedded_test_layer(colorful=False, pointed=True):
    doc = PSDImage.new('RGBA', (100, 140))
    rod = rod_bitmap() if pointed else Image.new('RGBA', (12, 57), 'white')
    if colorful:
        reshaded = Image.new('RGBA', rod.size, 'red')
        reshaded.putalpha(rod.getchannel('A'))
        rod = reshaded
    PixelLayer.frompil(rod, doc, 'support', top=80, left=44)
    PixelLayer.frompil(Image.new('RGBA', (76, 76), 'red'), doc, 'original design', top=12, left=12)
    out = io.BytesIO()
    doc.save(out)
    smart = SimpleNamespace(kind='data', filetype='8bps', data=out.getvalue(), unique_id='fixture')
    return SimpleNamespace(smart_object=smart, _psd=doc)


class AcrylicTests(unittest.TestCase):
    def test_circular_antialiased_edge_and_external_notch(self):
        image = Image.new('RGBA', (86, 80))
        draw = ImageDraw.Draw(image)
        draw.rectangle((10, 8, 75, 69), fill=(182, 30, 40, 255))
        draw.rectangle((32, 18, 51, 38), fill=(0, 0, 0, 0))
        draw.rectangle((31, 52, 55, 69), fill=(0, 0, 0, 0))
        before = image.tobytes()
        rendered = apply_acrylic(image, 8)
        pad = (rendered.width-image.width)//2
        px = lambda x, y: rendered.getpixel((pad+x, pad+y))
        self.assertEqual(px(14, 16), image.getpixel((14, 16)))
        self.assertEqual(px(42, 28), (235, 244, 247, 45))
        self.assertEqual(px(43, 67)[3], 0)
        self.assertGreater(px(32, 66)[3], 0)
        self.assertEqual(px(5, 3)[3], 0)  # no square dilation at a convex corner
        self.assertTrue(0 < px(5, 7)[3] < 255)
        self.assertEqual(before, image.tobytes())
        self.assertGreater(rendered.width, apply_acrylic(image, .3).width)

    def test_large_radius_transform_agrees_with_brute_force(self):
        mask = np.zeros((56, 67), dtype=bool)
        mask[2, 3] = mask[45, 55] = mask[25, 27] = True
        yy, xx = np.indices(mask.shape)
        expected = np.minimum.reduce([np.hypot(yy-y, xx-x) for y,x in zip(*np.nonzero(mask))])
        self.assertTrue(np.allclose(next(_distance_tiles(mask, 51))[3], np.minimum(expected, 51)))

    def test_settings_errors_and_fixed_or_unsupported_scenes(self):
        scene = print_scene()
        for key, value in (('acrylic', 'yes'), ('acrylic_width', .2), ('acrylic_width', True),
                           ('attachment_points', [[.5,.4],[.4,.3]]), ('stake_point', [[float('nan'),0]]),
                           ('stake_point', [['0',.2]])):
            with self.subTest(key=key), self.assertRaises(ValueError):
                accessory.checked_option(key, value)
        opaque = Image.new('RGBA', (40, 40), 'red')
        for settings in ({'acrylic':True}, {'match_hanging':True}):
            with self.assertRaisesRegex(ValueError, '透明背景'):
                accessory.prepare_scene_artwork(scene, opaque, settings, {})
        with self.assertRaisesRegex(ValueError, '可见'):
            accessory.prepare_scene_artwork(scene, Image.new('RGBA', (12, 12)), {'acrylic':True}, {})
        grouped = {'center':opaque}
        with self.assertRaisesRegex(ValueError, '三联画'):
            accessory.prepare_scene_artwork(scene, grouped, {'match_hanging':True}, {})
        for inactive in ({'ops':[], 'fixed':True}, {'ops':[scene['ops'][1]]}):
            im, _ = accessory.prepare_scene_artwork(inactive, opaque, {'match_hanging':True}, {})
            self.assertIs(im, opaque)
        stake = dict(scene['ops'][1], stake={'asset':'rod'})
        with self.assertRaisesRegex(ValueError, '地插'):
            accessory.prepare_scene_artwork({'ops':[stake]}, opaque, {'acrylic':True,'match_hanging':True}, {})

    def test_trim_keeps_original_transparency_and_width_is_cached_per_source(self):
        scene = print_scene()
        source = Image.new('RGBA', (50, 70))
        source.paste('red', (8, 20, 46, 62))
        bounds = source.getchannel('A').getbbox()
        crop = accessory.record_trim(source.crop(bounds), source, bounds)
        settings = dict(acrylic=True, acrylic_width=2, match_hanging=True, attachment_points=[[.2,.35],[.8,.35]])
        cache = {}
        first, context = accessory.prepare_scene_artwork(scene, crop, settings, cache)
        again, _ = accessory.prepare_scene_artwork(scene, crop, settings, cache)
        other, _ = accessory.prepare_scene_artwork(scene, crop, dict(settings, acrylic_width=8), cache)
        self.assertIs(first, again)
        self.assertGreater(other.width, first.width)
        np.testing.assert_allclose(context['attachment_points'][0], [2+context['pad'],4.5+context['pad']])


class TemplateTests(unittest.TestCase):
    def test_named_rope_binding_and_masked_original(self):
        data = {b'Sz  ':{b'Wdth':100, b'Hght':80}, b'Trnf':[0, 0, 100, 0, 100, 80, 0, 80]}
        blocks = type('Blocks', (dict,), {'get_data':dict.get})
        product = SimpleNamespace(name='PRINT', visible=True, kind='smartobject', clipping=False,
                                  tagged_blocks=blocks({Tag.SMART_OBJECT_LAYER_DATA1:SimpleNamespace(data=data)}))
        saved = wire()
        layer = SimpleNamespace(name='V形绳子', visible=True, kind='pixel', clipping=False, opacity=196,
            blend_mode=BlendMode.NORMAL, fill_opacity=255, has_vector_mask=lambda:False, has_effects=lambda:False,
            topil=lambda:saved, width=saved.width, height=saved.height, left=6, top=3,
            mask=SimpleNamespace(bbox=(0, 0, 180, 135)))
        assets = {}
        def add(image):
            name = str(len(assets))
            assets[name] = image
            return name
        mask = Image.new('L', (180, 135), 255)
        mask.paste(90, (0, 0, 80, 135))
        compiler = SimpleNamespace(target_layer_ids={id(product)}, mask=lambda item,*a,**kw:mask if item is layer else None,
                                   asset=add)
        pair = accessory.chain_bindings([product, layer], compiler)
        self.assertIn(id(layer), pair)
        op = accessory.compile_chain(compiler, layer, mask.size, '绳子', pair[id(layer)])
        self.assertCountEqual(accessory.accessory_asset_names(op), [op['chain_mask'], op['fixed_asset']])
        fixed = accessory.render_chain(SimpleNamespace(assets=assets), op, mask.size, None, {'match_chain':False}, {}, {})
        from PIL import ImageChops
        expected = Image.new('RGBA', mask.size)
        expected.alpha_composite(saved, dest=(6,3))
        expected.putalpha(ImageChops.multiply(expected.getchannel('A'), mask))
        self.assertEqual(fixed.tobytes(), expected.tobytes())
        self.assertFalse(accessory.chain_bindings([product, product, layer], compiler))
        self.assertFalse(accessory.chain_bindings([product, layer, SimpleNamespace(visible=False, clipping=True)], compiler))
        data[b'quiltWarp'] = {}
        self.assertFalse(accessory.chain_bindings([product, layer], compiler))
        layer.topil = lambda:Image.new('RGBA', (100, 100), 'black')
        self.assertIsNone(accessory.compile_chain(compiler, layer, mask.size, '', pair[id(layer)]))

    def test_ring_centers_and_open_ropes(self):
        bitmap = wire()
        self.assertIsNotNone(accessory_templates.analyze_chain(bitmap))
        draw = ImageDraw.Draw(bitmap)
        for x in (6, 114):
            draw.ellipse((x-5, 88, x+5, 98), fill='black')
            draw.ellipse((x-2, 91, x+2, 95), fill=(0, 0, 0, 0))
        geometry = accessory_templates.analyze_chain(bitmap)
        np.testing.assert_allclose(geometry['ends'], [[6.5, 93.5], [114.5, 93.5]], atol=.6)
        for color in ('white', (0,0,0,0)):
            self.assertIsNone(accessory_templates.analyze_chain(Image.new('RGBA', (50, 70), color)))

    def test_real_layered_embedded_psd_recognition(self):
        layer = embedded_test_layer()
        spec = accessory_templates.inspect_embedded(layer, (100,140))
        self.assertEqual(spec['origin'], [44, 80])
        self.assertEqual(spec['art_box'], [12,12,88,88])
        compiler = SimpleNamespace(asset=Mock(return_value='rod.png'))
        for _ in range(2):
            slot = {'kind':'slot', 'native_size':[100,140]}
            accessory.attach_stake(compiler, slot, layer)
            self.assertEqual(list(accessory.accessory_asset_names(slot)), ['rod.png'])
        compiler.asset.assert_called_once()
        for invalid in (embedded_test_layer(pointed=False), embedded_test_layer(colorful=True),
                        SimpleNamespace(smart_object=SimpleNamespace(kind='external'))):
            self.assertIsNone(accessory_templates.inspect_embedded(invalid, (100,140)))
        self.assertEqual(accessory.scene_capabilities({'ops':[{'kind':'clipstack', 'base_op':slot, 'ops':[]}]}),
                         dict(acrylic=True, stake=True, chain=False))


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def renderer(self, scene, assets=None):
        scene = copy.deepcopy(scene)
        for key,image in (assets or {}).items():
            image.save(self.folder/key, format='PNG')
        path = self.folder/'template.json'
        engine.write_json(path, dict(version=4, workbench=True, scenes=[scene]))
        return engine.Renderer(path)

    def test_switching_matching_off_keeps_original_static_run_byte_for_byte(self):
        import catalog
        from test_effects import Layer
        size = (180, 180)
        target = Layer('印花', 'smartobject')
        target.width, target.height = 100, 80
        quad = print_scene()['ops'][1]['quad']
        target.tagged_blocks[Tag.SMART_OBJECT_LAYER_DATA1].data = {
            b'Sz  ':{b'Wdth':100, b'Hght':80}, b'Trnf':np.asarray(quad).ravel().tolist()}
        def layer(name, image):
            item = Layer(name)
            item.width, item.height = image.size
            item.topil = lambda:image
            return item
        chain = layer('V形绳子', wire())
        chain.left, chain.opacity = 27, 136
        layers = [layer('背景', Image.new('RGBA', size, (100,83,90,173))), target,
                  layer('高光', Image.new('RGBA', size, (180,186,90,196))), chain,
                  layer('环境', Image.new('RGBA', size, (27,73,190,98)))]
        art = Image.new('RGBA', (100,80))
        ImageDraw.Draw(art).ellipse((4,5,96,75), fill=(151,21,85,180))
        off = []
        for legacy in (True, False):
            folder = self.folder/str(legacy)
            folder.mkdir()
            compiler = engine.Compiler(folder, '印花')
            compiler.target_layer_ids = {id(target)}
            compiler.legacy = legacy
            ops = compiler.compile_layers(layers, size, 'fixture')
            scene = dict(name='test', width=180, height=180, ops=catalog.freeze_static_prefixes(compiler, ops, size))
            path = folder/'template.json'
            engine.write_json(path, dict(version=4, workbench=True, scenes=[scene]))
            renderer = engine.Renderer(path)
            self.assertEqual(accessory.scene_capabilities(scene)['chain'], not legacy)
            for active in (renderer, renderer.scaled_preview(90)):
                output = active.render_scene(active.data['scenes'][0], art, 'contain', {})
                off.append(output.tobytes())
                if not legacy:
                    moved = active.render_scene(active.data['scenes'][0], art, 'contain', {},
                                                placement={'match_hanging':True, 'offset_x':4})
                    self.assertNotEqual(moved.tobytes(), output.tobytes())
        self.assertEqual(off[:2], off[2:])

    def test_export_and_preview_use_effective_source_and_scene_options(self):
        scene = print_scene()
        scene['ops'][0]['asset'] = 'rope.png'
        scenes = [dict(scene, name=name, quality_key=name) for name in ('front','back')]
        wire().save(self.folder/'rope.png')
        path = self.folder/'template.json'
        engine.write_json(path, dict(version=4, workbench=True, scenes=scenes))
        renderer = engine.Renderer(path)
        src = self.folder/'design.png'
        art = Image.new('RGBA', (106,84))
        ImageDraw.Draw(art).polygon([(8,36), (51,7), (92,33), (68,76), (18,70)], fill='#c12030')
        art.save(src)
        settings = engine.settings_checked(dict(width=0,height=0,ppi=72,quality=90,format='png',fit='contain',
            trim=True,brightness=6,acrylic=False,artwork_placements={str(src):{'acrylic':True,'acrylic_width':1}},
            artwork_scene_placements={str(src):{'back':{'acrylic_width':7,'match_hanging':True,
                'attachment_points':[[.25,.37],[.73,.39]],'offset_x':5}}}))
        images = dict(renderer.render(src, settings))
        plain = dict(renderer.render(src, dict(settings, artwork_placements={}, artwork_scene_placements={})))
        self.assertNotEqual(images['front'].tobytes(), plain['front'].tobytes())
        self.assertNotEqual(images['front'].tobytes(), images['back'].tobytes())
        for i, name in enumerate(('front','back')):
            preview = dict(renderer.render(src, settings, scene_indices=[i]))
            self.assertEqual(preview[name].tobytes(), images[name].tobytes())
        draft = dict(renderer.scaled_preview(90).render(src, settings))
        self.assertEqual(draft['back'].size, (90,90))
        self.assertNotEqual(draft['front'].tobytes(), draft['back'].tobytes())

    def test_manual_chain_reaches_rendered_landmarks_for_all_fits(self):
        scene = print_scene()
        original = Image.new('RGBA', (140, 100))
        draw = ImageDraw.Draw(original)
        draw.rectangle((14, 16, 125, 87), fill='white')
        draw.ellipse((26, 18, 113, 84), fill='#367752')
        manual = [[.40,.46], [.58,.51]]
        for point in manual:
            x, y = np.asarray(point)*original.size
            draw.ellipse((x-2,y-2,x+2,y+2), fill='#ff0010')
        bounds = original.getchannel('A').getbbox()
        art = accessory.record_trim(original.crop(bounds), original, bounds)
        renderer = self.renderer(dict(scene, ops=[scene['ops'][1]]))
        chain_renderer = SimpleNamespace(assets={'rope':wire()}, allow_placement_overflow=True)
        for fit, orientation, rotation in (('cover_bleed','cw90',0), ('auto','ccw90',0),
                                           ('contain','rotate180',0), ('stretch','original',-27),
                                           ('cover','original',21)):
            settings = dict(fit=fit, match_hanging=True, orientation=orientation, rotation=rotation,
                            fit_policy=2, attachment_points=manual, scale=85, offset_x=3, offset_y=-5)
            working, context = accessory.prepare_scene_artwork(scene, art, settings, {})
            chain = accessory.render_chain(chain_renderer, scene['ops'][0], (180,180), working, context, settings, {})
            expected = renderer.render_scene(renderer.data['scenes'][0], art, fit, {}, orientation=orientation,
                                             rotation=rotation, placement=settings)
            rgb = np.asarray(expected)
            y, x = np.nonzero((rgb[:,:,0] > 190) & (rgb[:,:,1] < 65) & (rgb[:,:,3] > 190))
            tips = np.asarray(chain)
            cy, cx = np.nonzero((tips[:,:,2] > 165) & (tips[:,:,0] < 95) & (tips[:,:,3] > 100))
            with self.subTest(fit=fit):
                self.assertGreater(len(cx), 5)
                self.assertGreater(len(x), 5)
                nearest = np.min((cx[:,None]-x)**2 + (cy[:,None]-y)**2, axis=1)
                self.assertLess(np.percentile(nearest, 95), 12)

    def test_auto_chain_follows_rotated_visible_top_and_scaled_draft(self):
        scene = print_scene()
        art = Image.new('RGBA', (45, 60))
        ImageDraw.Draw(art).polygon([(6, 8), (38, 9), (25, 53)], fill='red')
        settings = dict(fit='auto', match_hanging=True, rotation=180, offset_x=4)
        renderer = SimpleNamespace(assets={'rope':wire()}, allow_placement_overflow=True)
        working, points = accessory.prepare_scene_artwork(scene, art, settings, {})
        op = scene['ops'][0]
        full = accessory.render_chain(renderer, op, (180,180), working, points, settings, {})
        small_op = copy.deepcopy(op)
        accessory.scale_accessory(small_op, .5)
        small = accessory.render_chain(SimpleNamespace(assets={'rope':wire().resize((60,50), Image.Resampling.LANCZOS)},
            allow_placement_overflow=True), small_op, (90,90), working, points, settings, {})
        locations = []
        for im in (full, small):
            a = np.asarray(im)
            y,x = np.nonzero((a[:,:,2]>158) & (a[:,:,0]<110) & (a[:,:,3]>90))
            self.assertGreater(len(x), 2)
            locations.append([x.min()/im.width, x.max()/im.width, y.mean()/im.height])
        np.testing.assert_allclose(*locations, atol=.025)
        self.assertLess(locations[0][2], .70)

    def test_automatic_points_ignore_white_margins_removed_by_cover_bleed(self):
        scene = print_scene()
        art = Image.new('RGBA', (130, 100))
        art.paste('white', (5, 6, 125, 92))
        art.paste('red', (41, 26, 89, 77))
        settings = dict(fit='cover_bleed', match_hanging=True, scale=55, offset_y=10)
        renderer = self.renderer(dict(scene, ops=[scene['ops'][1]]))
        stage = np.asarray(renderer.render_scene(renderer.data['scenes'][0], art, 'cover_bleed', {}, placement=settings))
        proxy = SimpleNamespace(assets={'rope':wire()}, allow_placement_overflow=True)
        artwork, context = accessory.prepare_scene_artwork(scene, art, settings, {})
        chain = np.asarray(accessory.render_chain(proxy, scene['ops'][0], (180,180), artwork, context, settings, {}))
        y,x = np.nonzero((chain[:,:,2]>170) & (chain[:,:,0]<90) & (chain[:,:,3]>120))
        self.assertGreater(len(x), 10)
        for side in (x < np.mean(x), x >= np.mean(x)):
            cx, cy = round(x[side].mean()), round(y[side].mean())
            self.assertGreater(stage[cy-1:cy+3, cx-1:cx+3, 3].max(), 180)

    def test_stake_keeps_original_ground_depth_and_moves_to_manual_or_auto_point(self):
        spec = accessory_templates.inspect_embedded(embedded_test_layer(), (100,140))
        rod = spec.pop('bitmap')
        spec['asset'] = 'rod'
        quad = [[0,0],[100,0],[100,140],[0,140]]
        slot = dict(kind='slot', stake=spec, native_size=[100,140], quad=quad, coeff=engine.coefficients(quad,(100,140)))
        art = Image.new('RGBA',(76,76))
        ImageDraw.Draw(art).rectangle((10,7,66,67), fill='red')
        renderer = SimpleNamespace(assets={'rod':rod})
        xs = []
        for extra in ({}, {'stake_point':[[.70,.75]]}, {'stake_point':[[.70,.75]], 'orientation':'cw90', 'offset_x':10}):
            settings = dict(fit='contain',match_hanging=True,**extra)
            working, context = accessory.prepare_scene_artwork({'ops':[slot]}, art, settings, {})
            image = accessory.render_stake(renderer, slot, (100,140), working, context, settings, {})
            alpha = np.asarray(image.getchannel('A'))
            self.assertEqual(np.flatnonzero(alpha.any(axis=1))[-1], 136)
            xs.append(np.flatnonzero(alpha[120]>=128).mean())
            self.assertTrue((alpha[75:131, round(xs[-1])] > 0).all())
        np.testing.assert_allclose(xs, [50,65,41], atol=1.5)


if __name__ == '__main__':
    unittest.main()
